#!/usr/bin/env python3
"""Release acceptance tests. Synthetic DBs/keys only; no production calls.

Rewritten 2026-09-12 for the model Mohsen asked for:

  • an UPDATE is the unit he ticks, its state is global, and the record of it
    exists from the moment it is made — not from the moment it is built,
    published, or committed («شاید یادم بره ثبتش کنم… سرور ریست بشه»);
  • several prepared VERSIONS can wait at once, and a new one never buries
    the one before it («فقط یک نسخه می‌تونیم تغییر اضافه بکنیم و تمام»);
  • ticking publishes only what is ticked, and a bad one is pulled back
    on its own without rolling the whole version back for everybody;
  • the TEST SITE runs everything for every account, the customer site runs
    only what is published, and anything unreadable is «off», never «on».
"""
import base64
import concurrent.futures
import hashlib
import hmac
import http.client
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ayar_releases as r
from ayar_gateway import Gateway
from ayar_lock import LedgerLock

A, B, C = ['sha256:' + x * 64 for x in 'abc']
ADMIN = {"actor_id": 9, "owner": 0, "admin": True, "viewing": None}
CONTROL = '/api/gold/releases'


def increment(path, count):
    lock = LedgerLock(lambda: path + '.lock')
    conn = sqlite3.connect(path)
    for _ in range(count):
        with lock:
            with lock:
                n = conn.execute('SELECT n FROM counter').fetchone()[0]
                conn.execute('UPDATE counter SET n=?', (n + 1,))
                conn.commit()
    conn.close()


def entry(key, title, deps=(), risk='low'):
    return {'id': key, 'title': title, 'detail': 'تست', 'description': 'تست',
            'risk': risk, 'dependencies': list(deps), 'area': 'تست', 'added': '2026-09-12'}


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ayar-release-test-')
        self.addCleanup(self.tmp.cleanup)
        self.store = r.Store(Path(self.tmp.name) / 'control.sqlite')
        self.store.initialize()
        self.manifest = r.registry()
        self.first = sorted(self.manifest)[0]
        self.store.register(A, 3101, 'stable', self.manifest, {'passed': True}, True)
        self.ledger = Path(self.tmp.name) / 'ledger.sqlite'
        with sqlite3.connect(self.ledger) as c:
            c.execute('CREATE TABLE gs_user(id INTEGER PRIMARY KEY,username TEXT,active INTEGER,token_ver INTEGER)')
            c.executemany('INSERT INTO gs_user VALUES(?,?,1,0)', [(6, 'mohsen'), (9, 'mohsenadmin'), (10, 'customer')])
        self.secret = 'isolated-testing-key-not-production'

    def cookie(self, uid, ver=0, exp=None):
        exp = exp or int(time.time()) + 300
        sig = hmac.new(self.secret.encode(), b'gold-v2:%d:%d:%d' % (uid, exp, ver), hashlib.sha256).hexdigest()
        return 'gold_session=' + base64.urlsafe_b64encode(f'{uid}:{exp}:{ver}:{sig}'.encode()).decode()

    def identity(self, cookie):
        return r.identity(cookie, self.ledger, self.secret, {'mohsenadmin'})

    def change(self, action, aid=B, revision=None):
        self.store.change(ADMIN, action, aid,
                          self.store.snapshot()['revision'] if revision is None else revision)

    def state_of(self, key):
        return {u['id']: u for u in self.store.updates()}[key]['state']

    # ── who may publish ────────────────────────────────────────────────
    def test_identity_and_revocation(self):
        self.assertFalse(r.publisher(self.identity(self.cookie(6))))
        self.assertTrue(r.publisher(self.identity(self.cookie(9))))
        self.assertFalse(r.publisher(self.identity(self.cookie(10))))
        self.assertFalse(r.publisher(self.identity(self.cookie(9) + '; gold_viewing=anything')))
        for raw in ('gold_session=9', self.cookie(9, 1), self.cookie(9, exp=1), self.cookie(9) + 'x'):
            self.assertIsNone(self.identity(raw))
        with sqlite3.connect(self.ledger) as c:
            c.execute("UPDATE gs_user SET username='renamed' WHERE id=9")
            c.execute("INSERT INTO gs_user VALUES(11,'mohsenadmin',1,0)")
        # Publishing follows the ACCOUNT ID, never a name someone else can take.
        self.assertFalse(r.publisher(self.identity(self.cookie(11))))
        with sqlite3.connect(self.ledger) as c:
            c.execute('UPDATE gs_user SET active=0 WHERE id=9')
        self.assertIsNone(self.identity(self.cookie(9)))

    # ── the update ledger ──────────────────────────────────────────────
    def test_update_record_is_durable_and_never_demotes(self):
        self.store.record_update('brand_new', 'آپدیت تازه', 'deadbeef')
        rows = self.store.update_rows()
        self.assertEqual(rows['brand_new']['state'], 'pending')
        self.assertTrue(rows['brand_new']['created'] > 0)
        # Published, then recorded again (a later commit touching it): the
        # record refreshes, the LIVE state is not quietly reset to pending.
        self.store.set_update_state(ADMIN, [self.first], 'public')
        self.store.record_update(self.first, 'عنوان تازه', 'cafe')
        self.assertEqual(self.state_of(self.first), 'public')
        # A new Store on the same file — a restarted server — sees all of it.
        again = r.Store(self.store.path)
        self.assertEqual(again.update_rows()['brand_new']['state'], 'pending')
        self.assertEqual(again.update_rows()[self.first]['state'], 'public')
        self.assertEqual(again.update_rows()[self.first]['title'], 'عنوان تازه')

    def test_only_ticked_updates_go_public(self):
        keys = sorted(self.manifest)
        self.assertGreaterEqual(len(keys), 2, 'catalogue needs two updates to test a partial publish')
        self.store.set_update_state(ADMIN, [keys[0]], 'public')
        self.assertEqual(self.state_of(keys[0]), 'public')
        for other in keys[1:]:
            self.assertEqual(self.state_of(other), 'pending')

    def test_hold_pulls_one_update_back_without_touching_the_version(self):
        key = self.first
        self.store.set_update_state(ADMIN, [key], 'public')
        stable_before = self.store.snapshot()['stable']
        self.store.set_update_state(ADMIN, [key], 'held', 'روی گوشی خراب بود')
        self.assertEqual(self.state_of(key), 'held')
        self.assertEqual(self.store.snapshot()['stable'], stable_before)
        self.assertEqual(self.store.update_rows()[key]['note'], 'روی گوشی خراب بود')
        with unittest.mock.patch.dict(os.environ, {'AYAR_RELEASE_DB': self.store.path}, clear=False):
            os.environ.pop('AYAR_PREVIEW_ALL', None)
            self.assertFalse(r.feature_state()[key])

    def test_dependencies_hold_in_both_directions(self):
        cat = {**self.manifest, 'dependent': entry('dependent', 'وابسته', [self.first])}
        with unittest.mock.patch.object(r, 'registry', lambda path=None: cat):
            with self.assertRaises(r.ReleaseError):
                self.store.set_update_state(ADMIN, ['dependent'], 'public')
            # ticked together in one breath is allowed
            self.store.set_update_state(ADMIN, ['dependent', self.first], 'public')
            self.assertEqual(self.state_of('dependent'), 'public')
            # and what it leans on cannot be pulled out from under it
            with self.assertRaises(r.ReleaseError):
                self.store.set_update_state(ADMIN, [self.first], 'held')
            self.store.set_update_state(ADMIN, ['dependent'], 'held')
            self.store.set_update_state(ADMIN, [self.first], 'held')

    def test_only_the_publisher_may_tick(self):
        for who in ({'actor_id': 6, 'admin': False}, {'actor_id': 10}, None,
                    {**ADMIN, 'viewing': {'id': 10}}):
            with self.assertRaises(r.ReleaseError):
                self.store.set_update_state(who, [self.first], 'public')
        with self.assertRaises(r.ReleaseError):
            self.store.set_update_state(ADMIN, ['no_such_update'], 'public')
        with self.assertRaises(r.ReleaseError):
            self.store.set_update_state(ADMIN, [self.first], 'sideways')

    # ── versions ───────────────────────────────────────────────────────
    def test_several_versions_wait_at_once(self):
        self.store.register(B, 3102, 'اولی', self.manifest, {'passed': True})
        self.store.register(C, 3103, 'دومی', self.manifest, {'passed': True})
        snap = self.store.snapshot()
        self.assertEqual(set(snap['pending']), {B, C}, 'a second build must not bury the first')
        self.change('publish', C)
        snap = self.store.snapshot()
        self.assertEqual(snap['stable'], C)
        self.assertIn(B, snap['pending'], 'the unpublished build is still offered')

    def test_publish_rollback_preserves_data(self):
        self.store.register(B, 3102, 'candidate', self.manifest, {'passed': True})
        self.change('publish')
        self.assertEqual(self.store.snapshot()['stable'], B)
        before = self.ledger.read_bytes()
        self.change('stop')
        self.assertEqual(self.store.snapshot()['stable'], A)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_a_build_may_not_drop_a_published_update(self):
        self.store.set_update_state(ADMIN, [self.first], 'public')
        thin = {k: v for k, v in self.manifest.items() if k != self.first}
        with self.assertRaises(r.ReleaseError):
            self.store.register(B, 3102, 'بدون آپدیت منتشرشده', thin, {'passed': True})

    def test_new_update_in_a_build_is_queued_never_live(self):
        cat = {**self.manifest, 'fresh': entry('fresh', 'تازه')}
        self.store.register(B, 3102, 'با آپدیت تازه', cat, {'passed': True})
        self.assertEqual(self.store.update_rows()['fresh']['state'], 'pending')

    def test_stale_revision_and_double_click(self):
        self.store.register(B, 3102, 'candidate', self.manifest, {'passed': True})
        rev = self.store.snapshot()['revision']
        with self.assertRaises(r.ReleaseError):
            self.store.change({'actor_id': 6}, 'approve', B, rev)
        self.change('approve', revision=rev)
        with self.assertRaises(r.ReleaseError):
            self.change('approve', revision=rev)
        rev = self.store.snapshot()['revision']

        def publish(_):
            try:
                self.change('publish', revision=rev)
                return True
            except r.ReleaseError:
                return False
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(publish, range(2))), 1)

    def test_publishing_what_is_already_live_is_refused_clearly(self):
        # Exactly what happened on 2026-09-12: the button was pressed on the
        # build customers already had, twice, and nothing appeared to happen.
        with self.assertRaises(r.ReleaseError):
            self.change('publish', A)

    # ── which site sees what ───────────────────────────────────────────
    def test_test_site_sees_everything_customer_sees_published_only(self):
        key = self.first
        with unittest.mock.patch.dict(os.environ, {'AYAR_RELEASE_DB': self.store.path,
                                                   'AYAR_PREVIEW_ALL': '1'}):
            flags = r.feature_state()
            self.assertTrue(all(flags.values()), 'the test site runs every update')
            self.assertTrue(r.preview_site())
        with unittest.mock.patch.dict(os.environ, {'AYAR_RELEASE_DB': self.store.path}):
            os.environ.pop('AYAR_PREVIEW_ALL', None)
            self.assertFalse(r.feature_state()[key])
            self.store.set_update_state(ADMIN, [key], 'public')
            self.assertTrue(r.feature_state()[key])
            # …and it is the same answer for every account, including none.
            self.assertTrue(r.feature_state({'actor_id': 10, 'owner': 10})[key])
            self.assertTrue(r.feature_state(None)[key])

    def test_unreadable_control_database_fails_closed(self):
        with unittest.mock.patch.dict(os.environ, {'AYAR_RELEASE_DB': '/nonexistent/control'}):
            os.environ.pop('AYAR_PREVIEW_ALL', None)
            flags = r.feature_state()
            self.assertTrue(flags and not any(flags.values()),
                            'a broken database must switch updates OFF, never on')

    # ── a code rollback may not strand data the old build cannot read ──
    # Once the ledger holds silver on the 925/995/999.9 books, a build from
    # before «silver_types» reads those rows as GOLD. Moving customers onto
    # such a build — by hand or by the health monitor — must be refused until
    # the data itself has been put back.
    def data_store(self, *, canonical=False, record=False, ledger=None):
        tmp = Path(self.tmp.name)
        ledger = ledger or tmp / 'data-ledger.sqlite'
        with sqlite3.connect(ledger) as c:
            c.execute('CREATE TABLE IF NOT EXISTS gs_meta(owner INTEGER, key TEXT, value TEXT, PRIMARY KEY(owner,key))')
            c.execute('CREATE TABLE IF NOT EXISTS gs_item(id INTEGER PRIMARY KEY, owner INTEGER, cls TEXT, unit TEXT)')
            c.execute('CREATE TABLE IF NOT EXISTS gs_txn(id INTEGER PRIMARY KEY, owner INTEGER, unit TEXT)')
            c.execute("INSERT OR REPLACE INTO gs_item VALUES(1, 15, 'silver', ?)",
                      ('silver:995' if canonical else 'silver',))
            if record:
                c.execute("INSERT OR REPLACE INTO gs_meta VALUES(-1,'migration:silver_books_v3','{}')")
        store = r.Store(tmp / 'data-control.sqlite', ledger=ledger)
        store.initialize()
        full = r.registry()
        self.assertIn('silver_types', full)
        old = {k: v for k, v in full.items() if k != 'silver_types'}
        store.register(A, 3101, 'قبل از نقرهٔ سه‌دفتری', old, {'passed': True}, True)
        store.register(B, 3102, 'با نقرهٔ سه‌دفتری', full, {'passed': True})
        store.change(ADMIN, 'publish', B, store.snapshot()['revision'])
        return store, ledger

    def test_rollback_refused_while_ledger_holds_silver_books(self):
        store, _ = self.data_store(canonical=True)
        with self.assertRaises(r.ReleaseError) as ctx:
            store.change(ADMIN, 'stop', B, store.snapshot()['revision'])
        self.assertIn('برگرداندن داده', str(ctx.exception))
        self.assertIn('restore-live-silver-legacy', str(ctx.exception))
        self.assertEqual(store.snapshot()['stable'], B, 'customers must stay on the build that reads their data')

    def test_health_monitor_cannot_auto_rollback_onto_the_old_build(self):
        store, _ = self.data_store(canonical=True)
        with self.assertRaises(r.ReleaseError):
            store.change(None, 'stop', B, store.snapshot()['revision'], system=True)
        self.assertEqual(store.snapshot()['stable'], B)

    def test_migration_record_alone_is_enough_to_refuse(self):
        store, _ = self.data_store(record=True)
        with self.assertRaises(r.ReleaseError):
            store.change(ADMIN, 'stop', B, store.snapshot()['revision'])

    def test_rollback_allowed_when_the_ledger_is_legacy(self):
        store, _ = self.data_store()
        store.change(ADMIN, 'stop', B, store.snapshot()['revision'])
        self.assertEqual(store.snapshot()['stable'], A)

    def test_restored_data_lifts_the_refusal(self):
        store, ledger = self.data_store(canonical=True, record=True)
        with self.assertRaises(r.ReleaseError):
            store.change(ADMIN, 'stop', B, store.snapshot()['revision'])
        with sqlite3.connect(ledger) as c:
            c.execute("UPDATE gs_item SET unit='silver'")
            c.execute("DELETE FROM gs_meta WHERE key LIKE 'migration:%'")
        store.change(ADMIN, 'stop', B, store.snapshot()['revision'])
        self.assertEqual(store.snapshot()['stable'], A)

    def test_publishing_a_build_without_the_update_is_refused(self):
        store, _ = self.data_store(canonical=True)
        thin = {k: v for k, v in r.registry().items() if k != 'silver_types'}
        store.register(C, 3103, 'تازه ولی بدون نقره', thin, {'passed': True})
        with self.assertRaises(r.ReleaseError):
            store.change(ADMIN, 'publish', C, store.snapshot()['revision'])
        self.assertEqual(store.snapshot()['stable'], B)

    def test_holding_an_update_whose_data_is_in_the_ledger_is_refused(self):
        store, _ = self.data_store(canonical=True)
        for state in ('held', 'pending'):
            with self.assertRaises(r.ReleaseError):
                store.set_update_state(ADMIN, ['silver_types'], state)
        store.set_update_state(ADMIN, ['silver_types'], 'public')

    def test_unreadable_ledger_refuses_customer_moves_only(self):
        store, _ = self.data_store()
        store.ledger = str(Path(self.tmp.name) / 'missing' / 'ledger.sqlite')
        with self.assertRaises(r.ReleaseError):
            store.change(ADMIN, 'stop', B, store.snapshot()['revision'])
        self.assertEqual(store.snapshot()['stable'], B)
        # Stopping a WAITING build touches no customer and stays possible.
        store.register(C, 3103, 'منتظر', r.registry(), {'passed': True})
        store.change(ADMIN, 'stop', C, store.snapshot()['revision'])
        self.assertTrue(store.snapshot()['artifacts'][C]['stopped'])

    def test_gateway_wires_the_ledger_into_every_version_move(self):
        store = r.Store(Path(self.tmp.name) / 'control.sqlite')
        gate = Gateway(('127.0.0.1', 0), store, str(self.ledger), self.secret, {'mohsenadmin'})
        self.addCleanup(gate.server_close)
        self.assertEqual(store.ledger, str(self.ledger))

    def test_catalogue_cannot_name_an_unknown_data_probe(self):
        path = Path(self.tmp.name) / 'bad-catalogue.json'
        bad = {**entry('x', 'ایکس'), 'data_probe': 'DROP TABLE gs_item'}
        path.write_text(json.dumps({'schema': 2, 'updates': [bad]}))
        with self.assertRaises(r.ReleaseError):
            r.registry(path)

    # ── plumbing that must not regress ─────────────────────────────────
    def test_process_lock(self):
        path = str(Path(self.tmp.name) / 'counter.sqlite')
        with sqlite3.connect(path) as c:
            c.execute('CREATE TABLE counter(n)')
            c.execute('INSERT INTO counter VALUES(0)')
        ctx = multiprocessing.get_context('spawn')
        processes = [ctx.Process(target=increment, args=(path, 40)) for _ in range(3)]
        for p in processes:
            p.start()
        for p in processes:
            p.join(15)
            self.assertEqual(p.exitcode, 0)
        with sqlite3.connect(path) as c:
            self.assertEqual(c.execute('SELECT n FROM counter').fetchone()[0], 120)

    def test_gateway_gives_every_customer_the_published_build(self):
        class Backend(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps({'ok': True, 'artifact': self.server.aid}).encode()
                self.send_response(200)
                self.send_header('X-Ayar-Artifact', self.server.aid)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_POST = do_GET

        servers = []
        for aid in (A, B):
            s = ThreadingHTTPServer(('127.0.0.1', 0), Backend)
            s.aid = aid
            threading.Thread(target=s.serve_forever, daemon=True).start()
            servers.append(s)
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.store.register(B, 3102, 'candidate', self.manifest, {'passed': True})
        with self.store.transaction() as c:
            for s in servers:
                c.execute('UPDATE artifact SET port=? WHERE id=?', (s.server_port, s.aid))
        gate = Gateway(('127.0.0.1', 0), self.store, str(self.ledger), self.secret, {'mohsenadmin'})
        threading.Thread(target=gate.serve_forever, daemon=True).start()
        self.addCleanup(gate.server_close)
        self.addCleanup(gate.shutdown)

        def call(uid, path='/api/gold/state', method='GET', extra=None):
            c = http.client.HTTPConnection('127.0.0.1', gate.server_port, timeout=3)
            try:
                c.request(method, path, body=b'{}' if method == 'POST' else None,
                          headers={'Host': 'ayardevelop.com', 'Cookie': self.cookie(uid), **(extra or {})})
                resp = c.getresponse()
                return resp.status, resp.read()
            finally:
                c.close()

        # A prepared build exists — and NOBODY is served it until it is
        # published. That is the whole difference from the old per-tester
        # preview: a customer can no longer be handed an untested build.
        for uid in (6, 9, 10):
            self.assertEqual(json.loads(call(uid)[1])['artifact'], A)
        self.assertEqual(call(9, method='POST')[0], 409, 'a stale page must not write across a publish')
        self.assertEqual(call(9, method='POST', extra={'X-Ayar-Release': A + ':1'})[0], 200)
        self.assertEqual(call(6, CONTROL)[0], 403, 'only the publisher opens the release centre')
        self.assertEqual(call(9, CONTROL)[0], 200)
        # Publishing swaps every customer over in one move.
        self.change('publish', B)
        self.assertEqual(json.loads(call(10)[1])['artifact'], B)
        # And the release centre keeps answering when a build dies.
        servers[1].shutdown()
        servers[1].server_close()
        self.assertEqual(call(9, CONTROL)[0], 200)

    # ── the test site: app.adaniamzo.com/apps/gold/ ────────────────────
    # 2026-09-14: the test site was routed to the main container (port 3000)
    # while the gateway, asked about that name, answered «stable» — and put
    # the stable artifact in the response header even when the body came from
    # port 3000. Mohsen had no way to try a prepared version before publishing
    # it. Each backend here says WHO answered in its body, so a header can
    # never again make the wrong route look right.
    def preview_fixture(self):
        class Backend(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self):
                aid = self.server.aid
                path = self.path.split('?')[0]
                if path == '/api/gold/release-health':
                    body = json.dumps({'ok': self.server.healthy, 'artifact': aid}).encode()
                    self.send_response(200 if self.server.healthy else 503)
                    self.send_header('Content-Length', str(len(body)))
                    if aid != 'main':
                        self.send_header('X-Ayar-Artifact', self.server.claims or aid)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                signed_in = 'gold_session=' in (self.headers.get('Cookie') or '')
                if path == '/apps/gold/' and not signed_in:
                    self.send_response(302)
                    self.send_header('Location', '/apps/gold/login')
                    self.send_header('Content-Length', '0')
                    if aid != 'main':
                        self.send_header('X-Ayar-Artifact', self.server.claims or aid)
                    self.end_headers()
                    return
                html = path == '/apps/gold/login'
                body = (('<html><head></head><body>login:%s</body></html>' % aid).encode() if html
                        else json.dumps({'ok': True, 'answered_by': aid, 'path': path}).encode())
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8' if html else 'application/json')
                self.send_header('Content-Length', str(len(body)))
                if aid != 'main':  # the main container is not an artifact
                    self.send_header('X-Ayar-Artifact', self.server.claims or aid)
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)
            do_GET = do_POST = do_HEAD = answer

        backends = {}
        for aid in (A, B, 'main'):
            s = ThreadingHTTPServer(('127.0.0.1', 0), Backend)
            s.aid, s.healthy, s.claims = aid, True, None
            threading.Thread(target=s.serve_forever, daemon=True).start()
            backends[aid] = s
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.store.register(B, 3102, 'candidate', self.manifest, {'passed': True})
        with self.store.transaction() as c:
            for aid in (A, B):
                c.execute('UPDATE artifact SET port=? WHERE id=?', (backends[aid].server_port, aid))
        gate = Gateway(('127.0.0.1', 0), self.store, str(self.ledger), self.secret, {'mohsenadmin'},
                       main_port=backends['main'].server_port,
                       preview_hosts='app.adaniamzo.com,ayardevelop.com')
        threading.Thread(target=gate.serve_forever, daemon=True).start()
        self.addCleanup(gate.server_close)
        self.addCleanup(gate.shutdown)
        # Every health answer is re-asked; the TTL is a latency cache only.
        patcher = unittest.mock.patch('ayar_gateway.HEALTH_TTL', 0)
        patcher.start()
        self.addCleanup(patcher.stop)

        def call(host, path='/api/gold/state', uid=None, method='GET', extra=None):
            c = http.client.HTTPConnection('127.0.0.1', gate.server_port, timeout=5)
            headers = {'Host': host, **(extra or {})}
            if uid is not None:
                headers['Cookie'] = self.cookie(uid)
            try:
                c.request(method, path, body=b'{}' if method == 'POST' else None, headers=headers)
                resp = c.getresponse()
                raw = resp.read()
                try:
                    who = json.loads(raw).get('answered_by')
                except ValueError:
                    who = raw.decode(errors='replace')
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, who
            finally:
                c.close()
        return gate, backends, call

    def token(self, aid):
        return aid + ':' + str(self.store.snapshot()['revision'])

    def test_production_host_is_stable_only_even_with_a_candidate(self):
        gate, backends, call = self.preview_fixture()
        self.assertNotIn('ayardevelop.com', gate.preview_hosts,
                         'no setting may turn the customers\' domain into a test site')
        self.assertIn(B, self.store.snapshot()['pending'])
        for host in ('ayardevelop.com', 'www.ayardevelop.com'):
            for uid in (None, 9, 10):
                status, headers, who = call(host, uid=uid)
                self.assertEqual((status, who), (200, A))
                self.assertEqual(headers['x-ayar-artifact'], A)
            status, headers, _ = call(host, '/apps/gold/')
            self.assertEqual((status, headers['x-ayar-artifact']), (302, A))
        self.assertEqual(call('ayardevelop.com', uid=9, method='POST',
                              extra={'X-Ayar-Release': self.token(B)})[0], 409,
                         'a candidate token is never accepted by the customers\' door')

    def test_preview_host_serves_the_healthy_candidate(self):
        gate, backends, call = self.preview_fixture()
        for uid in (9, 10):
            status, headers, who = call('app.adaniamzo.com', uid=uid)
            self.assertEqual((status, who), (200, B))
            self.assertEqual(headers['x-ayar-artifact'], B)
            self.assertEqual(headers['x-ayar-release'], self.token(B))
        # Stable keeps serving customers at the same moment.
        self.assertEqual(call('ayardevelop.com', uid=10)[2], A)
        self.assertEqual(self.store.snapshot()['stable'], A)

    def test_preview_host_signed_out_reaches_the_candidate_login_not_the_main_app(self):
        gate, backends, call = self.preview_fixture()
        # No cookie at all, and a main-site cookie that is not a gold session:
        # neither may fall back to the main container's copy of the shop.
        for extra in ({}, {'Cookie': 'session=system-admin-cookie'}):
            status, headers, _ = call('app.adaniamzo.com', '/apps/gold/', extra=extra)
            self.assertEqual(status, 302)
            self.assertEqual(headers['location'], '/apps/gold/login')
            self.assertEqual(headers['x-ayar-artifact'], B)
            status, headers, body = call('app.adaniamzo.com', '/apps/gold/login', extra=extra)
            self.assertEqual((status, headers['x-ayar-artifact']), (200, B))
            self.assertIn('login:' + B, body)
            self.assertNotIn('login:main', body)
            self.assertIn('"token": "%s"' % self.token(B), body, 'the page is bound to the candidate')
        # Auth posts stay exempt from the version token, and still go to B.
        self.assertEqual(call('app.adaniamzo.com', '/api/gold/auth/login', method='POST')[2], B)
        # Any OTHER name keeps the legacy door exactly as before.
        self.assertEqual(call('app.mohsenzjg.cfd', '/api/gold/state')[2], 'main')

    def test_preview_host_falls_back_to_stable_without_a_healthy_candidate(self):
        gate, backends, call = self.preview_fixture()
        # 1) the candidate stops answering its health check
        backends[B].healthy = False
        status, headers, who = call('app.adaniamzo.com', uid=9)
        self.assertEqual((status, who, headers['x-ayar-artifact']), (200, A, A))
        self.assertEqual(call('app.adaniamzo.com', '/apps/gold/')[1]['x-ayar-artifact'], A)
        backends[B].healthy = True
        self.assertEqual(call('app.adaniamzo.com', uid=9)[2], B)
        # 2) a port that answers health for a DIFFERENT build is not the candidate
        with self.store.transaction() as c:
            c.execute('UPDATE artifact SET port=? WHERE id=?', (backends['main'].server_port, B))
        self.assertEqual(call('app.adaniamzo.com', uid=9)[2], A)
        with self.store.transaction() as c:
            c.execute('UPDATE artifact SET port=? WHERE id=?', (backends[B].server_port, B))
        # 3) no official candidate at all (stopped from the release centre)
        self.change('stop', B)
        self.assertIsNone(self.store.snapshot()['candidate'])
        status, headers, who = call('app.adaniamzo.com', uid=9)
        self.assertEqual((status, who, headers['x-ayar-artifact']), (200, A, A))
        status, headers, _ = call('app.adaniamzo.com', '/apps/gold/')
        self.assertEqual((status, headers['x-ayar-artifact']), (302, A))
        # 4) a corrupt control database never grants preview
        with unittest.mock.patch.object(self.store, 'snapshot', side_effect=sqlite3.DatabaseError('torn')):
            self.assertEqual(call('app.adaniamzo.com', uid=9)[2], A)

    def test_preview_candidate_comes_from_the_store_not_the_newest_container(self):
        gate, backends, call = self.preview_fixture()
        # A healthy build that was never registered, on a higher port and
        # newer than everything, is unreachable: only control.candidate counts.
        rogue = ThreadingHTTPServer(('127.0.0.1', 0), backends[A].RequestHandlerClass)
        rogue.aid, rogue.healthy, rogue.claims = C, True, None
        threading.Thread(target=rogue.serve_forever, daemon=True).start()
        self.addCleanup(rogue.server_close)
        self.addCleanup(rogue.shutdown)
        self.assertEqual(call('app.adaniamzo.com', uid=9)[2], B)
        # Registering C makes IT the official candidate; B keeps waiting, listed.
        self.store.register(C, 3103, 'newer', self.manifest, {'passed': True})
        with self.store.transaction() as c:
            c.execute('UPDATE artifact SET port=? WHERE id=?', (rogue.server_port, C))
        self.assertEqual(call('app.adaniamzo.com', uid=9)[2], C)
        self.assertIn(B, self.store.snapshot()['pending'])
        # Publishing C clears the candidate: the test site shows what customers have.
        self.change('publish', C)
        self.assertEqual(call('app.adaniamzo.com', uid=9)[2], C)
        self.assertEqual(call('ayardevelop.com', uid=9)[2], C)

    def test_preview_release_token_and_artifact_identity_are_enforced(self):
        gate, backends, call = self.preview_fixture()
        post = lambda host, token: call(host, uid=9, method='POST', extra={'X-Ayar-Release': token})[0]
        self.assertEqual(post('app.adaniamzo.com', self.token(B)), 200)
        self.assertEqual(post('app.adaniamzo.com', self.token(A)), 409, 'a stable page cannot write to the candidate')
        self.assertEqual(call('app.adaniamzo.com', uid=9, method='POST')[0], 409)
        self.assertEqual(post('ayardevelop.com', self.token(A)), 200)
        # The candidate goes away under an open preview page: its writes stop.
        backends[B].healthy = False
        self.assertEqual(post('app.adaniamzo.com', self.token(B)), 409)
        backends[B].healthy = True
        # A revision bump (prepare / tick / publish) invalidates the old page.
        old = self.token(B)
        with self.store.transaction() as c:
            c.execute('UPDATE control SET revision=revision+1')
        self.assertEqual(post('app.adaniamzo.com', old), 409)
        # A backend that answers as the wrong build is refused, not served.
        backends[B].claims = A
        self.assertEqual(call('app.adaniamzo.com', uid=9)[0], 502)
        backends[B].claims = None
        self.assertEqual(call('app.adaniamzo.com', uid=9)[0], 200)

    def test_preview_shared_services_and_release_centre(self):
        gate, backends, call = self.preview_fixture()
        # AI stays one shared service on the main container, on both doors —
        # and the response does not pretend a build answered it.
        for host in ('app.adaniamzo.com', 'ayardevelop.com'):
            status, headers, who = call(host, '/api/gold/ai/ask', uid=9)
            self.assertEqual((status, who), (200, 'main'))
            self.assertNotIn('x-ayar-artifact', headers)
        self.assertEqual(call('app.adaniamzo.com', '/api/gold/ai/ask', uid=9, method='POST',
                              extra={'X-Ayar-Release': self.token(B)})[0], 200)
        self.assertEqual(call('app.adaniamzo.com', '/api/gold/ai/ask', uid=9, method='POST')[0], 409,
                         'the shared service still requires the page\'s release token')
        # Publishing stays on the customers' domain: the test site has no centre.
        self.assertEqual(call('app.adaniamzo.com', CONTROL + '/center', uid=9)[0], 404)
        self.assertEqual(call('app.adaniamzo.com', CONTROL, uid=9)[0], 404)
        self.assertEqual(call('ayardevelop.com', CONTROL, uid=9)[0], 200)
        # The neutral worker is served on the test site too, so no cached shell
        # of an older build survives there.
        status, headers, body = call('app.adaniamzo.com', '/apps/gold/service-worker.js')
        self.assertEqual(status, 200)
        self.assertIn('no-store', body)
        # The public site is not an offline app: a transient failure while
        # reading `/` must never be rewritten as «your internet is cut».
        # Only the manifest's explicit installed-app launch gets that fallback.
        self.assertIn("url.searchParams.get('app') !== '1'", body)
        self.assertIn("event.request.mode !== 'navigate'", body)
        # This is the worker customers actually register.  Replacing the app
        # worker at the gateway must not silently remove Web Push from stable.
        self.assertIn("addEventListener('push'", body)
        self.assertIn("addEventListener('notificationclick'", body)
        self.assertIn("addEventListener('pushsubscriptionchange'", body)


if __name__ == '__main__':
    unittest.main(verbosity=2)
