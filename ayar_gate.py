"""The عیار gateway: which lane answers, and the door to the release centre.

ROUTING IS BY SITE, NEVER BY ACCOUNT
------------------------------------
    ayardevelop.com, www.ayardevelop.com  →  stable lane, always
    app.adaniamzo.com  /apps/gold*, /api/gold/*  →  test lane
    /api/gold/ai/*  →  the main container (one shared model router)
    anything else on the personal host  →  the main container

Mohsen asked for exactly one distinction — test site versus customer site — and
for the per-account business to be deleted. It is: nothing here reads an
account to decide which build answers. A production host can never be named as
a test host either; `test_hosts` subtracts them, so no configuration mistake
can put unpublished code in front of a customer.

IDENTITY COMES FROM THE CUSTOMERS' LEDGER
-----------------------------------------
Always, even for a request arriving at the test site. The test site runs on a
*copy* of the ledger now, and authority read from a copy is worth nothing:
anyone able to write the copy could make themselves the publisher. So the
cookie is verified against the real book, read-only.

THE CENTRE IS ON THE CUSTOMERS' DOMAIN ONLY
-------------------------------------------
404 everywhere else, for the same reason.
"""

from __future__ import annotations

import http.client
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ayar_control                      # noqa: E402
import ayar_lanes                        # noqa: E402
import ayar_notify                       # noqa: E402
import ayar_outbox                       # noqa: E402
import ayar_publish                      # noqa: E402
import ayar_queue                        # noqa: E402

CONTROL = "/api/gold/releases"
PRODUCTION_HOSTS = {"ayardevelop.com", "www.ayardevelop.com"}
DEFAULT_TEST_HOSTS = "app.adaniamzo.com"
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade"}
HEALTH_TTL = 5.0
MONITOR_EVERY = 10.0
FAILURES_BEFORE_ROLLBACK = 3
MAX_BODY = 16 * 1024 * 1024


def test_hosts():
    raw = os.environ.get("AYAR_TEST_HOSTS", DEFAULT_TEST_HOSTS)
    names = {h.strip().lower() for h in raw.split(",") if h.strip()}
    return names - PRODUCTION_HOSTS          # never negotiable


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        self.store = ayar_control.Store()
        self.ledger = os.environ.get(
            "AYAR_LEDGER_DB", str(ayar_lanes.LIVE_LEDGER))
        self.secret = os.environ.get("SESSION_SECRET", "")
        self.admins = [a.strip().lower()
                       for a in os.environ.get("GOLD_ADMINS", "").split(",")
                       if a.strip()]
        self.main_port = int(os.environ.get("AYAR_MAIN_PORT", "3000"))
        self.test_hosts = test_hosts()
        self.lock = threading.Lock()
        self._health = {}
        self._fails = {}
        self._state = None
        self._state_at = 0.0
        self._csrf = {}
        self._release = {}

    # ------------------------------------------------------------ state cache

    def state(self):
        """Lane rows and revision, cached for a second.

        A read per request would be correct but wasteful on a two-core box;
        a second is short enough that a swap is picked up between requests,
        which is all "zero downtime" requires.
        """
        with self.lock:
            if self._state and time.monotonic() - self._state_at < 1.0:
                return self._state
        try:
            state = self.store.state()
        except Exception:
            return self._state or {"revision": 0, "lanes": {},
                                   "published_commit": "", "degraded": True}
        with self.lock:
            self._state = state
            self._state_at = time.monotonic()
        return state

    def invalidate(self):
        with self.lock:
            self._state_at = 0.0

    # ---------------------------------------------------------------- health

    def healthy(self, lane):
        port = int((lane or {}).get("port") or 0)
        if not port:
            return False
        key = (port, lane.get("commit_sha"))
        now = time.monotonic()
        with self.lock:
            hit = self._health.get(key)
            if hit and now - hit[0] < HEALTH_TTL:
                return hit[1]
        ok, _ = ayar_lanes.probe(port, expect_commit=lane.get("commit_sha") or "",
                                 tries=1)
        with self.lock:
            self._health[key] = (now, ok)
        return ok

    def lane_for(self, host, path):
        """(lane_name, lane_row) for this request, or (None, None) for main."""
        state = self.state()
        lanes = state.get("lanes") or {}
        if host in PRODUCTION_HOSTS:
            return "stable", lanes.get("stable") or {}
        if host in self.test_hosts and (
                path.startswith("/apps/gold") or path.startswith("/api/gold/")):
            lane = lanes.get("test") or {}
            if lane.get("container") and self.healthy(lane):
                return "test", lane
            # A dead test lane must never fall through to the customers' build:
            # that would hide a broken test site behind a working one and the
            # whole point is that Mohsen finds out.
            return "test", lane
        return None, None

    # --------------------------------------------------------------- monitor

    def monitor(self):
        while True:
            time.sleep(MONITOR_EVERY)
            try:
                self._watch()
            except Exception:
                pass

    def _watch(self):
        state = self.state()
        for name in ("stable", "test"):
            lane = (state.get("lanes") or {}).get(name) or {}
            if not lane.get("container"):
                continue
            ok = self.healthy(lane)
            key = name
            with self.lock:
                self._fails[key] = 0 if ok else self._fails.get(key, 0) + 1
                failures = self._fails[key]
            if ok or failures < FAILURES_BEFORE_ROLLBACK:
                continue
            if name == "test":
                ayar_notify.alarm(
                    "سایت تست جواب نمی‌دهد",
                    "کانتینر %s روی پورت %s" % (lane.get("container"),
                                                lane.get("port")))
                with self.lock:
                    self._fails[key] = 0
                continue
            previous = (state.get("lanes") or {}).get("previous") or {}
            if not previous.get("container") or not self.healthy(previous):
                ayar_notify.alarm(
                    "نسخهٔ مشتری‌ها جواب نمی‌دهد و نسخهٔ قبلی هم سالم نیست",
                    "دستی لازم است: ayar doctor")
                with self.lock:
                    self._fails[key] = 0
                continue
            try:
                system = {"actor_id": ayar_control.PUBLISHER_UID,
                          "admin": True, "viewing": False}
                result = ayar_publish.rollback(
                    self.store, system, why="سلامت خودکار", actor=0)
                ayar_notify.health_rollback(
                    lane.get("commit_sha", ""), result.get("target", ""),
                    "سه بار پشت سر هم جواب نداد")
            except Exception as exc:
                ayar_notify.alarm("برگشت خودکار شکست خورد", str(exc)[:300])
            finally:
                with self.lock:
                    self._fails[key] = 0
                self.invalidate()

    # ------------------------------------------------------------- versions

    def release_view(self, name):
        """What a page is told about its version, injected with the token.

        `version` is the number customers are on; `ahead` (test site only) is
        how many updates are waiting on top of it; `release` is the one set of
        notes customers are shown once — always the customers' CURRENT
        version, on the test site too, so Mohsen sees there exactly what they
        see. Cached per (revision, lane commits): a publish bumps the revision
        and is picked up with the state, within a second.

        Never raises. A page is served with or without a number; a failure
        here costs the number, never the page.
        """
        if name not in ("stable", "test"):
            return {}
        state = self.state()
        lanes = state.get("lanes") or {}
        stable = (lanes.get("stable") or {}).get("commit_sha") or ""
        mine = (lanes.get(name) or {}).get("commit_sha") or ""
        key = (name, state.get("revision"), stable, mine)
        with self.lock:
            hit = self._release.get(key)
        if hit is not None:
            return hit
        view = {}
        try:
            named = self.store.release_for(stable)
            if named:
                view["version"] = named["version"]
                view["release"] = {
                    "seq": named["seq"], "version": named["version"],
                    "notes": named["notes"], "at": named["published_at"]}
            if name == "test" and mine and mine != stable:
                updates, _ = ayar_queue.build(stable, mine)
                view["ahead"] = len([u for u in updates if not u.removed])
        except Exception:
            return view         # not cached: the next page asks again
        with self.lock:
            if len(self._release) > 32:
                self._release.clear()
            self._release[key] = view
        return view

    # ------------------------------------------------------------------ csrf

    def csrf_for(self, actor):
        with self.lock:
            token = self._csrf.get(actor)
            if not token:
                token = secrets.token_urlsafe(24)
                self._csrf[actor] = token
            return token


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "ayar"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, fmt, *args):
        pass                    # never log cookies, paths or ledger payloads

    def reply(self, data, status=200, ctype="application/json; charset=utf-8",
              extra=()):
        body = data if isinstance(data, bytes) else json.dumps(
            data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def me(self):
        s = self.server
        try:
            return ayar_control.identity(self.headers.get("Cookie"), s.ledger,
                                         s.secret, s.admins)
        except Exception:
            return None

    do_HEAD = do_GET = do_POST = lambda self: self.dispatch()

    def dispatch(self):
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self.reply({"ok": False,
                        "error": "مرکز انتشار موقتاً در دسترس نیست."}, 503)

    # ----------------------------------------------------------------- route

    def route(self):
        if not self.path.startswith("/") or self.path.startswith("//"):
            self.reply({"ok": False}, 400)
            return
        if self.headers.get("Transfer-Encoding"):
            self.reply({"ok": False, "error": "length required"}, 411)
            return
        path = urlsplit(self.path).path
        host = (self.headers.get("Host", "").split(":")[0] or "").lower()

        if path in ("/service-worker.js", "/apps/gold/service-worker.js"):
            worker = Path(__file__).with_name("public") / "ayar-service-worker.js"
            self.reply(worker.read_bytes(),
                       ctype="text/javascript; charset=utf-8")
            return

        if path == CONTROL or path.startswith(CONTROL + "/"):
            if host not in PRODUCTION_HOSTS:
                self.reply({"ok": False, "error": "not found"}, 404)
                return
            self.centre(path, self.me())
            return

        self.proxy(path, host)

    # ----------------------------------------------------------------- proxy

    def proxy(self, path, host):
        server = self.server
        state = server.state()
        name, lane = server.lane_for(host, path)

        shared = path.startswith("/api/gold/ai/")
        if name is None or shared:
            port, commit, is_lane = server.main_port, "", False
        else:
            port = int(lane.get("port") or 0)
            commit = lane.get("commit_sha") or ""
            is_lane = True
            if not port:
                self.reply({"ok": False,
                            "error": "این سایت هنوز نسخه‌ای ندارد."}, 503)
                return

        token = "%s:%s" % (commit[:12] or "main", state.get("revision", 0))
        auth_path = (path.startswith("/api/gold/auth/") or
                     path in ("/login", "/login/", "/apps/gold/login",
                              "/apps/gold/login/"))
        if self.command == "POST" and is_lane and not auth_path:
            if self.headers.get("X-Ayar-Release") != token:
                self.reply({"ok": False, "release_changed": True,
                            "error": "نسخه تغییر کرده است. اطلاعات فرم روی "
                                     "صفحه است؛ آن را نگه دار و صفحه را تازه کن."},
                           409)
                return

        length = int(self.headers.get("Content-Length", "0") or 0)
        if not 0 <= length <= MAX_BODY:
            self.reply({"ok": False, "error": "body too large"}, 413)
            return
        payload = self.rfile.read(length) if length else None

        extra_hop = {v.strip().lower()
                     for v in self.headers.get("Connection", "").split(",")}
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP | extra_hop
                   and not k.lower().startswith("x-ayar-")}
        headers["Accept-Encoding"] = "identity"

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        try:
            conn.request(self.command, self.path, payload, headers)
            response = conn.getresponse()
            status = response.status
            ctype = response.getheader("Content-Type", "")
            is_html = "text/html" in ctype and self.command != "HEAD"
            body = response.read(8 * 1024 * 1024 + 1) if is_html else None
            if body is not None and len(body) > 8 * 1024 * 1024:
                raise RuntimeError("oversized shell")
            if is_lane and response.getheader("X-Ayar-Artifact") != commit:
                raise RuntimeError("backend identity mismatch")
            if is_html and status == 200 and body and b"</head>" in body:
                body = body.replace(
                    b"</head>", self.inject(token, name, server.release_view(name)), 1)

            private = "html" in ctype or path.startswith("/api/")
            drop = HOP | {"content-length", "x-ayar-artifact", "server", "date"}
            if private:
                drop |= {"cache-control", "etag"}
            self.send_response(status)
            for k, v in response.getheaders():
                if k.lower() not in drop:
                    self.send_header(k, v)
            if private:
                self.send_header("Cache-Control", "private, no-store")
            elif not response.getheader("Cache-Control"):
                self.send_header("Cache-Control", "no-cache")
            if is_lane:
                self.send_header("X-Ayar-Lane", name)
                self.send_header("X-Ayar-Commit", commit[:12])
            if body is not None:
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            else:
                self.end_headers()
                if self.command != "HEAD":
                    while True:
                        chunk = response.read(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            try:
                self.reply({"ok": False,
                            "error": "این نسخه پاسخ نداد."}, 502)
            except Exception:
                pass
        finally:
            conn.close()

    @staticmethod
    def inject(token, lane, view=None):
        config = {"token": token, "lane": lane or "main"}
        config.update(view or {})
        # Raw UTF-8 keeps twenty Persian bullets a third of the size \uXXXX
        # would make them; everything that could end the <script> or trip an
        # older JS parser is escaped instead.
        blob = json.dumps(config, ensure_ascii=False)
        for raw, safe in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"),
                          ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
            blob = blob.replace(raw, safe)
        return (
            "<script>window.__AYAR_RELEASE__=" + blob + ";"
            "(function(){var f=window.fetch;window.fetch=function(i,o){"
            "var u=new URL(typeof i==='string'?i:i.url,location.href);"
            "if(u.origin===location.origin&&u.pathname.indexOf('/api/gold/')===0){"
            "o=Object.assign({},o||{});var h=new Headers(o.headers||(i&&i.headers)||{});"
            "h.set('X-Ayar-Release',window.__AYAR_RELEASE__.token);o.headers=h;}"
            "return f.call(this,i,o);};})();</script>").encode() + b"</head>"

    # ---------------------------------------------------------------- centre

    def centre(self, path, me):
        server = self.server
        if not ayar_control.is_publisher(me):
            if me:
                ayar_notify.alarm(
                    "تلاش برای باز کردن مرکز انتشار",
                    "حساب %s" % (me or {}).get("actor_id"))
            self.reply({"ok": False, "error": "not found"}, 404)
            return
        actor = int(me["actor_id"])
        csrf = server.csrf_for(actor)
        cookie = ("ayar_centre_csrf=%s; Path=%s; HttpOnly; Secure; "
                  "SameSite=Strict" % (csrf, CONTROL))

        if self.command in ("GET", "HEAD"):
            if path in (CONTROL + "/center", CONTROL + "/center/"):
                page = Path(__file__).with_name("public") / "ayar-centre.html"
                self.reply(page.read_bytes(), ctype="text/html; charset=utf-8",
                           extra=(("Set-Cookie", cookie),))
                return
            if path == CONTROL:
                self.reply({"ok": True, "csrf": csrf, "state": self.snapshot()},
                           extra=(("Set-Cookie", cookie),))
                return
            self.reply({"ok": False, "error": "not found"}, 404)
            return

        origin = urlsplit(self.headers.get("Origin", "")).netloc
        if origin != self.headers.get("Host"):
            self.reply({"ok": False, "error": "origin"}, 403)
            return
        sent = ""
        for part in (self.headers.get("Cookie") or "").split(";"):
            if part.strip().startswith("ayar_centre_csrf="):
                sent = part.strip().split("=", 1)[1]
        if not sent or not secrets.compare_digest(sent, csrf):
            self.reply({"ok": False, "error": "csrf"}, 403)
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        # Release notes ride in the body now: twenty Persian bullets are
        # ~12 KB of UTF-8 before the ticks and the code.
        if not 0 < length <= 65536:
            self.reply({"ok": False, "error": "body"}, 400)
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self.reply({"ok": False, "error": "json"}, 400)
            return

        action = str(body.get("action") or "")
        ticked = [str(t)[:64] for t in (body.get("updates") or [])][:200]
        notes = body.get("notes")
        if not isinstance(notes, (list, str)):
            notes = None
        bump = str(body.get("bump") or "minor")[:16]
        try:
            if action == "request":
                result = ayar_publish.request(server.store, me, ticked, actor,
                                              notes=notes, bump=bump)
            elif action == "publish":
                result = ayar_publish.publish(
                    server.store, me, ticked, str(body.get("code") or ""), actor,
                    notes=notes, bump=bump)
            elif action == "rollback":
                result = ayar_publish.rollback(
                    server.store, me, str(body.get("why") or "")[:200], actor)
            elif action == "remove":
                result = self.remove(str(body.get("id") or ""), actor)
            else:
                self.reply({"ok": False, "error": "عملیات ناشناخته است."}, 400)
                return
        except (ayar_publish.PublishError, ayar_control.ControlError,
                ayar_queue.QueueError, ayar_lanes.LaneError) as exc:
            self.reply({"ok": False, "error": ayar_queue.message(exc),
                        "blocked": ayar_queue.blocked_by(exc)}, 409)
            return
        server.invalidate()
        result["state"] = self.snapshot()
        self.reply(result)

    def remove(self, uid, actor):
        """Revert an update, then rebuild the test site behind the response.

        The revert itself takes a second; rebuilding the image takes minutes,
        which is far longer than a browser will wait. So the answer returns as
        soon as the history is correct, and the lane catches up in a thread —
        with a Telegram notice either way, so a failure there is never silent.
        """
        store = self.server.store
        base = ayar_publish.published_base(store)
        head = ayar_queue.rev("HEAD")
        cat = ayar_queue.catalogue()
        updates, _ = ayar_queue.build(base, head, cat)
        target = next((u for u in updates if u.id == uid), None)
        if target is None:
            raise ayar_queue.QueueError("آپدیت «%s» در صف نیست." % uid)
        sha, n = ayar_queue.remove(uid, base, head, cat)
        store.mark_removed(uid, actor)
        ayar_notify.update_removed(uid, target.title, n)

        def rebuild():
            try:
                ok, note = ayar_lanes.swap(store, "test", sha)
                if ok:
                    ayar_notify.test_updated(sha, "حذف «%s»" % target.title, [uid])
                    ayar_lanes.reap(store)
                else:
                    ayar_notify.test_failed(sha, "حذف «%s»" % target.title,
                                            note.splitlines()[0][:200], "")
            except Exception as exc:
                ayar_notify.alarm("بازسازی سایت تست بعد از حذف شکست خورد",
                                  str(exc)[:300])
        threading.Thread(target=rebuild, daemon=True).start()
        return {"ok": True, "removed": uid, "commits": n, "commit": sha,
                "rebuilding": True}

    def snapshot(self):
        store = self.server.store
        state = store.state()
        try:
            info = ayar_publish.plan(store)
        except Exception as exc:
            info = {"updates": [], "loose": [], "error": str(exc)}
        os.environ.setdefault("AYAR_OUTBOX", str(ayar_lanes.OUTBOX))
        pending = store.open_approval("publish")
        asked = (pending or {}).get("payload", {})
        queue = info.get("updates", [])

        def lane(n):
            row = state["lanes"].get(n) or {}
            named = store.release_for(row.get("commit_sha", "")) or {}
            return {
                "commit": row.get("commit_sha", ""),
                "port": row.get("port", 0),
                "healthy": self.server.healthy(row),
                "version": named.get("version", ""),
            }
        lanes = {n: lane(n) for n in ayar_control.LANES}
        # The test site is not a version of its own: it is what customers
        # have, plus the updates waiting on top of it.
        lanes["test"]["base"] = lanes["stable"]["version"]
        lanes["test"]["ahead"] = len([u for u in queue if not u.get("removed")])
        return {
            "revision": state["revision"],
            "published_commit": state["published_commit"],
            "previous_commit": state["previous_commit"],
            "published_at": state["published_at"],
            "lanes": lanes,
            "queue": queue,
            "loose": info.get("loose", []),
            "error": info.get("error", ""),
            "awaiting_code": bool(pending),
            "awaiting_for": asked.get("updates", []),
            "awaiting_version": asked.get("version", ""),
            "awaiting_notes": asked.get("notes", []),
            "next_versions": store.next_versions(),
            "releases": [
                {"version": r["version"], "commit": r["commit_sha"],
                 "notes": r["notes"], "updates": len(r["updates"]),
                 "at": r["published_at"]}
                for r in store.releases(12)],
            "limits": {"notes": ayar_control.NOTES_MAX,
                       "note": ayar_control.NOTE_MAX,
                       "total": ayar_control.NOTES_TOTAL_MAX},
            "outbox": len(ayar_outbox.read(200)),
            "history": store.history(30),
        }


def main():
    port = int(os.environ.get("PORT", "3080"))
    store = ayar_control.Store()
    store.initialize()
    server = Gateway(("127.0.0.1", port), Handler)
    threading.Thread(target=server.monitor, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
