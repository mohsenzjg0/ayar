"""Shared harness: spin up an ISOLATED app.py server instance for HTTP-level
tests, fully separate from the production server on port 3000.

Why this exists (2026-07-06 incident): test-win-pipeline.py and
test-win-edit-delete.py used to hit the LIVE production server directly
(BASE=http://127.0.0.1:3000) and clean up only via raw SQLite DELETEs in their
atexit handler — never restoring the JSON state file. That left ghost win
tombstones and orphaned rows in the REAL user's data. Any test that needs the
HTTP/session layer (not just DB functions) must use this harness instead of
talking to port 3000.

Usage:
    from _test_server_harness import IsolatedServer
    with IsolatedServer() as srv:
        srv.login()
        r = srv.post("/api/wins/confirm", {...})
        state = srv.get("/api/work/state")
"""
import http.cookiejar
import json
import os
import pathlib
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

APP_ROOT = pathlib.Path("/opt/mohsen-app")
PRODUCTION_DATA_DIR = (APP_ROOT / "data").resolve()


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# /api/gold/ rejects a POST that does not echo the CSRF cookie back in a
# header. These two are opener-agnostic on purpose: a gold test routinely
# holds a SECOND cookie jar (somebody else's phone), and a token minted for
# the admin's jar is worthless there — the pair has to come from one session.
GOLD_CSRF_EXEMPT = (
    "/api/gold/auth/login", "/api/gold/auth/signup", "/api/gold/auth/signup-code",
    "/api/gold/auth/forgot", "/api/gold/auth/reset",
    "/api/gold/auth/me", "/api/gold/auth/csrf",
)


def gold_csrf(opener, base_url):
    """The CSRF token for whichever session `opener` is holding."""
    try:
        with opener.open(base_url + "/api/gold/auth/csrf") as r:
            return (json.loads(r.read()) or {}).get("csrfToken") or ""
    except Exception:
        return ""


def post_as(opener, base_url, path, body=None):
    """POST JSON through a given opener, carrying gold's CSRF when needed."""
    headers = {"Content-Type": "application/json"}
    path_only = path.split("?")[0]
    if (path_only.startswith("/api/gold/")
            and path_only not in GOLD_CSRF_EXEMPT):
        token = gold_csrf(opener, base_url)
        if token:
            headers["X-CSRF-Token"] = token
    req = urllib.request.Request(
        base_url + path, data=json.dumps(body or {}).encode(),
        headers=headers, method="POST")
    try:
        with opener.open(req) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}


class IsolatedServer:
    """Context manager: spawns `python3 app.py` against a throwaway tempdir
    and an ephemeral port, tears it down (process + tempdir) on exit."""

    def __init__(self, username="testuser", password=None, boot_timeout=15,
                 extra_env=None):
        self.username = username
        self.password = password or secrets.token_hex(8)
        self.boot_timeout = boot_timeout
        # extra_env: additional env vars for the spawned server (e.g. test-only
        # feature flags). Never use it to pass real credentials/tokens.
        self.extra_env = dict(extra_env or {})
        self.tmp_dir = None
        self.proc = None
        self.port = None
        self.base_url = None
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def __enter__(self):
        self.tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="mohsen-isolated-test-"))
        # Hard guard: never let this resolve anywhere near real production data.
        resolved = self.tmp_dir.resolve()
        assert resolved != PRODUCTION_DATA_DIR, "refusing to run against production data dir"
        assert str(PRODUCTION_DATA_DIR) not in str(resolved), "refusing to run inside production data dir"
        (self.tmp_dir / "data" / "imports").mkdir(parents=True, exist_ok=True)
        # PUBLIC_DIR is derived from BASE_DIR ("<base>/public") inside app.py, so
        # the isolated instance needs a public/ dir too. Symlink the REAL static
        # assets (read-only HTML/JS/CSS, no user data) rather than copying —
        # this never touches data/, only shares static files the app serves.
        (self.tmp_dir / "public").symlink_to(APP_ROOT / "public")

        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "MOHSEN_BASE_DIR": str(self.tmp_dir),
            "PORT": str(self.port),
            "APP_USER": self.username,
            "APP_PASSWORD": self.password,
            "APP_TOKEN": secrets.token_hex(16),
            "SESSION_SECRET": secrets.token_hex(16),
            # HTTP tests must be deterministic and must never turn an external
            # market-site outage into a local application failure. Dedicated
            # gold-rate tests inject a TGJU response directly.
            "GOLD_RATE_ONLINE": "0",
            "FINANCE_RATE_ONLINE": "0",
            "GOLD_COOKIE_SECURE": "0",
            # «عیار»'s nightly reminder looks at the Tehran clock once a
            # minute and pushes to whatever devices the DB holds. A test that
            # registers one and happens to run between 22:00 and 00:00 would
            # otherwise find a notification it never created — a suite that
            # passes all day and fails after ten at night is the worst kind of
            # flake. The scheduler is unit-tested directly instead.
            "GOLD_REMINDER_OFF": "1",
            # An isolated server stands in for the TEST site, so it runs
            # every عیار update — the same thing app.adaniamzo.com does.
            # Without this the suite would silently be testing whatever
            # subset happens to be published to customers right now, which
            # is not what any of these tests mean to assert.
            "AYAR_PREVIEW_ALL": "1",
            # «تأیید ایمیل»: signup takes a code that reached the email, and an
            # unproven address gets a card nobody can close. Suites about
            # something else sign up in one step and never meet the card;
            # suites ABOUT it pass extra_env={"AYAR_EMAIL_VERIFY_OFF": ""}.
            # A release lane cannot honour this (allow-list + AYAR_LANE, see
            # gold_shop.email_verify_off).
            "AYAR_EMAIL_VERIFY_OFF": "1",
            # Deliberately NOT forwarding TELEGRAM_BOT_TOKEN / PUBLIC_HOST /
            # any real .env value — this instance must never touch Telegram,
            # x-ui, or any real credential.
        }
        env.update(self.extra_env)

        self.proc = subprocess.Popen(
            [sys.executable, str(APP_ROOT / "app.py")],
            cwd=str(APP_ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )

        deadline = time.time() + self.boot_timeout
        last_err = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                out = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"isolated server exited early (code {self.proc.returncode}):\n{out}")
            try:
                with urllib.request.urlopen(self.base_url + "/api/sync/revisions", timeout=1) as r:
                    r.read()
                break
            except urllib.error.HTTPError:
                break  # any HTTP response (even 401) means the server is up
            except Exception as e:
                last_err = e
                time.sleep(0.15)
        else:
            raise RuntimeError(f"isolated server did not come up in {self.boot_timeout}s: {last_err}")

        return self

    def __exit__(self, exc_type, exc, tb):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.tmp_dir and self.tmp_dir.exists():
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
        return False

    def login(self):
        r = self.post("/api/login", {"username": self.username, "password": self.password})
        assert r.get("ok"), f"isolated-server login failed: {r}"
        return r

    def gold_csrf(self):
        return gold_csrf(self.opener, self.base_url)

    def post(self, path, body=None):
        return post_as(self.opener, self.base_url, path, body)

    def get(self, path):
        with self.opener.open(self.base_url + path) as r:
            return json.loads(r.read())

    @property
    def db_path(self):
        return self.tmp_dir / "data" / "mohsen.sqlite"
