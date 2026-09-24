"""Ayar release policy. No Docker, shell execution, or ledger mutations here.

The gateway is the only writer of the control database; web images mount it
read-only. Artifact IDs are Docker content IDs, never mutable tags/commits.
"""
import base64
import contextlib
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from http.cookies import SimpleCookie

PUBLISHER = 9
ARTIFACT = re.compile(r"sha256:[0-9a-f]{64}\Z")
FEATURE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
# What an update can be. «pending» has never been published; «public» is live
# for customers; «held» was pulled back because it misbehaved — it keeps
# running on the test site so it can be fixed, and it is off for customers.
UPDATE_STATES = ("pending", "public", "held")

# Data an update writes that an OLDER build cannot read. Moving the customers'
# pointer to a build that lacks such an update is not a code rollback at all
# once the ledger holds that data: the old build would keep running and show
# the shops wrong numbers (silver:925 reads as GOLD to a pre-silver build).
#
# Each probe is one fixed, read-only question to the ledger — «is any row
# already in this format?». The catalogue names a probe (`data_probe`); the
# SQL lives only here, so a JSON file can never carry a query. The tables are
# listed so a ledger that simply has no such table answers «no» rather than
# erroring.
DATA_PROBES = {
    "silver_books": (("gs_meta", "gs_item", "gs_txn"),
                     "SELECT 1 FROM gs_meta WHERE owner=-1 "
                     "AND key LIKE 'migration:silver_books_%' "
                     "UNION ALL SELECT 1 FROM gs_item WHERE unit LIKE 'silver:%' "
                     "UNION ALL SELECT 1 FROM gs_txn WHERE unit LIKE 'silver:%' "
                     "LIMIT 1"),
}


class ReleaseError(ValueError):
    pass


def registry(path=None):
    """The catalogue of updates: what has been added, and what each one is.

    Deliberately kept in the REPO rather than only in the control database.
    Two independent copies of the list, on two different disks' worth of
    risk: the catalogue survives a lost control database, and the database's
    dates and states survive a lost checkout. Losing one never loses the
    knowledge that an update exists.

    Schema 1 (`features` with `default`) is still read so an older image's
    catalogue never crashes a newer reader.
    """
    path = path or Path(__file__).with_name("ayar_features.json")
    data = json.loads(Path(path).read_text())
    items = data.get("updates") if "updates" in data else data.get("features")
    if data.get("schema") not in (1, 2) or not isinstance(items, list):
        raise ReleaseError("فهرست آپدیت‌ها معتبر نیست.")
    found = {}
    for f in items:
        key = f.get("id", "")
        if not FEATURE.fullmatch(key) or key in found:
            raise ReleaseError("شناسهٔ آپدیت تکراری یا نامعتبر است.")
        detail = f.get("detail") or f.get("description") or ""
        deps = f.get("dependencies")
        if (not f.get("title") or not detail
                or f.get("risk") not in ("low", "medium", "high")
                or not isinstance(deps, list)):
            raise ReleaseError("مشخصات آپدیت کامل نیست.")
        probe = f.get("data_probe") or ""
        if probe and probe not in DATA_PROBES:
            raise ReleaseError("پرسش دادهٔ آپدیت «%s» ناشناخته است." % key)
        found[key] = {"id": key, "title": f["title"], "detail": detail,
                      "description": detail, "risk": f["risk"],
                      "dependencies": deps, "area": f.get("area") or "عیار",
                      "added": f.get("added") or "",
                      "data_probe": probe,
                      "data_rollback": str(f.get("data_rollback") or "")[:200]}
    def visit(key, stack):
        if key not in found or key in stack:
            raise ReleaseError("وابستگی آپدیت نامعتبر یا حلقوی است.")
        for dep in found[key]["dependencies"]:
            visit(dep, stack | {key})
    for key in found:
        visit(key, set())
    return found


def cookies(raw):
    jar = SimpleCookie()
    try:
        jar.load(raw or "")
        return {k: v.value for k, v in jar.items()}
    except Exception:
        return {}


def identity(raw_cookie, db_path, secret, admins):
    """Verify existing gold-v2 sessions against *current* active/token_ver.

    Only account metadata is selected, using a read-only SQLite connection.
    System-admin login is intentionally not a release-publisher credential.
    A viewing cookie always opts out of preview, even if malformed/expired.
    """
    jar = cookies(raw_cookie)
    try:
        encoded = jar.get("gold_session", "")
        decoded = base64.b64decode(encoded, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(decoded).decode() != encoded:
            return None
        raw = decoded.decode()
        uid_s, exp_s, ver_s, sig = raw.split(":", 3)
        uid, exp, ver = int(uid_s), int(exp_s), int(ver_s)
        if exp < time.time() or not secret:
            return None
        expected = hmac.new(secret.encode(), b"gold-v2:%d:%d:%d" %
                            (uid, exp, ver), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        with contextlib.closing(sqlite3.connect(
                Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
                timeout=2)) as conn:
            row = conn.execute("SELECT username,active,token_ver FROM gs_user WHERE id=?",
                               (uid,)).fetchone()
        if not row or not row[1] or int(row[2] or 0) != ver:
            return None
        admin = row[0].lower() in admins
        viewing = bool(jar.get("gold_viewing")) if admin else False
        return {"actor_id": uid, "admin": admin, "viewing": viewing,
                "owner": 0 if admin and not viewing else uid}
    except (ValueError, UnicodeError, sqlite3.Error, TypeError):
        return None


def preview_site():
    """Is THIS process the test site?

    It used to be two hardcoded account ids. Mohsen's own words: «لازم نیست
    که فقط برای دو تا کاربر تست بشه… خودم با هر اکانتی برای تست بهتره که از
    app.adaniamzo.com استفاده کنم». So the boundary is the SITE, not the
    account: the main container (which is what app.adaniamzo.com answers
    from) sets `AYAR_PREVIEW_ALL=1` and runs every update for every account;
    a customer artifact behind ayardevelop.com never sets it and runs only
    what has been published.
    """
    return os.environ.get("AYAR_PREVIEW_ALL") == "1"


def publisher(me):
    return bool(me and me.get("actor_id") == PUBLISHER
                and me.get("admin") and not me.get("viewing"))


class Store:
    def __init__(self, path, ledger=None):
        self.path = str(path)
        # The shops' ledger, read-only. Set by the gateway; a Store without it
        # is a policy-only store (CLI registration, unit tests of the flow).
        self.ledger = str(ledger) if ledger else None

    def ledger_requirements(self, catalogue=None):
        """Updates whose DATA the ledger already holds — so no build without
        them may be what customers run.

        Fails CLOSED: a configured ledger that cannot be read raises, and a
        version move refused is the answer, never «probably fine».
        """
        if not self.ledger:
            return {}
        cat = catalogue if catalogue is not None else registry()
        probes = {k: m for k, m in cat.items() if m.get("data_probe")}
        if not probes:
            return {}
        try:
            uri = Path(self.ledger).resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5)) as c:
                tables = {r[0] for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                need = {}
                for key, meta in probes.items():
                    wanted, query = DATA_PROBES[meta["data_probe"]]
                    if set(wanted) <= tables and c.execute(query).fetchone():
                        need[key] = meta
                return need
        except sqlite3.Error:
            raise ReleaseError("دفتر مغازه‌ها خوانده نشد؛ برای امنیت داده، "
                               "هیچ جابه‌جایی نسخه‌ای انجام نشد.")

    @staticmethod
    def _data_blocker(need, manifest, verb):
        """The refusal text for moving customers onto a build that lacks data
        support, or '' when the build carries everything the ledger needs."""
        missing = [m for k, m in need.items() if k not in (manifest or {})]
        if not missing:
            return ""
        m = missing[0]
        tool = ("با «%s»" % m["data_rollback"]) if m.get("data_rollback") else "با ابزار رسمی"
        return ("%s مسدود شد: دادهٔ دفترها الان به قالب آپدیت «%s» است و این نسخه آن را "
                "درست نمی‌خواند. بدون برگرداندن داده ممکن نیست — اول داده را %s برگردان."
                % (verb, m["title"], tool))

    def connect(self, readonly=False):
        uri = Path(self.path).resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
        conn = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def initialize(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(self.connect()) as c:
            # DELETE journal permits genuinely read-only directory mounts.
            c.executescript("""
                CREATE TABLE IF NOT EXISTS artifact(
                    id TEXT PRIMARY KEY, port INTEGER UNIQUE NOT NULL,
                    title TEXT NOT NULL, manifest TEXT NOT NULL, tests TEXT NOT NULL,
                    created INTEGER NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
                    stopped INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS control(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    revision INTEGER NOT NULL DEFAULT 0, stable TEXT NOT NULL,
                    candidate TEXT, previous TEXT);
                CREATE TABLE IF NOT EXISTS feature(
                    artifact TEXT NOT NULL, name TEXT NOT NULL, mode TEXT NOT NULL,
                    approved INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(artifact,name));
                CREATE TABLE IF NOT EXISTS audit(
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, actor INTEGER NOT NULL,
                    action TEXT NOT NULL, artifact TEXT, detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS metric(
                    artifact TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0,
                    errors INTEGER NOT NULL DEFAULT 0, elapsed REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS browser_error(
                    artifact TEXT PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0);
                -- One row per UPDATE, not per update-per-image. An update is
                -- live or it is not; which build happens to carry it is not
                -- something a shopkeeper should have to think about. Written
                -- the moment the update is created, long before any build, so
                -- a forgotten publish or a restarted server never loses the
                -- record that the work happened. Never deleted.
                CREATE TABLE IF NOT EXISTS update_state(
                    id TEXT PRIMARY KEY,
                    state TEXT NOT NULL DEFAULT 'pending',
                    created INTEGER NOT NULL DEFAULT 0,
                    changed INTEGER NOT NULL DEFAULT 0,
                    published INTEGER,
                    title TEXT NOT NULL DEFAULT '',
                    commit_sha TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '');
            """)

    @contextlib.contextmanager
    def transaction(self):
        with contextlib.closing(self.connect()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
                c.commit()
            except BaseException:
                c.rollback()
                raise

    # ── the update ledger ──────────────────────────────────────────────
    def record_update(self, key, title="", commit_sha="", created=None):
        """Note that an update EXISTS, durably, the moment it is written.

        Idempotent and state-preserving: calling it again on an update that
        is already public never demotes it. This is the half of the design
        that answers «شاید من یادم بره که ثبتش کنم» — the record does not
        wait for a build, a publish, or a commit to exist.
        """
        if not FEATURE.fullmatch(key or ""):
            raise ReleaseError("شناسهٔ آپدیت معتبر نیست.")
        now = int(time.time())
        with self.transaction() as c:
            c.execute("""INSERT INTO update_state(id,state,created,changed,title,commit_sha)
                         VALUES(?,'pending',?,?,?,?)
                         ON CONFLICT(id) DO UPDATE SET
                           title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE title END,
                           commit_sha=CASE WHEN excluded.commit_sha<>'' THEN excluded.commit_sha ELSE commit_sha END""",
                      (key, created or now, now, title, commit_sha))
            self.audit(c, 0, "update-record", None, {"update": key, "title": title})

    def update_rows(self):
        with contextlib.closing(self.connect(True)) as c:
            return {r["id"]: dict(r) for r in c.execute("SELECT * FROM update_state")}

    def updates(self, catalogue=None):
        """The catalogue merged with its durable state, newest first.

        An update present in the database but missing from the catalogue is
        still listed (as «بایگانی‌شده»): the shopkeeper published it once and
        deserves to keep seeing it, even if a later build dropped the entry.
        """
        try:
            cat = registry() if catalogue is None else catalogue
        except (OSError, ValueError):
            cat = {}
        rows = self.update_rows()
        out = []
        for key in dict.fromkeys(list(cat) + list(rows)):
            meta, st = cat.get(key), rows.get(key, {})
            out.append({
                "id": key,
                "title": (meta or {}).get("title") or st.get("title") or key,
                "detail": (meta or {}).get("detail", ""),
                "area": (meta or {}).get("area", "عیار"),
                "risk": (meta or {}).get("risk", "low"),
                "added": (meta or {}).get("added", ""),
                "dependencies": (meta or {}).get("dependencies", []),
                "state": st.get("state", "pending"),
                "created": st.get("created") or 0,
                "changed": st.get("changed") or 0,
                "published": st.get("published"),
                "note": st.get("note", ""),
                "in_catalogue": meta is not None,
            })
        out.sort(key=lambda u: (u["created"] or 0, u["added"] or "", u["id"]),
                 reverse=True)
        return out

    def set_update_state(self, me, ids, state, note=""):
        """Publish, hold or re-queue a set of updates — one atomic decision.

        Dependencies are enforced in BOTH directions, because the wrong half
        of a pair is worse than neither: publishing needs everything it
        depends on already public (or ticked in the same breath), and holding
        one back also holds back everything that leans on it.
        """
        if not publisher(me):
            raise ReleaseError("این عملیات فقط برای حساب مدیر انتشار مجاز است.")
        if state not in UPDATE_STATES:
            raise ReleaseError("وضعیت آپدیت نامعتبر است.")
        cat = registry()
        ids = [i for i in dict.fromkeys(ids or []) if i in cat]
        if not ids:
            raise ReleaseError("هیچ آپدیتی انتخاب نشده است.")
        rows = self.update_rows()
        live = {k for k, r in rows.items() if r.get("state") == "public"}
        chosen = set(ids)
        if state == "public":
            for key in ids:
                missing = [d for d in cat[key]["dependencies"]
                           if d not in live and d not in chosen]
                if missing:
                    raise ReleaseError("«%s» به آپدیت «%s» وابسته است؛ آن را هم انتخاب کن."
                                       % (cat[key]["title"], cat[missing[0]]["title"]))
        else:
            for key, meta in cat.items():
                if key in chosen or key not in live:
                    continue
                if any(d in chosen for d in meta["dependencies"]):
                    raise ReleaseError("«%s» روی این آپدیت سوار است؛ اول آن را نگه دار."
                                       % meta["title"])
        if state != "public":
            need = self.ledger_requirements(cat)
            stuck = [need[k]["title"] for k in ids if k in need]
            if stuck:
                raise ReleaseError("«%s» دادهٔ دفترها را تغییر داده است؛ نگه‌داشتن یا "
                                   "برگرداندنش بدون برگرداندن داده ممکن نیست." % stuck[0])
        now = int(time.time())
        with self.transaction() as c:
            for key in ids:
                c.execute("""INSERT INTO update_state(id,state,created,changed,published,title,note)
                             VALUES(?,?,?,?,?,?,?)
                             ON CONFLICT(id) DO UPDATE SET
                               state=excluded.state, changed=excluded.changed,
                               published=CASE WHEN excluded.state='public'
                                         THEN excluded.changed ELSE published END,
                               note=excluded.note""",
                          (key, state, now, now, now if state == "public" else None,
                           cat[key]["title"], note))
            c.execute("UPDATE control SET revision=revision+1")
            self.audit(c, me["actor_id"], "update-" + state, None,
                       {"updates": ids, "note": note})

    @staticmethod
    def audit(c, actor, action, artifact, detail):
        c.execute("INSERT INTO audit(at,actor,action,artifact,detail) VALUES(?,?,?,?,?)",
                  (int(time.time()), actor, action, artifact,
                   json.dumps(detail, ensure_ascii=False, sort_keys=True)))

    def register(self, artifact, port, title, manifest, tests, bootstrap=False):
        if not ARTIFACT.fullmatch(artifact) or not 3101 <= int(port) <= 3199:
            raise ReleaseError("شناسه یا پورت نسخه نامعتبر است.")
        if not title or len(title) > 200 or not tests.get("passed"):
            raise ReleaseError("نام نسخه و نتیجهٔ موفق تست لازم است.")
        with self.transaction() as c:
            if c.execute("SELECT 1 FROM artifact WHERE id=?", (artifact,)).fetchone():
                raise ReleaseError("این نسخه قبلاً ثبت شده است؛ ساخت تازه لازم است.")
            ctl = c.execute("SELECT * FROM control").fetchone()
            if bool(ctl) == bool(bootstrap):
                raise ReleaseError("وضعیت راه‌اندازی انتشار معتبر نیست.")
            c.execute("INSERT INTO artifact(id,port,title,manifest,tests,created) VALUES(?,?,?,?,?,?)",
                      (artifact, port, title, json.dumps(manifest, ensure_ascii=False),
                       json.dumps(tests, ensure_ascii=False), int(time.time())))
            # A build that no longer CARRIES an update customers already have
            # would silently take it away from them the moment it went live.
            live = {r[0] for r in c.execute(
                "SELECT id FROM update_state WHERE state='public'")}
            gone = [key for key in live if key not in manifest]
            if gone:
                raise ReleaseError("این نسخه آپدیت منتشرشدهٔ «%s» را ندارد؛ "
                                   "انتشارش عقب‌گرد است." % gone[0])
            # Anything the build brings that has never been seen is QUEUED,
            # never live: a new update always waits for a tick.
            now = int(time.time())
            for key, f in manifest.items():
                c.execute("INSERT OR IGNORE INTO update_state"
                          "(id,state,created,changed,title) VALUES(?,'pending',?,?,?)",
                          (key, now, now, f.get("title", "")))
            if bootstrap:
                c.execute("INSERT INTO control(singleton,stable) VALUES(1,?)", (artifact,))
            else:
                # `candidate` is only ever the NEWEST prepared build. Older
                # prepared-but-unpublished ones are not forgotten: they stay
                # in `artifact`, unstopped, and the release center lists every
                # one of them. Preparing twice in a row used to make the first
                # one unreachable — that is the «فقط یک نسخه» complaint.
                c.execute("UPDATE control SET candidate=?,revision=revision+1", (artifact,))
            self.audit(c, 0, "bootstrap" if bootstrap else "prepare", artifact, tests)

    def snapshot(self):
        with contextlib.closing(self.connect(True)) as c:
            c.execute("BEGIN")
            ctl = c.execute("SELECT * FROM control").fetchone()
            if not ctl:
                raise ReleaseError("مرکز انتشار هنوز راه‌اندازی نشده است.")
            out = dict(ctl)
            out["artifacts"] = {}
            for row in c.execute("SELECT * FROM artifact"):
                a = dict(row)
                a["manifest"] = json.loads(a["manifest"])
                a["tests"] = json.loads(a["tests"])
                a["features"] = {f["name"]: dict(f) for f in c.execute(
                    "SELECT * FROM feature WHERE artifact=?", (a["id"],))}
                metric = c.execute("SELECT * FROM metric WHERE artifact=?", (a["id"],)).fetchone()
                a["metrics"] = dict(metric) if metric else {"requests": 0, "errors": 0, "elapsed": 0}
                browser = c.execute("SELECT count FROM browser_error WHERE artifact=?", (a["id"],)).fetchone()
                a["metrics"]["browser_errors"] = browser[0] if browser else 0
                out["artifacts"][a["id"]] = a
            out["audit"] = [dict(r) for r in c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 40")]
        out["updates"] = self.updates()
        # Every build that is prepared, healthy and not yet the customers'
        # one — newest first. Plural on purpose.
        live = out["artifacts"].get(out["stable"]) or {}
        out["pending"] = sorted(
            (aid for aid, a in out["artifacts"].items()
             if aid != out["stable"] and not a["stopped"]
             and a["created"] >= live.get("created", 0)),
            key=lambda aid: out["artifacts"][aid]["created"], reverse=True)
        return out

    def change(self, me, action, artifact, revision, selected=None, *, system=False):
        """Version-level moves: approve, publish, stop (rollback), resume.

        Updates are NOT decided here any more — they have one global state
        each (`set_update_state`), so a tick means the same thing no matter
        which build happens to be carrying it.
        """
        if not publisher(me) and not (system and action == "stop"):
            raise ReleaseError("این عملیات فقط برای حساب مدیر انتشار مجاز است.")
        # Asked once, before the transaction, and only for the two moves that
        # change what customers run: publishing, and stopping the live build.
        # Stopping a waiting candidate touches no customer and must stay
        # possible even when the ledger cannot be read. The revision check
        # below guarantees the stable read here is still the stable.
        need = {}
        if action in ("publish", "stop"):
            with contextlib.closing(self.connect(True)) as c0:
                live = c0.execute("SELECT stable FROM control").fetchone()
            if action == "publish" or (live and artifact == live["stable"]):
                need = self.ledger_requirements()
        with self.transaction() as c:
            ctl = c.execute("SELECT * FROM control").fetchone()
            if not ctl or revision != ctl["revision"]:
                raise ReleaseError("وضعیت تغییر کرده است؛ صفحه را تازه کنید.")
            a = c.execute("SELECT * FROM artifact WHERE id=?", (artifact,)).fetchone()
            if not a:
                raise ReleaseError("این نسخه پیدا نشد.")
            stable = c.execute("SELECT created FROM artifact WHERE id=?",
                               (ctl["stable"],)).fetchone()
            # Any prepared build at least as new as the live one can be
            # published — not only the single newest «candidate». Preparing
            # a second build no longer buries the first.
            publishable = (not a["stopped"] and a["created"] >= (stable["created"] if stable else 0))
            if action in ("approve", "publish") and a["stopped"]:
                raise ReleaseError("این نسخه متوقف شده؛ اول از سرش بگیر.")
            if action in ("approve", "publish") and not publishable:
                raise ReleaseError("این نسخه از نسخهٔ فعلی قدیمی‌تر است؛ انتشارش عقب‌گرد است.")
            if action == "resume":
                if not a["stopped"]:
                    raise ReleaseError("این نسخه متوقف نیست.")
                c.execute("UPDATE artifact SET stopped=0,approved=0 WHERE id=?", (artifact,))
            elif action == "approve":
                c.execute("UPDATE artifact SET approved=1 WHERE id=?", (artifact,))
            elif action == "publish":
                if not json.loads(a["tests"]).get("passed"):
                    raise ReleaseError("تست خودکار این نسخه موفق نبوده است.")
                if artifact == ctl["stable"]:
                    raise ReleaseError("همین نسخه الان دست مشتری‌هاست؛ چیزی برای انتشار نیست.")
                blocked = self._data_blocker(need, json.loads(a["manifest"]), "انتشار")
                if blocked:
                    raise ReleaseError(blocked)
                c.execute("UPDATE artifact SET approved=1 WHERE id=?", (artifact,))
                c.execute("UPDATE control SET previous=stable,stable=?,"
                          "candidate=CASE WHEN candidate=? THEN NULL ELSE candidate END",
                          (artifact, artifact))
            elif action == "stop":
                if artifact == ctl["stable"]:
                    if not ctl["previous"]:
                        raise ReleaseError("نسخهٔ قبلی برای بازگشت موجود نیست.")
                    back = c.execute("SELECT manifest FROM artifact WHERE id=?",
                                     (ctl["previous"],)).fetchone()
                    blocked = self._data_blocker(
                        need, json.loads(back["manifest"]) if back else {}, "بازگشت")
                    if blocked:
                        raise ReleaseError(blocked)
                    c.execute("UPDATE control SET stable=previous,previous=NULL")
                elif artifact == ctl["candidate"]:
                    c.execute("UPDATE control SET candidate=NULL")
                c.execute("UPDATE artifact SET stopped=1,approved=0 WHERE id=?", (artifact,))
            else:
                raise ReleaseError("عملیات ناشناخته است.")
            c.execute("UPDATE control SET revision=revision+1")
            self.audit(c, 0 if system else me["actor_id"], action, artifact,
                       {"revision": revision})

    def observe(self, artifact, status, elapsed):
        with self.transaction() as c:
            c.execute("""INSERT INTO metric VALUES(?,1,?,?) ON CONFLICT(artifact)
                         DO UPDATE SET requests=requests+1,errors=errors+excluded.errors,
                         elapsed=elapsed+excluded.elapsed""",
                      (artifact, int(status >= 500), elapsed))

    def browser_error(self, artifact):
        with self.transaction() as c:
            c.execute("INSERT INTO browser_error VALUES(?,1) ON CONFLICT(artifact) DO UPDATE SET count=count+1", (artifact,))


def feature_state(me=None, artifact=None):
    """Which updates THIS process switches on, for everybody it serves.

    Three answers, in order:
      • the test site runs everything, for every account — that is the whole
        point of having a test site;
      • a customer build runs exactly what has been published, read from the
        one global `update_state` row per update, so a tick means the same
        thing regardless of which build is carrying it;
      • anything unreadable — no catalogue, no database, a corrupt file —
        is answered with «off». Fail closed: a customer never gets an
        unpublished change because a disk hiccuped.

    `me` is accepted and ignored; the account stopped deciding this when the
    two-tester rule went away.
    """
    try:
        cat = registry()
    except (OSError, ValueError):
        return {}
    if preview_site():
        # `AYAR_PREVIEW_HOLD=a,b` keeps named updates OFF on a test process —
        # for a suite that has to exercise the build customers still run
        # while a replacement for it waits to be published. Nothing sets it
        # in production.
        held = {x.strip() for x in os.environ.get("AYAR_PREVIEW_HOLD", "").split(",") if x.strip()}
        return {key: key not in held for key in cat}
    path = os.environ.get("AYAR_RELEASE_DB")
    if not path:
        return {key: False for key in cat}
    try:
        with contextlib.closing(Store(path).connect(True)) as c:
            live = {r[0] for r in c.execute(
                "SELECT id FROM update_state WHERE state='public'")}
    except (OSError, sqlite3.Error, ValueError):
        return {key: False for key in cat}
    return {key: key in live for key in cat}
