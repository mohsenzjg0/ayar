"""Small, stable release control plane and authenticated Ayar reverse proxy.

Only fixed loopback ports registered by the host preparation command can be
routed. The service has no Docker socket, shell API or writable ledger mount.
"""
import contextlib
import http.client
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
import ayar_releases as releases

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailer", "transfer-encoding", "upgrade"}
CONTROL = "/api/gold/releases"
# The customers' door. It answers from the published build and nothing else,
# and no setting can turn one of these names into a test site.
PRODUCTION_HOSTS = frozenset(("ayardevelop.com", "www.ayardevelop.com"))
# The test site. Caddy sends only عیار's own paths on this name here
# (deploy/Caddyfile); everything else on it stays with the main container.
DEFAULT_PREVIEW_HOSTS = "app.adaniamzo.com"
# How long one health answer about a build is trusted by the request path.
# The monitor refreshes it every ten seconds; a request never waits longer
# than one check for it.
HEALTH_TTL = 5.0


def host_names(value):
    items = value.split(",") if isinstance(value, str) else (value or ())
    return frozenset(h.strip().lower() for h in items if h and h.strip()) - PRODUCTION_HOSTS


def health(a):
    conn = http.client.HTTPConnection("127.0.0.1", a["port"], timeout=3)
    try:
        conn.request("GET", "/api/gold/release-health")
        response = conn.getresponse()
        body = json.loads(response.read(8192))
        return response.status == 200 and body.get("ok") and body.get("artifact") == a["id"]
    except Exception:
        return False
    finally:
        conn.close()


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, address, store, ledger, secret, admins, main_port=3000,
                 preview_hosts=None):
        super().__init__(address, Handler)
        self.preview_hosts = host_names(
            os.environ.get("AYAR_PREVIEW_HOSTS", DEFAULT_PREVIEW_HOSTS)
            if preview_hosts is None else preview_hosts)
        self.health_seen = {}
        self.store, self.ledger, self.secret, self.admins = store, ledger, secret, admins
        # Every version move the gateway makes — Mohsen's and the health
        # monitor's — asks the shops' ledger whether the target build can
        # still read it.
        if getattr(store, "ledger", None) is None:
            store.ledger = str(ledger)
        self.blocked_stop = {}
        self.main_port = main_port
        self.last_good = store.snapshot()
        self.lock = threading.Lock()
        self.health_failures = {}
        self.last_browser_error = {}

    def snapshot(self):
        try:
            snap = self.store.snapshot()
            with self.lock:
                self.last_good = snap
            return snap
        except (sqlite3.Error, ValueError, OSError):
            # Preserve established stable service, never grant preview from a
            # corrupt control DB. Mutations still fail rather than pretend OK.
            with self.lock:
                return {**self.last_good, "candidate": None, "degraded": True}

    def healthy(self, a):
        now = time.monotonic()
        with self.lock:
            seen = self.health_seen.get(a["id"])
        if seen and now - seen[0] < HEALTH_TTL:
            return seen[1]
        ok = bool(health(a))
        with self.lock:
            self.health_seen[a["id"]] = (time.monotonic(), ok)
        return ok

    def target(self, snap, preview):
        """The build that answers a request — read from the release store only.

        A customer's door always gets `stable`. The test site gets the official
        candidate (`control.candidate`: prepared, tested, not stopped, not
        older than stable) while that exact build answers its health check,
        and `stable` otherwise. Never «the newest container» or a port: a
        build nobody registered cannot be reached from here at all.
        """
        stable = snap["stable"]
        candidate = snap.get("candidate")
        if (preview and candidate and candidate in (snap.get("pending") or ())
                and candidate in snap["artifacts"]
                and self.healthy(snap["artifacts"][candidate])):
            return candidate
        return stable

    def monitor(self):
        while True:
            time.sleep(10)
            snap = self.snapshot()
            for aid in {snap.get("candidate"), snap["stable"]} - {None}:
                ok = bool(health(snap["artifacts"][aid]))
                with self.lock:
                    self.health_seen[aid] = (time.monotonic(), ok)
                self.health_failures[aid] = 0 if ok else self.health_failures.get(aid, 0) + 1
                if self.health_failures[aid] < 3:
                    continue
                # Only a demonstrably healthy fallback can replace stable.
                if aid == snap["stable"] and (not snap.get("previous") or not
                        health(snap["artifacts"][snap["previous"]])):
                    continue
                try:
                    self.store.change(None, "stop", aid, snap["revision"], system=True)
                    with self.store.transaction() as c:
                        self.store.audit(c, 0, "health-stop", aid, {"consecutive_failures": 3})
                except releases.ReleaseError as exc:
                    # An automatic rollback onto a build that misreads the
                    # ledger is refused like a manual one. Say so once per
                    # state, not every ten seconds.
                    if self.blocked_stop.get(aid) != snap["revision"]:
                        self.blocked_stop[aid] = snap["revision"]
                        try:
                            with self.store.transaction() as c:
                                self.store.audit(c, 0, "health-stop-blocked", aid,
                                                 {"reason": str(exc)[:300]})
                        except (releases.ReleaseError, sqlite3.Error):
                            pass
                except sqlite3.Error:
                    pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, fmt, *args):
        pass  # Never log cookies, ledger payloads, or query strings.

    def reply(self, data, status=200, ctype="application/json; charset=utf-8", extra=()):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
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
        return releases.identity(self.headers.get("Cookie"), s.ledger, s.secret, s.admins)

    def do_HEAD(self):
        self.dispatch()

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def dispatch(self):
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self.reply({"ok": False, "error": "مرکز انتشار موقتاً در دسترس نیست؛ دوباره تلاش کنید."}, 503)

    def route(self):
        path = urlsplit(self.path).path
        if not self.path.startswith("/") or self.path.startswith("//"):
            self.reply({"ok": False}, 400)
            return
        if self.headers.get("Transfer-Encoding"):
            self.reply({"ok": False, "error": "length required"}, 411)
            return
        me = self.me()
        snap = self.server.snapshot()
        host = self.headers.get("Host", "").split(":")[0].lower()
        preview = host in self.server.preview_hosts
        if path == CONTROL + "/client-error":
            aid = self.server.target(snap, preview)
            if (self.command != "POST" or not me or
                    urlsplit(self.headers.get("Origin", "")).netloc != self.headers.get("Host") or
                    self.headers.get("X-Ayar-Release") != aid + ":" + str(snap["revision"])):
                self.reply({"ok": False}, 403)
                return
            now = time.monotonic()
            key = me["actor_id"]
            with self.server.lock:
                last = self.server.last_browser_error.get(key, 0)
                if now - last > 60:
                    self.server.last_browser_error[key] = now
                    self.server.store.browser_error(aid)
            # Count only; don't accept stack traces, page contents or messages.
            self.reply({"ok": True})
            return
        if path == CONTROL or path.startswith(CONTROL + "/"):
            # Publishing happens on the customers' domain only. The test site
            # never had this door (its /api/gold/* used to end at the main
            # container, which 404s it), and routing that site through here
            # must not quietly open a second one.
            if preview:
                self.reply({"ok": False, "error": "not found"}, 404)
                return
            self.control(path, me, snap)
            return
        # Install one neutral, network-only worker for Ayar; no cached variant
        # can survive a logout/account change or an offline navigation.
        if path in ("/service-worker.js", "/apps/gold/service-worker.js"):
            self.reply(Path(__file__).with_name("public").joinpath("ayar-service-worker.js").read_bytes(),
                       ctype="text/javascript; charset=utf-8")
            return
        # The build is chosen by the SITE, never by the account: the customers'
        # domain always answers from the published build, and the test site
        # (app.adaniamzo.com/apps/gold/) from the prepared candidate while it
        # is healthy — for every account, and for nobody-signed-in too, so the
        # candidate's own login page is what a fresh browser sees there.
        #
        # Logging in must keep working across a publish, so those paths are
        # exempt from the version-token check below; everything else still
        # gets it, because a publish swaps the backend under whatever page
        # is already open.
        auth_path = (path.startswith("/api/gold/auth/") or
                     path in ("/login", "/login/", "/apps/gold/login", "/apps/gold/login/"))
        aid = self.server.target(snap, preview)
        a = snap["artifacts"][aid]
        # Main-domain system-admin sessions retain their existing door on any
        # other name. They cannot publish or join preview by impersonating a
        # gold username. Never on the test site: a request there without a
        # gold cookie is a stranger on the way to the CANDIDATE's login form,
        # not a reason to hand it the main container's copy of the shop.
        legacy = not me and not preview and host not in PRODUCTION_HOSTS
        # AI borrows the existing bot's initialized model router. It is a
        # single shared service, not another bot/credential pool per web image.
        # The preparation lane freezes gold_ai.py until a maintenance release.
        shared_service = path.startswith("/api/gold/ai/")
        port = self.server.main_port if legacy or shared_service else a["port"]
        token = aid + ":" + str(snap["revision"])
        if self.command == "POST" and not auth_path and not legacy:
            if self.headers.get("X-Ayar-Release") != token:
                self.reply({"ok": False, "release_changed": True,
                            "error": "نسخه تغییر کرده است. اطلاعات فرم هنوز روی صفحه است؛ پیش از ادامه آن را نگه دارید و سپس صفحه را تازه کنید."}, 409)
                return
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 16 * 1024 * 1024:
            self.reply({"ok": False, "error": "body too large"}, 413)
            return
        payload = self.rfile.read(length) if length else None
        extra_hop = {v.strip().lower() for v in self.headers.get("Connection", "").split(",")}
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP | extra_hop
                   and not k.lower().startswith("x-ayar-")}
        headers["Accept-Encoding"] = "identity"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        start = time.monotonic()
        status = 502
        try:
            conn.request(self.command, self.path, payload, headers)
            response = conn.getresponse()
            status = response.status
            ctype = response.getheader("Content-Type", "")
            is_html = "text/html" in ctype and self.command != "HEAD"
            # Exports can exceed the gateway's memory budget. Only the small
            # HTML shell is buffered; JSON/PDF/backups are streamed unchanged.
            body = response.read(8 * 1024 * 1024 + 1) if is_html else None
            if body is not None and len(body) > 8 * 1024 * 1024:
                raise RuntimeError("oversized shell")
            if not legacy and not shared_service and response.getheader("X-Ayar-Artifact") != aid:
                raise RuntimeError("backend artifact mismatch")
            if is_html and status == 200 and b"</head>" in body:
                config = json.dumps({"token": token, "candidate": aid != snap["stable"],
                                     "publisher": releases.publisher(me)}).replace("<", "\\u003c")
                script = ("<script>window.__AYAR_RELEASE__=" + config + ";" +
                    "(function(){var f=window.fetch;window.fetch=function(input,init){"
                    "var u=new URL(typeof input==='string'?input:input.url,location.href);"
                    "if(u.origin===location.origin&&u.pathname.indexOf('/api/gold/')===0){"
                    "init=Object.assign({},init||{});var h=new Headers(init.headers||(input&&input.headers)||{});"
                    "h.set('X-Ayar-Release',window.__AYAR_RELEASE__.token);init.headers=h;}"
                    "return f.call(this,input,init);};"
                    "function report(){f('/api/gold/releases/client-error',{method:'POST',"
                    "headers:{'X-Ayar-Release':window.__AYAR_RELEASE__.token}}).catch(function(){});}"
                    "window.addEventListener('error',report);window.addEventListener('unhandledrejection',report);"
                    "})();</script>").encode()
                body = body.replace(b"</head>", script + b"</head>", 1)
            # The shell and every API answer carry the release token and the
            # person's own ledger: those may never be stored. Branding (icons,
            # marks, screenshots, faces) is the same bytes for every account
            # and release, and the app already gives it a long life — forcing
            # no-cache on it here would re-fetch ~600KB on every navigation.
            private = "html" in ctype or path.startswith("/api/")
            # send_response writes its own Server/Date; forwarding the
            # backend's too sends each header twice and names both Pythons.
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
            # Name the build only when a build answered. The main container
            # (legacy door, shared AI service) is not an artifact, and a header
            # claiming otherwise is how the test site's routing looked right
            # while it was not.
            if not legacy and not shared_service:
                self.send_header("X-Ayar-Artifact", aid)
            if not legacy:
                self.send_header("X-Ayar-Release", token)
            if body is not None:
                self.send_header("Content-Length", str(len(body)))
            elif response.getheader("Content-Length"):
                self.send_header("Content-Length", response.getheader("Content-Length"))
            self.end_headers()
            if self.command != "HEAD":
                if body is not None:
                    self.wfile.write(body)
                else:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        except (OSError, http.client.HTTPException, RuntimeError):
            status = 502
            # Never retry a write on another backend: it may already be saved.
            self.reply({"ok": False, "error": "این نسخه پاسخ نداد. پیش از تکرار عملیات، وضعیت ثبت سند را بررسی کنید."}, 502)
        finally:
            conn.close()
            if not legacy:
                try:
                    self.server.store.observe(aid, status, time.monotonic() - start)
                except sqlite3.Error:
                    pass

    def control(self, path, me, snap):
        if not releases.publisher(me):
            self.reply({"ok": False, "error": "برای مرکز انتشار با mohsenadmin وارد شوید و از دفتر مشتری خارج شوید."}, 403)
            return
        jar = releases.cookies(self.headers.get("Cookie"))
        csrf = jar.get("ayar_release_csrf") or secrets.token_urlsafe(32)
        if self.command in ("GET", "HEAD"):
            cookie = ("Set-Cookie", "ayar_release_csrf=" + csrf + "; Path=/api/gold/releases; HttpOnly; Secure; SameSite=Strict")
            if path == CONTROL + "/center":
                self.reply(Path(__file__).with_name("public").joinpath("ayar-releases.html").read_bytes(),
                           ctype="text/html; charset=utf-8", extra=[cookie])
            elif path == CONTROL:
                self.reply({"ok": True, "csrf": csrf, "state": snap}, extra=[cookie])
            else:
                self.reply({"ok": False}, 404)
            return
        origin = self.headers.get("Origin", "")
        if (urlsplit(origin).netloc != self.headers.get("Host") or
                not jar.get("ayar_release_csrf") or not secrets.compare_digest(
                    csrf, self.headers.get("X-CSRF-Token", ""))):
            self.reply({"ok": False, "error": "درخواست نامعتبر است."}, 403)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 16384:
            self.reply({"ok": False}, 413)
            return
        try:
            data = json.loads(self.rfile.read(length))
            aid, action = data.get("artifact"), data.get("action")
            picked = [str(x) for x in (data.get("updates") or [])][:200]
            store = self.server.store
            # ── ticking updates on and off ────────────────────────────────
            # One global decision per update, independent of which build is
            # carrying it. «نگه‌داشتن» is the important one: an update that
            # turned out to have a bug goes back to test-only INSTANTLY,
            # without rolling the whole version back for everybody.
            if action in ("update-publish", "update-hold", "update-pending"):
                state = {"update-publish": "public", "update-hold": "held",
                         "update-pending": "pending"}[action]
                store.set_update_state(me, picked, state, data.get("note", "")[:300])
                self.reply({"ok": True, "state": self.server.snapshot()})
                return
            if action in ("publish", "resume"):
                a = snap["artifacts"].get(aid)
                if not a or not health(a):
                    raise releases.ReleaseError("بررسی سلامت همین نسخه موفق نشد؛ منتشر نشد.")
            if action == "stop" and aid == snap["stable"]:
                previous = snap["artifacts"].get(snap.get("previous"))
                if not previous or not health(previous):
                    raise releases.ReleaseError("نسخهٔ قبلی سالم و آماده نیست؛ بازگشت انجام نشد.")
            store.change(me, action, aid, data.get("revision"))
            # Publishing a version and ticking the updates it brings is ONE
            # act for the person doing it. The version goes first: if the
            # tick then fails, what is live is LESS than he asked for, never
            # more — an update marked public that no build carries would be
            # a lie on the screen.
            warn = ""
            if action == "publish" and picked:
                try:
                    store.set_update_state(me, picked, "public")
                except releases.ReleaseError as exc:
                    warn = "نسخه منتشر شد، ولی آپدیت‌ها تیک نخوردند: " + str(exc)
            self.reply({"ok": True, "state": self.server.snapshot(), "warning": warn})
        except (ValueError, KeyError, TypeError) as exc:
            self.reply({"ok": False, "error": str(exc)}, 409)


def main():
    store = releases.Store(os.environ["AYAR_RELEASE_DB"])
    server = Gateway(("127.0.0.1", int(os.environ.get("PORT", "3080"))), store,
                     os.environ["AYAR_LEDGER_DB"], os.environ["SESSION_SECRET"],
                     set(os.environ["GOLD_ADMINS"].lower().split(",")))
    threading.Thread(target=server.monitor, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
