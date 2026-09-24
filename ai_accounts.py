"""«اکانت‌های هوش مصنوعی» — a second lane for AI, beside the API keys.

Everything in this system reaches a model through one API key and one address.
That is a single kind of supply: when Google's free projects are busy or spent,
there is nothing else to fall back to. This module adds a second kind — a
*subscription account* Mohsen already pays for (Google Antigravity Pro today,
another vendor tomorrow) — and makes it look, from above, exactly like one more
key.

Three decisions shape the whole file:

1. **The secret lives in `gemini_keys`, like a provider's key does.**  An
   account's refresh token is stored there with `source='account'`, so the
   account inherits the existing machinery for free: encryption at rest, the
   per-model circuit breaker, the key-rest rule, the usage tally and every
   telemetry field.  `ai_accounts` only says *how* to use that secret — which
   proxy, which project, which quota.

2. **Translation happens at the one place that touches the network.**  A model
   of this lane enters the ordinary catalog as `@ac/<model>`, so it is
   selectable in «مدل هر بخش» like any other model, and `_gemini_request_one`
   rewrites the request and the answer.  Nothing above that line knows the
   answer did not come from Google's public API.  There is no second AI code
   path, and there must never be one.

3. **No proxy, no request.**  An account is bound to its own outbound proxy and
   a request that cannot use it *fails* — it never quietly leaves on the
   server's own address.  That is the entire reason the lane is built this way:
   several accounts leaving one datacentre IP is exactly the pattern that gets
   a Google account limited, and a proxy that silently fell back would let
   Mohsen believe he was protected while he was not.

Limits are read from Google itself (`v1internal:retrieveUserQuotaSummary`), not
guessed: the real 5-hour and weekly remaining fraction per account, with the
real reset time.  Selection prefers the account with the most headroom and
skips an exhausted one outright, so «رفتن روی اکانت بعدی» happens before a
request is spent, not after it fails.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------
# The module owns no globals of its own beyond this: the bot injects its DB
# handle, its encryption pair and its logger, exactly as gemini_policy and
# ayar_* modules are wired.  Keeping the encryption in the bot means an account
# secret is protected by the same key as every other secret in the system.
_D: dict = {}


def configure(*, db, enc, dec, all_keys, store_secret, retire_secret,
              log=None, now_iso=None, get_setting=None, set_setting=None,
              notify=None):
    """Wire the lane to the bot.

    `all_keys`, `store_secret` and `retire_secret` are the only doors to the
    shared key store: the lane never opens `gemini_keys` itself, so the rules
    about seeding, fingerprints and revival live in exactly one place.
    """
    _D.update({"db": db, "enc": enc, "dec": dec, "all_keys": all_keys,
               "store_secret": store_secret, "retire_secret": retire_secret,
               "log": log or (lambda *a: None), "notify": notify,
               "now_iso": now_iso or (lambda: datetime.now(timezone.utc).isoformat()),
               "get_setting": get_setting, "set_setting": set_setting})


def _db():
    return _D["db"]()


def _now_iso():
    return _D["now_iso"]()


def _log(kind, text):
    try:
        _D["log"](kind, text)
    except Exception:
        pass


def configured():
    return bool(_D.get("db"))


# ---------------------------------------------------------------------------
# What an Antigravity account is, on the wire
# ---------------------------------------------------------------------------
# These are the public constants of Google's Antigravity desktop client (the
# same installed-app client id every open-source Antigravity bridge uses).  An
# installed-app "secret" is not a secret in the OAuth sense — it ships inside
# the client — which is why the account is protected by its refresh token and
# by the proxy, not by this value.
_OAUTH_CLIENT_ID = ("1071006060591-tmhssin2h21lcre235vtolojh4g403ep"
                    ".apps.googleusercontent.com")
# Redacted in the ayar GitHub mirror (secret scanners flag it); the server
# copy keeps the literal. Set it in .env to use the Antigravity account lane.
_OAUTH_CLIENT_SECRET = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "")
_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_OAUTH_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo?alt=json"
# The ONLY redirect this client id is registered for. Anything else — including
# the remote `antigravity.google/oauth-callback` this first used — is refused by
# Google with «خطای 400: redirect_uri_mismatch» before the account can even log
# in. Nothing listens on that port here, and nothing needs to: the browser fails
# to load the page and leaves `?code=…` in its address bar, which is what gets
# pasted back. `extract_code` reads the code out of a whole pasted URL.
_OAUTH_REDIRECT = "http://localhost:51121/oauth-callback"
_OAUTH_SCOPES = " ".join([
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
])

_API_DAILY = "https://daily-cloudcode-pa.googleapis.com"
_API_PROD = "https://cloudcode-pa.googleapis.com"
_PATH_GENERATE = "/v1internal:generateContent"
_PATH_MODELS = "/v1internal:fetchAvailableModels"
_PATH_QUOTA = "/v1internal:retrieveUserQuotaSummary"
_PATH_LOAD = "/v1internal:loadCodeAssist"
# The client version floor matters: Cloud Code refuses the newer models to a
# client that claims to be older than 2.9.0.
_CLIENT_UA = "antigravity/hub/2.9.1 darwin/arm64"
_GOOG_API_CLIENT = "gl-node/22.21.1"
_QUOTA_PROJECT = "aicode-consumers"

_KIND = "antigravity"
_KIND_FA = "آنتی‌گرویتی (گوگل)"
_CATALOG_PREFIX = "@ac/"
_CATALOG_RE = re.compile(r"^@ac/([A-Za-z0-9._:-]{1,120})$")

# Buckets Google reports.  The Gemini pool and the "3p" (Claude/GPT) pool are
# counted separately and reset separately, so a model is charged against the
# right one or the numbers on screen mean nothing.
_POOL_GEMINI = "gemini"
_POOL_3P = "3p"
_BUCKETS = ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")
# Below this fraction an account is treated as spent for that pool. It is not
# zero on purpose: Google reports a rounded fraction, and the last sliver is
# reliably a 429 that costs a whole request slot to discover.
_SPENT_FLOOR = 0.01

_SETTING_ENABLED = "ai_accounts_enabled"
_SETTING_PLACEMENT = "ai_accounts_placement"   # off | first | last | routes
_SETTING_DRY = "ai_accounts_dry"               # "the lane has nothing left"

_QUOTA_TTL = 180.0          # background poll interval
_TOKEN_MARGIN = 600.0       # refresh an access token 10 minutes early
_HTTP_TIMEOUT = 40.0

_lock = threading.RLock()
_worker_started = False
_ip_cache: dict = {"direct": None, "stamp": 0.0}


class LaneError(RuntimeError):
    """Something about this lane is wrong and a human has to fix it."""


class LaneAccountError(LaneError):
    """This ACCOUNT cannot serve right now — try the next account."""

    def __init__(self, message, retry_after=60.0, reason="account"):
        super().__init__(message)
        self.retry_after = float(retry_after)
        self.reason = reason


class LaneBodyError(LaneError):
    """This BODY cannot be carried by the lane — try the next model."""


# ---------------------------------------------------------------------------
# Proxies: parsing, and a connection that cannot leak
# ---------------------------------------------------------------------------
# urllib speaks HTTP proxies natively and does not speak SOCKS at all.  Every
# proxy Mohsen already runs for these accounts is SOCKS5 (the redsocks lanes
# the Antigravity CLI uses), so SOCKS5 is implemented here rather than refused:
# refusing it would mean asking him to find different proxies for the same
# accounts.  It is ~60 lines of RFC 1928 and it is the only network primitive
# in this file.

_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")


def parse_proxy(text, default_scheme=None):
    """Normalize whatever Mohsen pasted into one proxy URL.

    Accepted, because these are the three shapes proxy panels hand out:

        socks5://host:port:user:pass      ← his usual line, scheme first
        socks5://user:pass@host:port
        host:port:user:pass               ← needs `default_scheme`

    The colon COUNT decides the shape, not the presence of «@» — a proxy
    password containing «@» parsed as `user:pass@host:port` silently produced
    a port from the middle of the password.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        scheme, _, rest = raw.partition("://")
        scheme = scheme.strip().lower()
    else:
        scheme, rest = (default_scheme or "").lower(), raw
    if not scheme:
        raise ValueError("نوع پروکسی را بنویس — مثل ‎socks5://... یا ‎http://...")
    if scheme not in _PROXY_SCHEMES:
        raise ValueError("نوع پروکسی باید http یا socks5 باشد")
    rest = rest.strip().strip("/")
    if rest.count(":") < 3 and "@" in rest:
        creds, _, hostport = rest.rpartition("@")
        host, _, port = hostport.partition(":")
    else:
        bits = rest.split(":", 3)
        if len(bits) == 2:
            host, port, creds = bits[0].strip(), bits[1].strip(), ""
        elif len(bits) == 4:
            host, port = bits[0].strip(), bits[1].strip()
            if not bits[2].strip():
                raise ValueError("نام کاربری پروکسی خالی است")
            creds = "%s:%s" % (bits[2].strip(), bits[3])
        else:
            raise ValueError("فرمت درست: آدرس:پورت:نام‌کاربری:رمز — مثل "
                             "‎socks5://1.2.3.4:1080:user:pass")
    host = (host or "").strip()
    if not host or "/" in host or "@" in host:
        raise ValueError("آدرس پروکسی نامعتبر است")
    if not port.isdigit() or not (0 < int(port) < 65536):
        raise ValueError("پورت پروکسی نامعتبر است")
    if creds:
        user, _, password = creds.partition(":")
        if not user:
            raise ValueError("نام کاربری پروکسی خالی است")
        creds = "%s:%s@" % (urllib.parse.quote(user, safe=""),
                            urllib.parse.quote(password, safe=""))
    return "%s://%s%s:%s" % (scheme, creds, host, port)


def proxy_label(proxy_url):
    """host:port only — never the credentials, on any screen or in any log."""
    if not proxy_url:
        return "—"
    try:
        p = urllib.parse.urlsplit(proxy_url)
        return "%s://%s:%s" % (p.scheme, p.hostname, p.port or "")
    except Exception:
        return "—"


def _recv_exactly(sock, count):
    out = b""
    while len(out) < count:
        chunk = sock.recv(count - len(out))
        if not chunk:
            raise LaneAccountError("پروکسی ارتباط را نیمه‌کاره قطع کرد")
        out += chunk
    return out


def _socks5_connect(proxy, host, port, timeout):
    """A TCP socket tunnelled to host:port through a SOCKS5 proxy.

    The destination is always sent as a DOMAIN name (ATYP 3) so the *proxy*
    resolves it.  Resolving it here would send the destination through this
    server's own resolver — a DNS leak that defeats the point of the proxy even
    though the TCP stream itself is tunnelled.
    """
    try:
        sock = socket.create_connection(
            (proxy.hostname, proxy.port or 1080), timeout=timeout)
    except OSError as exc:
        raise LaneAccountError("به پروکسی وصل نشدم (%s)" % type(exc).__name__,
                              retry_after=120, reason="proxy") from exc
    try:
        sock.settimeout(timeout)
        user = urllib.parse.unquote(proxy.username or "")
        password = urllib.parse.unquote(proxy.password or "")
        methods = b"\x00\x02" if user else b"\x00"
        sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
        head = _recv_exactly(sock, 2)
        if head[0] != 5:
            raise LaneAccountError("این پروکسی SOCKS5 نیست", reason="proxy")
        if head[1] == 2:
            if not user:
                raise LaneAccountError("پروکسی نام کاربری و رمز می‌خواهد",
                                       reason="proxy")
            ub, pb = user.encode(), password.encode()
            sock.sendall(b"\x01" + bytes([len(ub)]) + ub
                         + bytes([len(pb)]) + pb)
            if _recv_exactly(sock, 2)[1] != 0:
                raise LaneAccountError("نام کاربری یا رمز پروکسی درست نیست",
                                       reason="proxy")
        elif head[1] != 0:
            raise LaneAccountError("پروکسی روش ورود ما را نپذیرفت",
                                   reason="proxy")
        target = host.encode("idna")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(target)]) + target
                     + struct.pack(">H", int(port)))
        reply = _recv_exactly(sock, 4)
        if reply[1] != 0:
            raise LaneAccountError(
                "پروکسی اتصال به گوگل را رد کرد (کد %d)" % reply[1],
                reason="proxy")
        atyp = reply[3]
        if atyp == 1:
            _recv_exactly(sock, 4)
        elif atyp == 3:
            _recv_exactly(sock, _recv_exactly(sock, 1)[0])
        elif atyp == 4:
            _recv_exactly(sock, 16)
        _recv_exactly(sock, 2)
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


class _Socks5HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, proxy=None, **kw):
        super().__init__(host, **kw)
        self._socks_proxy = proxy

    def connect(self):
        sock = _socks5_connect(self._socks_proxy, self.host, self.port,
                               self.timeout)
        context = self._context or ssl.create_default_context()
        self.sock = context.wrap_socket(sock, server_hostname=self.host)


class _Socks5Handler(urllib.request.HTTPSHandler):
    def __init__(self, proxy, context=None):
        super().__init__(context=context)
        self._socks_proxy = proxy

    def https_open(self, req):
        def factory(host, **kw):
            kw.pop("context", None)
            return _Socks5HTTPSConnection(host, proxy=self._socks_proxy,
                                          context=self._context, **kw)
        return self.do_open(factory, req)


def opener_for(proxy_url, allow_direct=False):
    """An opener that uses this proxy — or raises.

    There is deliberately no path from "a proxy was configured" to "the request
    went out directly". An unparsable or unsupported proxy is an error, never a
    fallback.
    """
    if not proxy_url:
        if not allow_direct:
            raise LaneAccountError("این اکانت پروکسی ندارد و بدون پروکسی "
                                   "استفاده نمی‌شود", reason="proxy")
        # ProxyHandler({}) pins it: an http_proxy in the environment must not
        # decide where an account's traffic goes.
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        parsed = urllib.parse.urlsplit(proxy_url)
        _ = parsed.port
    except ValueError as exc:
        # Something unparsable is a broken proxy, not a reason to go direct.
        raise LaneAccountError("آدرس پروکسی خوانده نشد", reason="proxy") from exc
    if parsed.scheme in ("socks5", "socks5h"):
        return urllib.request.build_opener(_Socks5Handler(parsed),
                                           urllib.request.ProxyHandler({}))
    if parsed.scheme in ("http", "https"):
        return urllib.request.build_opener(urllib.request.ProxyHandler(
            {"http": proxy_url, "https": proxy_url}))
    raise LaneAccountError("نوع پروکسی پشتیبانی نمی‌شود", reason="proxy")


def _http(opener, url, *, method="POST", body=None, token=None, headers=None,
          timeout=_HTTP_TIMEOUT, form=False):
    """One request through one opener. Returns (status, bytes)."""
    head = {"User-Agent": _CLIENT_UA, "Accept": "*/*"}
    if body is not None:
        head["Content-Type"] = ("application/x-www-form-urlencoded" if form
                                else "application/json")
    if token:
        head["Authorization"] = "Bearer " + token
    head.update(headers or {})
    data = None
    if body is not None:
        data = (body if isinstance(body, bytes)
                else (urllib.parse.urlencode(body).encode() if form
                      else json.dumps(body, ensure_ascii=False).encode("utf-8")))
    req = urllib.request.Request(url, data=data, headers=head, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        except Exception:
            return exc.code, b""


def exit_ip(opener, timeout=20):
    """The address the world sees for this opener, or None.

    Cloudflare's trace endpoint is first because it is a plain-text line served
    from every edge and never rate-limits; ipify is the fallback.
    """
    try:
        status, raw = _http(opener, "https://www.cloudflare.com/cdn-cgi/trace",
                            method="GET", timeout=timeout)
        if status == 200:
            for line in raw.decode("utf-8", "replace").splitlines():
                if line.startswith("ip="):
                    return line[3:].strip()
    except Exception:
        pass
    try:
        status, raw = _http(opener, "https://api.ipify.org?format=json",
                            method="GET", timeout=timeout)
        if status == 200:
            return str(json.loads(raw).get("ip") or "") or None
    except Exception:
        pass
    return None


def server_ip(timeout=15):
    """This server's own outbound address, cached — the value a proxy must NOT
    match. Used to prove a proxy is doing something, not to trust it."""
    if _ip_cache["direct"] and time.time() - _ip_cache["stamp"] < 3600:
        return _ip_cache["direct"]
    try:
        found = exit_ip(urllib.request.build_opener(
            urllib.request.ProxyHandler({})), timeout=timeout)
    except Exception:
        found = None
    if found:
        _ip_cache.update({"direct": found, "stamp": time.time()})
    return found


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def ensure_schema(conn):
    cur = conn.cursor()
    # One row per subscription account. `kind` is what makes this a lane rather
    # than an Antigravity feature: a second vendor is a new kind plus a second
    # `_transport_*` pair, not a second subsystem.
    cur.execute("""
    CREATE TABLE IF NOT EXISTS ai_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL DEFAULT 'antigravity',
        label TEXT NOT NULL,
        email TEXT,
        key_index INTEGER NOT NULL,
        proxy_enc TEXT,
        allow_direct INTEGER NOT NULL DEFAULT 0,
        project_id TEXT,
        access_enc TEXT,
        access_expires REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active',
        last_error TEXT,
        last_ok_at TEXT,
        last_used_at TEXT,
        exit_ip TEXT,
        note TEXT,
        alerted TEXT,
        created_at TEXT,
        updated_at TEXT
    )""")
    # An older install predates the column; adding it here keeps the lane's
    # schema in one place instead of a migration file nobody will find.
    try:
        cur.execute("ALTER TABLE ai_accounts ADD COLUMN alerted TEXT")
    except Exception:
        pass
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_accounts_key "
                "ON ai_accounts(key_index, status)")
    # Google's own numbers, one row per bucket. Stored rather than cached in
    # memory so the screen is correct immediately after a restart and so an
    # exhaustion survives a redeploy — an account that is spent must not come
    # back looking fresh and eat a real request to rediscover it.
    cur.execute("""
    CREATE TABLE IF NOT EXISTS ai_account_quota (
        account_id INTEGER NOT NULL,
        bucket TEXT NOT NULL,
        remaining REAL,
        reset_time TEXT,
        description TEXT,
        checked_at TEXT,
        PRIMARY KEY (account_id, bucket)
    )""")
    # A 429 from Google is authoritative even when the quota poll still says
    # there is room; this is where that answer is remembered, per pool.
    cur.execute("""
    CREATE TABLE IF NOT EXISTS ai_account_block (
        account_id INTEGER NOT NULL,
        pool TEXT NOT NULL,
        until REAL NOT NULL DEFAULT 0,
        reason TEXT,
        updated_at TEXT,
        PRIMARY KEY (account_id, pool)
    )""")
    # Which models the lane offers. Discovered from the account itself, so a
    # new Antigravity model needs no code change — the same contract the Gemini
    # catalogue already has.
    # Capabilities are stored, not guessed: the endpoint answers with what each
    # model really accepts (images, video, audio mime types, thinking, its own
    # output ceiling), and a body is refused against that rather than against a
    # hand-written list that would rot on the first new model.
    cur.execute("""
    CREATE TABLE IF NOT EXISTS ai_account_models (
        kind TEXT NOT NULL,
        api_model TEXT NOT NULL,
        catalog_model TEXT NOT NULL,
        display_name TEXT,
        pool TEXT NOT NULL DEFAULT 'gemini',
        enabled INTEGER NOT NULL DEFAULT 0,
        recommended INTEGER NOT NULL DEFAULT 0,
        supports_images INTEGER NOT NULL DEFAULT 0,
        supports_video INTEGER NOT NULL DEFAULT 0,
        supports_thinking INTEGER NOT NULL DEFAULT 0,
        max_output INTEGER NOT NULL DEFAULT 0,
        mimes TEXT,
        seen_at TEXT,
        PRIMARY KEY (kind, api_model)
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_account_models_catalog "
                "ON ai_account_models(catalog_model)")


# ---------------------------------------------------------------------------
# The master switch
# ---------------------------------------------------------------------------
# Mohsen's requirement, in his words: «ممکنه بخوام امروز رو کلاً با کلیدهای API
# پیش برم».  So the lane has one switch, and it is manual — nothing in this
# file ever turns itself on or off.

def lane_enabled():
    """Is the lane switched on? Never raises.

    It is asked on every model-selection pass and from screens that must render
    even when the store is unreachable, and a lane that cannot read its own
    switch has to be OFF — the failure must be "the keys answer", never "no
    answer at all".
    """
    if not configured():
        return False
    getter = _D.get("get_setting")
    if getter is None:
        return False
    try:
        return str(getter(_SETTING_ENABLED, "0") or "0") in ("1", "true", "on")
    except Exception:
        return False


def set_lane_enabled(value):
    _D["set_setting"](_SETTING_ENABLED, "1" if value else "0")
    if value:
        start_worker()


def placement():
    """Where the lane's models sit in a ladder. Never raises.

    `routes` respects whatever order Mohsen configured in «مدل هر بخش» and is
    the default, because his ladders are his.  `first` and `last` are the two
    one-tap answers to "today I want accounts / today I want keys" without
    editing six ladders.
    """
    try:
        value = str((_D.get("get_setting") or (lambda *a: ""))(
            _SETTING_PLACEMENT, "routes") or "routes")
    except Exception:
        return "routes"
    return value if value in ("routes", "first", "last") else "routes"


def set_placement(value):
    if value not in ("routes", "first", "last"):
        raise LaneError("جای‌گذاری نامعتبر است")
    _D["set_setting"](_SETTING_PLACEMENT, value)


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def accounts(include_removed=False, kind=None):
    try:
        conn = _db()
        try:
            q = "SELECT * FROM ai_accounts"
            where, args = [], []
            if not include_removed:
                where.append("status<>'removed'")
            if kind:
                where.append("kind=?")
                args.append(kind)
            if where:
                q += " WHERE " + " AND ".join(where)
            return conn.execute(q + " ORDER BY id", args).fetchall()
        finally:
            conn.close()
    except Exception:
        return []


def account(account_id):
    try:
        conn = _db()
        try:
            return conn.execute("SELECT * FROM ai_accounts WHERE id=?",
                                (int(account_id),)).fetchone()
        finally:
            conn.close()
    except Exception:
        return None


def account_for_key(key_index):
    try:
        conn = _db()
        try:
            return conn.execute(
                "SELECT * FROM ai_accounts WHERE key_index=? AND status<>'removed'",
                (int(key_index),)).fetchone()
        finally:
            conn.close()
    except Exception:
        return None


_KEY_CACHE = {"stamp": 0.0, "indexes": frozenset()}


def account_key_indexes():
    """key_index of every account, paused or not.

    The two worlds must never mix: an account's refresh token sent to
    generativelanguage.googleapis.com is a guaranteed 401 that would be
    reported as a broken key, and a Google key pointed at the Antigravity
    endpoint is the same failure in reverse.
    """
    now = time.time()
    if now - _KEY_CACHE["stamp"] < 20.0:
        return _KEY_CACHE["indexes"]
    try:
        conn = _db()
        try:
            rows = conn.execute("SELECT key_index FROM ai_accounts "
                                "WHERE status<>'removed'").fetchall()
        finally:
            conn.close()
        found = frozenset(int(r["key_index"]) for r in rows)
    except Exception:
        return _KEY_CACHE["indexes"]
    _KEY_CACHE.update({"stamp": now, "indexes": found})
    return found


def _cache_clear():
    _KEY_CACHE["stamp"] = 0.0


def account_proxy(row):
    if not row:
        return ""
    token = row["proxy_enc"]
    if not token:
        return ""
    value = _D["dec"](token)
    if not value or value.startswith("⛔"):
        raise LaneAccountError("پروکسی این اکانت خوانده نشد", reason="proxy")
    return value


def account_opener(row, timeout=_HTTP_TIMEOUT):
    return opener_for(account_proxy(row), allow_direct=bool(row["allow_direct"]))


def refresh_token_of(row):
    """The account's refresh token, out of the shared key store."""
    for key_index, key in _D["all_keys"]():
        if key_index == int(row["key_index"]):
            return key
    return None


def update_account(account_id, **fields):
    """Set a few columns on one account. The bot's add flow uses it to record
    the email and project the login came back with."""
    _touch(account_id, **fields)


def safe_proxy(row):
    """The account's proxy, or "" when it cannot be read — never an exception.

    Used by the screens, which must render even when the secret box is having
    a bad day.
    """
    try:
        return account_proxy(row)
    except Exception:
        return ""


def _touch(account_id, **fields):
    if not fields:
        return
    fields["updated_at"] = _now_iso()
    sets = ", ".join("%s=?" % k for k in fields)
    try:
        conn = _db()
        try:
            conn.execute("UPDATE ai_accounts SET %s WHERE id=?" % sets,
                         list(fields.values()) + [int(account_id)])
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


# ---- login -----------------------------------------------------------------

def auth_url():
    """The Google consent URL for a new account.

    `prompt=consent` + `access_type=offline` is what guarantees a refresh
    token comes back; without both, a second login for an account Google
    already knows returns an access token only and the account is unusable an
    hour later.
    """
    params = {
        "access_type": "offline",
        "client_id": _OAUTH_CLIENT_ID,
        "prompt": "consent",
        "redirect_uri": _OAUTH_REDIRECT,
        "response_type": "code",
        "scope": _OAUTH_SCOPES,
        "state": uuid.uuid4().hex,
    }
    return _OAUTH_AUTH_URL + "?" + urllib.parse.urlencode(params)


def extract_code(text):
    """The authorization code out of whatever was pasted.

    He will paste the whole redirected URL as often as the bare code, and a URL
    pasted as a code fails with an opaque `invalid_grant` — so both are read.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    if "code=" in raw:
        try:
            query = urllib.parse.urlsplit(raw).query or raw.split("?", 1)[-1]
            found = urllib.parse.parse_qs(query).get("code") or []
            if found:
                raw = found[0]
        except Exception:
            pass
    raw = raw.strip().strip("<>").strip()
    return raw if re.match(r"^[A-Za-z0-9._~%/-]{10,512}$", raw) else ""


def exchange_code(code, opener):
    """code -> (refresh_token, access_token, expires_in). Through the proxy.

    The exchange itself goes out on the account's own proxy on purpose: the
    login and every later call then come from one address, which is what the
    account's own history looks like.
    """
    status, raw = _http(opener, _OAUTH_TOKEN_URL, form=True, body={
        "code": code, "client_id": _OAUTH_CLIENT_ID,
        "client_secret": _OAUTH_CLIENT_SECRET,
        "redirect_uri": _OAUTH_REDIRECT, "grant_type": "authorization_code"})
    if status != 200:
        raise LaneError("گوگل کد را نپذیرفت (%s) — کد یک‌بارمصرف است، دوباره "
                        "از لینک تازه بگیر." % status)
    doc = json.loads(raw or b"{}")
    refresh = str(doc.get("refresh_token") or "")
    if not refresh:
        raise LaneError("گوگل refresh token نداد. با همان لینک دوباره وارد شو "
                        "و اجازه را تأیید کن.")
    return refresh, str(doc.get("access_token") or ""), \
        int(doc.get("expires_in") or 3600)


def refresh_access_token(refresh_token, opener):
    status, raw = _http(opener, _OAUTH_TOKEN_URL, form=True, body={
        "client_id": _OAUTH_CLIENT_ID, "client_secret": _OAUTH_CLIENT_SECRET,
        "refresh_token": refresh_token, "grant_type": "refresh_token"})
    if status == 200:
        doc = json.loads(raw or b"{}")
        token = str(doc.get("access_token") or "")
        if token:
            return token, int(doc.get("expires_in") or 3600)
        raise LaneAccountError("گوگل توکن خالی برگرداند", retry_after=300)
    if status in (400, 401):
        # invalid_grant: the account was signed out, the password changed or the
        # grant was revoked. Nothing here can fix it, so say so instead of
        # retrying every three minutes for ever.
        raise LaneAccountError("ورود این اکانت باطل شده — باید دوباره وصلش کنی",
                               retry_after=6 * 3600, reason="reauth")
    raise LaneAccountError("تازه‌سازی توکن ناموفق بود (%s)" % status,
                           retry_after=300)


def account_email(access_token, opener):
    status, raw = _http(opener, _OAUTH_USERINFO_URL, method="GET",
                        token=access_token)
    if status != 200:
        return ""
    try:
        return str(json.loads(raw).get("email") or "")[:120]
    except Exception:
        return ""


def account_project(access_token, opener):
    """The account's cloudaicompanion project, if it has one.

    A consumer account usually has none, and the literal `aicode-consumers`
    is what the client sends in that case — so an empty answer is normal, not
    an error.
    """
    status, raw = _http(opener, _API_PROD + _PATH_LOAD,
                        body={"metadata": {"ideType": "ANTIGRAVITY"}},
                        token=access_token)
    if status != 200:
        return ""
    try:
        doc = json.loads(raw or b"{}")
    except Exception:
        return ""
    for field in ("cloudaicompanionProject", "projectId", "project"):
        value = doc.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
        if isinstance(value, dict) and str(value.get("id") or "").strip():
            return str(value["id"]).strip()[:120]
    return ""


_token_locks: dict = {}


def _token_lock(account_id):
    with _lock:
        return _token_locks.setdefault(int(account_id), threading.Lock())


def access_token_for(row, force=False):
    """A live access token for this account, refreshing if needed."""
    with _token_lock(row["id"]):
        return _access_token_locked(row, force)


def _access_token_locked(row, force=False):
    # Re-read inside the lock. Two requests that arrived together both carry
    # the row as it was BEFORE either refreshed, so without this the second one
    # refreshes again a second later — which works, but is two identical
    # token calls from one address for no reason.
    row = account(row["id"]) or row
    cached = ""
    if not force and row["access_enc"]:
        value = _D["dec"](row["access_enc"])
        if value and not value.startswith("⛔"):
            cached = value
    if cached and float(row["access_expires"] or 0) - time.time() > _TOKEN_MARGIN:
        return cached
    refresh = refresh_token_of(row)
    if not refresh:
        raise LaneAccountError("توکن این اکانت خوانده نشد", retry_after=1800,
                               reason="secret")
    token, expires_in = refresh_access_token(refresh, account_opener(row))
    try:
        _touch(row["id"], access_enc=_D["enc"](token),
               access_expires=time.time() + max(60, expires_in))
    except Exception:
        # A token we cannot persist is still a token we can use for this call.
        pass
    return token


# ---- create / edit / remove ------------------------------------------------

def create_account(label, proxy_url, refresh_token, *, access_token="",
                   expires_in=0, allow_direct=False, kind=_KIND, note=""):
    """Store one account. The refresh token goes into the shared key store."""
    label = (label or "").strip()[:60] or "اکانت"
    refresh_token = (refresh_token or "").strip()
    if not refresh_token:
        raise LaneError("توکن ورود خالی است.")
    if not proxy_url and not allow_direct:
        raise LaneError("برای این اکانت پروکسی لازم است.")
    key_index = _D["store_secret"](refresh_token)
    ts = _now_iso()
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id FROM ai_accounts WHERE key_index=?", (key_index,)).fetchone()
        fields = {
            "kind": kind, "label": label, "key_index": key_index,
            "proxy_enc": _D["enc"](proxy_url) if proxy_url else None,
            "allow_direct": 1 if allow_direct else 0,
            "access_enc": _D["enc"](access_token) if access_token else None,
            "access_expires": (time.time() + expires_in) if access_token else 0,
            "status": "active", "last_error": None, "note": (note or "")[:200],
            "updated_at": ts,
        }
        if existing:
            account_id = int(existing["id"])
            sets = ", ".join("%s=?" % k for k in fields)
            conn.execute("UPDATE ai_accounts SET %s WHERE id=?" % sets,
                         list(fields.values()) + [account_id])
        else:
            fields["created_at"] = ts
            cols = ", ".join(fields)
            conn.execute("INSERT INTO ai_accounts (%s) VALUES (%s)"
                         % (cols, ",".join("?" * len(fields))),
                         list(fields.values()))
            account_id = int(conn.execute(
                "SELECT last_insert_rowid() AS n").fetchone()["n"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _cache_clear()
    return account_id


def set_account_proxy(account_id, proxy_url):
    row = account(account_id)
    if not row:
        raise LaneError("اکانت پیدا نشد.")
    _touch(account_id,
           proxy_enc=_D["enc"](proxy_url) if proxy_url else None,
           allow_direct=0 if proxy_url else int(row["allow_direct"] or 0),
           exit_ip=None, last_error=None)


def set_account_direct(account_id, allow):
    """Explicitly allow this account to leave on the server's own address.

    Off for every account by default and never set by anything but a
    deliberate tap: this is the one setting that removes the protection the
    lane exists for.
    """
    _touch(account_id, allow_direct=1 if allow else 0, exit_ip=None)


def set_account_status(account_id, status):
    if status not in ("active", "paused"):
        raise LaneError("وضعیت نامعتبر است.")
    _touch(account_id, status=status)
    _cache_clear()


def rename_account(account_id, label):
    _touch(account_id, label=(label or "").strip()[:60] or "اکانت")


def remove_account(account_id):
    """Retire an account: its secret stops being a key, its numbers go away."""
    row = account(account_id)
    if not row:
        return False
    ts = _now_iso()
    conn = _db()
    try:
        conn.execute("UPDATE ai_accounts SET status='removed', access_enc=NULL, "
                     "access_expires=0, updated_at=? WHERE id=?",
                     (ts, int(account_id)))
        conn.execute("DELETE FROM ai_account_quota WHERE account_id=?",
                     (int(account_id),))
        conn.execute("DELETE FROM ai_account_block WHERE account_id=?",
                     (int(account_id),))
        conn.commit()
    finally:
        conn.close()
    try:
        _D["retire_secret"](int(row["key_index"]))
    except Exception:
        pass
    _cache_clear()
    return True


# ---------------------------------------------------------------------------
# Quota — Google's own numbers
# ---------------------------------------------------------------------------

def _bucket_pool(bucket):
    return _POOL_GEMINI if str(bucket).startswith("gemini") else _POOL_3P


def fetch_quota(row):
    """Read the live 5h/weekly picture for one account. Returns {bucket: dict}.

    This is the single source of truth for every number on screen. Nothing here
    estimates: an unknown bucket stays unknown rather than being shown as full.
    """
    opener = account_opener(row)
    token = access_token_for(row)
    status, raw = _http(opener, _API_DAILY + _PATH_QUOTA,
                        body={"project": _QUOTA_PROJECT}, token=token,
                        headers={"x-goog-api-client": _GOOG_API_CLIENT})
    if status == 401:
        token = access_token_for(row, force=True)
        status, raw = _http(opener, _API_DAILY + _PATH_QUOTA,
                            body={"project": _QUOTA_PROJECT}, token=token,
                            headers={"x-goog-api-client": _GOOG_API_CLIENT})
    if status != 200:
        detail = ""
        try:
            doc = json.loads(raw or b"{}")
            detail = str((doc.get("error") or {}).get("message") or "")[:160]
            for item in (doc.get("error") or {}).get("details") or []:
                url = ((item or {}).get("metadata") or {}).get("validation_url")
                if url:
                    raise LaneAccountError(
                        "گوگل از این اکانت تأیید هویت می‌خواهد", retry_after=3600,
                        reason="verify")
        except LaneAccountError:
            raise
        except Exception:
            pass
        raise LaneAccountError("سهمیه خوانده نشد (%s)%s"
                              % (status, (" — " + detail) if detail else ""),
                              retry_after=300)
    try:
        doc = json.loads(raw or b"{}")
    except Exception as exc:
        raise LaneAccountError("پاسخ سهمیه خوانده نشد") from exc
    found = {}
    for group in doc.get("groups") or []:
        if not isinstance(group, dict):
            continue
        name = str(group.get("displayName") or "").casefold()
        if "gemini" in name:
            prefix = "gemini"
        elif "claude" in name or "gpt" in name or "3p" in name:
            prefix = "3p"
        else:
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            window = str(bucket.get("window") or "").casefold()
            bucket_id = str(bucket.get("bucketId") or "")
            if window == "weekly" or bucket_id.endswith("weekly"):
                key = prefix + "-weekly"
            elif window == "5h" or bucket_id.endswith("5h"):
                key = prefix + "-5h"
            else:
                continue
            remaining = bucket.get("remainingFraction")
            found[key] = {
                "remaining": (float(remaining)
                              if isinstance(remaining, (int, float)) else None),
                "reset_time": str(bucket.get("resetTime") or "")[:40] or None,
                "description": str(bucket.get("description") or "")[:160] or None,
            }
    if not found:
        raise LaneAccountError("گوگل هیچ سهمیه‌ای برای این اکانت برنگرداند",
                              retry_after=900)
    _store_quota(int(row["id"]), found)
    return found


def _store_quota(account_id, found):
    ts = _now_iso()
    try:
        conn = _db()
        try:
            for bucket, data in found.items():
                conn.execute(
                    "INSERT INTO ai_account_quota (account_id, bucket, remaining, "
                    "reset_time, description, checked_at) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(account_id, bucket) DO UPDATE SET "
                    "remaining=excluded.remaining, reset_time=excluded.reset_time, "
                    "description=excluded.description, checked_at=excluded.checked_at",
                    (account_id, bucket, data.get("remaining"),
                     data.get("reset_time"), data.get("description"), ts))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def quota_rows(account_id=None):
    try:
        conn = _db()
        try:
            if account_id is None:
                return conn.execute("SELECT * FROM ai_account_quota").fetchall()
            return conn.execute("SELECT * FROM ai_account_quota WHERE account_id=?",
                                (int(account_id),)).fetchall()
        finally:
            conn.close()
    except Exception:
        return []


def quota_map(account_id):
    return {str(r["bucket"]): r for r in quota_rows(account_id)}


def _parse_reset(value):
    """An ISO timestamp as an AWARE datetime, or None.

    Always aware: every comparison here is against `datetime.now(timezone.utc)`,
    and one naive value makes that raise instead of answering, which would take
    the staleness check out with it.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def block_until(account_id, pool):
    try:
        conn = _db()
        try:
            row = conn.execute("SELECT until FROM ai_account_block "
                               "WHERE account_id=? AND pool=?",
                               (int(account_id), pool)).fetchone()
        finally:
            conn.close()
    except Exception:
        return 0.0
    return float(row["until"] or 0) if row else 0.0


def set_block(account_id, pool, seconds, reason=""):
    until = time.time() + max(30.0, float(seconds))
    try:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO ai_account_block (account_id, pool, until, reason, "
                "updated_at) VALUES (?,?,?,?,?) ON CONFLICT(account_id, pool) "
                "DO UPDATE SET until=MAX(until, excluded.until), "
                "reason=excluded.reason, updated_at=excluded.updated_at",
                (int(account_id), pool, until, (reason or "")[:120], _now_iso()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def clear_block(account_id, pool=None):
    try:
        conn = _db()
        try:
            if pool:
                conn.execute("DELETE FROM ai_account_block WHERE account_id=? "
                             "AND pool=?", (int(account_id), pool))
            else:
                conn.execute("DELETE FROM ai_account_block WHERE account_id=?",
                             (int(account_id),))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def headroom(account_id, pool):
    """Smallest remaining fraction across this pool's two windows, or None.

    The binding limit is whichever window is tighter: an account with 60% of
    its week left and 0% of its five hours cannot serve anything right now.
    """
    rows = quota_map(account_id)
    values = []
    for window in ("5h", "weekly"):
        row = rows.get("%s-%s" % (pool, window))
        if row is None or row["remaining"] is None:
            continue
        values.append(float(row["remaining"]))
    return min(values) if values else None


def next_reset(account_id, pool):
    """When the tighter of this pool's two windows comes back."""
    rows = quota_map(account_id)
    best = None
    for window in ("5h", "weekly"):
        row = rows.get("%s-%s" % (pool, window))
        if row is None or row["remaining"] is None:
            continue
        if float(row["remaining"]) > _SPENT_FLOOR:
            continue
        when = _parse_reset(row["reset_time"])
        if when and (best is None or when < best):
            best = when
    return best


# ---------------------------------------------------------------------------
# Model catalogue
# ---------------------------------------------------------------------------

def catalog_name(api_model):
    return _CATALOG_PREFIX + str(api_model or "").strip()


def is_account_model(model):
    return bool(_CATALOG_RE.match(str(model or "").strip()))


def api_model_of(model):
    match = _CATALOG_RE.match(str(model or "").strip())
    return match.group(1) if match else None


def model_pool(api_model):
    """Which quota pool a model is charged against.

    Antigravity bills Gemini models and the third-party models (Claude, the
    GPT-OSS base) against two separate 5h/weekly pools, so the name decides
    which set of numbers applies.
    """
    name = str(api_model or "").casefold()
    if "claude" in name or "gpt" in name or "oss" in name:
        return _POOL_3P
    return _POOL_GEMINI


def fetch_models(row):
    """Ask the account which models it may use, with their real capabilities.

    The answer is a MAP of id -> descriptor, not a list, and it also carries the
    editor's own special-purpose ids (tab completion, image generation, the
    deprecated ones).  Those are filtered out here: offering «مدل هر بخش» a tab
    model would put a 4k-token autocomplete engine in front of a conversation.
    """
    opener = account_opener(row)
    token = access_token_for(row)
    status, raw = _http(opener, _API_DAILY + _PATH_MODELS, body={}, token=token,
                        headers={"x-goog-api-client": _GOOG_API_CLIENT})
    if status != 200:
        raise LaneAccountError("فهرست مدل‌ها گرفته نشد (%s)" % status,
                              retry_after=600)
    try:
        doc = json.loads(raw or b"{}")
    except Exception as exc:
        raise LaneAccountError("فهرست مدل‌ها خوانده نشد") from exc
    models = doc.get("models")
    if not isinstance(models, dict) or not models:
        raise LaneAccountError("این اکانت هیچ مدلی برنگرداند", retry_after=600)
    skip = set()
    for field in ("tabModelIds", "imageGenerationModelIds"):
        value = doc.get(field)
        if isinstance(value, list):
            skip.update(str(v) for v in value)
    deprecated = doc.get("deprecatedModelIds")
    if isinstance(deprecated, dict):
        skip.update(str(k) for k in deprecated)
    elif isinstance(deprecated, list):
        skip.update(str(v) for v in deprecated)
    recommended = set()
    for group in doc.get("agentModelSorts") or []:
        for inner in (group or {}).get("groups") or []:
            for name in (inner or {}).get("modelIds") or []:
                recommended.add(str(name))
    found = []
    for name, info in models.items():
        name = str(name or "").strip()
        if name.startswith("models/"):
            name = name[7:]
        if (not name or name in skip or len(name) > 120
                or not re.match(r"^[A-Za-z0-9._:-]+$", name)):
            continue
        info = info if isinstance(info, dict) else {}
        display = str(info.get("displayName") or "").strip()
        max_output = int(info.get("maxOutputTokens") or 0)
        # No display name or no output budget means it is not a model a person
        # picks — those are the editor's internal engines.
        if not display or max_output <= 0:
            continue
        mimes = info.get("supportedMimeTypes")
        mimes = sorted(k for k in (mimes or {}) if isinstance(k, str)) \
            if isinstance(mimes, dict) else []
        found.append({
            "api_model": name,
            "display_name": display[:120],
            "pool": model_pool(name),
            "recommended": 1 if (info.get("recommended")
                                 or name in recommended) else 0,
            "supports_images": 1 if info.get("supportsImages") else 0,
            "supports_video": 1 if info.get("supportsVideo") else 0,
            "supports_thinking": 1 if info.get("supportsThinking") else 0,
            "max_output": max_output,
            "mimes": ",".join(mimes)[:4000],
        })
    if not found:
        raise LaneAccountError("این اکانت هیچ مدل قابل استفاده‌ای نداشت",
                              retry_after=600)
    return found


def store_models(found, kind=_KIND):
    """Remember every offered model, keeping whatever was already switched on."""
    ts = _now_iso()
    conn = _db()
    try:
        for item in found:
            conn.execute(
                "INSERT INTO ai_account_models (kind, api_model, catalog_model, "
                "display_name, pool, enabled, recommended, supports_images, "
                "supports_video, supports_thinking, max_output, mimes, seen_at) "
                "VALUES (?,?,?,?,?,COALESCE((SELECT enabled FROM ai_account_models "
                "WHERE kind=? AND api_model=?),0),?,?,?,?,?,?,?) "
                "ON CONFLICT(kind, api_model) DO UPDATE SET "
                "display_name=excluded.display_name, pool=excluded.pool, "
                "recommended=excluded.recommended, "
                "supports_images=excluded.supports_images, "
                "supports_video=excluded.supports_video, "
                "supports_thinking=excluded.supports_thinking, "
                "max_output=excluded.max_output, mimes=excluded.mimes, "
                "seen_at=excluded.seen_at",
                (kind, item["api_model"], catalog_name(item["api_model"]),
                 item["display_name"], item["pool"], kind, item["api_model"],
                 item["recommended"], item["supports_images"],
                 item["supports_video"], item["supports_thinking"],
                 item["max_output"], item["mimes"], ts))
        conn.commit()
    finally:
        conn.close()
    return len(found)


def sync_models(account_id):
    """Re-read the catalogue from one account. Returns how many it offers."""
    row = account(account_id)
    if not row:
        raise LaneError("اکانت پیدا نشد.")
    return store_models(fetch_models(row), str(row["kind"] or _KIND))


def model_rows(enabled_only=False, kind=_KIND):
    try:
        conn = _db()
        try:
            q = "SELECT rowid AS rid, * FROM ai_account_models WHERE kind=?"
            if enabled_only:
                q += " AND enabled=1"
            return conn.execute(q + " ORDER BY pool, LOWER(api_model)",
                                (kind,)).fetchall()
        finally:
            conn.close()
    except Exception:
        return []


def model_row(api_model, kind=_KIND):
    try:
        conn = _db()
        try:
            return conn.execute(
                "SELECT rowid AS rid, * FROM ai_account_models WHERE kind=? "
                "AND api_model=?", (kind, api_model)).fetchone()
        finally:
            conn.close()
    except Exception:
        return None


def model_row_by_rowid(rowid):
    """One catalogue row by its rowid.

    Callback data is capped at 64 bytes and a model name is free text, so the
    buttons carry the row id and the name is looked up here — the same rule the
    provider picker already follows.
    """
    try:
        conn = _db()
        try:
            return conn.execute(
                "SELECT rowid AS rid, * FROM ai_account_models WHERE rowid=?",
                (int(rowid),)).fetchone()
        finally:
            conn.close()
    except Exception:
        return None


def set_model_enabled(api_model, enable, kind=_KIND):
    """Switch one lane model on or off. Returns its catalog name.

    Writing the `gemini_models` row is what makes it appear in «مدل هر بخش»;
    the caller removes it from every ladder when it is switched off, because a
    ladder pointing at a model that can no longer run is a silent failure at
    answer time.
    """
    row = model_row(api_model, kind)
    if not row:
        raise LaneError("این مدل در فهرست نیست.")
    catalog = catalog_name(api_model)
    ts = _now_iso()
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE ai_account_models SET enabled=? WHERE kind=? "
                     "AND api_model=?", (1 if enable else 0, kind, api_model))
        if enable:
            conn.execute(
                "INSERT INTO gemini_models (model, display_name, source, "
                "available, first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(model) DO UPDATE SET display_name=excluded.display_name, "
                "available=1, last_seen_at=excluded.last_seen_at",
                (catalog, "اکانت: %s" % (row["display_name"] or api_model),
                 "account", 1, ts, ts))
        else:
            conn.execute("UPDATE gemini_models SET available=0 WHERE model=?",
                         (catalog,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return catalog


def enabled_catalog_models(kind=_KIND):
    return [str(r["catalog_model"]) for r in model_rows(enabled_only=True,
                                                        kind=kind)]


# ---------------------------------------------------------------------------
# Selection — this is «سوئیچ خودکار بین اکانت‌ها»
# ---------------------------------------------------------------------------

def eligible_accounts(pool, now=None):
    """Accounts that can serve `pool` right now, best headroom first.

    Order is the whole mechanism Mohsen asked for: the account with the most
    room left goes first, an account whose 5-hour OR weekly window is spent is
    not offered at all, and a 429 Google already gave us keeps an account out
    until its own reset time.  The switch therefore happens *before* a request
    is spent discovering it.
    """
    now = now or time.time()
    ranked = []
    for row in accounts():
        if str(row["status"] or "") != "active":
            continue
        if not row["proxy_enc"] and not row["allow_direct"]:
            continue
        if block_until(row["id"], pool) > now:
            continue
        room = headroom(row["id"], pool)
        if room is not None and room <= _SPENT_FLOOR:
            continue
        # An account we have never measured sorts after measured ones with room
        # but ahead of nothing: unknown is not a reason to refuse to try.
        ranked.append(((-(room if room is not None else 0.5)),
                       str(row["last_used_at"] or ""), int(row["id"]), row))
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked]


def keys_for_model(model, alive_pairs):
    """(key_index, secret) pairs eligible for one lane model, in order.

    Returned to `_gemini_model_key_groups`, which means the lane reuses the
    existing failover loop instead of inventing a second one.
    """
    api_model = api_model_of(model)
    if not api_model or not lane_enabled():
        return []
    row = model_row(api_model)
    if not row or not int(row["enabled"] or 0):
        return []
    pool = str(row["pool"] or _POOL_GEMINI)
    alive = {int(index): secret for index, secret in (alive_pairs or [])}
    out = []
    for account_row in eligible_accounts(pool):
        index = int(account_row["key_index"])
        if index in alive:
            out.append((index, alive[index]))
    return out


#: How many lane models «اول صف»/«ته صف» may inject into one ladder. A ladder
#: is a walk, not a list: every extra model is another failover step a slow
#: answer can spend. Five is the same order of magnitude as his own ladders.
PLACEMENT_LIMIT = 5


def lane_models_for_placement():
    """Catalog names to push to the front/back of every ladder, or [].

    Only used by the two one-tap answers to «امروز با اکانت‌ها» / «امروز با
    کلیدها». On `routes` this returns nothing at all, because then the ladders
    Mohsen configured are the whole truth.
    """
    if not lane_enabled():
        return []
    if placement() == "routes":
        return []
    rows = model_rows(enabled_only=True)
    rows = sorted(rows, key=lambda r: (0 if int(r["recommended"] or 0) else 1,
                                       str(r["pool"] or ""),
                                       str(r["api_model"] or "")))
    return [str(r["catalog_model"]) for r in rows[:PLACEMENT_LIMIT]]


# ---------------------------------------------------------------------------
# Transport — Gemini body in, Gemini answer out
# ---------------------------------------------------------------------------

def _visible_parts(parts):
    """Drop the model's private reasoning, keep everything else verbatim.

    Only `thought: true` is removed — that is the model thinking out loud, and
    letting it through would put the reasoning into the answer Mohsen reads.
    `thoughtSignature` is deliberately KEPT even though it is a large opaque
    blob: a later tool turn that sends a `functionCall` back without its
    signature is rejected with «Function call is missing a thought_signature»,
    so stripping it here would break every multi-step tool loop.
    """
    out = []
    for part in parts or []:
        if isinstance(part, dict) and not part.get("thought"):
            out.append(part)
    return out


def _check_body(doc, caps):
    """Refuse a body this model cannot serve — before anything is spent.

    Every rule here is checked against what the model itself reported, so a
    newly published model is not held back by an out-of-date assumption.
    """
    for entry in doc.get("tools") or []:
        if isinstance(entry, dict) and (
                "google_search" in entry or "googleSearch" in entry
                or "googleSearchRetrieval" in entry):
            # Grounding is a public-API capability with no equivalent here.
            # Answering without it would silently drop the sources the caller
            # asked for, which is worse than not answering.
            raise LaneBodyError("این مسیر جست‌وجوی گوگل ندارد")
    mimes = set(str(caps["mimes"] or "").split(",")) if caps else set()
    images = bool(caps and caps["supports_images"])
    video = bool(caps and caps["supports_video"])
    for item in doc.get("contents") or []:
        if not isinstance(item, dict):
            continue
        for part in item.get("parts") or []:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict):
                mime = str(inline.get("mimeType")
                           or inline.get("mime_type") or "").split(";")[0]
                if mime.startswith("image/"):
                    if not images:
                        raise LaneBodyError("این مدل عکس نمی‌گیرد")
                elif mime.startswith("video/"):
                    if not video:
                        raise LaneBodyError("این مدل ویدیو نمی‌گیرد")
                elif mime not in mimes:
                    raise LaneBodyError("این مدل %s را نمی‌گیرد"
                                        % (mime or "این فایل"))
            if part.get("fileData") or part.get("file_data"):
                # A Files-API reference belongs to the public endpoint's own
                # storage; this endpoint cannot resolve it.
                raise LaneBodyError("این مسیر ارجاع به فایل را حمل نمی‌کند")


def _session_id(doc):
    """A stable per-conversation id, derived from the first user text.

    The client sends one, and the same body must map to the same id: a fresh
    random id on every attempt makes one retry look like a new conversation.
    """
    for item in doc.get("contents") or []:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        for part in item.get("parts") or []:
            text = isinstance(part, dict) and str(part.get("text") or "")
            if text:
                digest = 0
                for byte in text.encode("utf-8")[:4096]:
                    digest = (digest * 131 + byte) & 0x7FFFFFFFFFFFFFFF
                return "-%d" % digest
    return "-%d" % (uuid.uuid4().int & 0x7FFFFFFFFFFFFFFF)


def _translate_config(config, caps):
    """The four differences between this endpoint and the public Gemini API.

    All four were measured against a live account, and each one silently broke
    something before it was found:

    * **`responseJsonSchema` is ignored; `responseSchema` is honoured.**  Asking
      for JSON with the field this system already uses got prose back — a fenced
      paragraph where the comment and gold features expect a document.  The
      schemas here are already in the OpenAPI style `responseSchema` wants, so
      the fix is the rename.  `responseMimeType` alone does nothing.
    * **`thinkingLevel: minimal` is rejected outright** («Thinking level MINIMAL
      is not supported for this model»).  Almost every body in this system asks
      for `minimal`, so it is raised to `low` here instead of paying a 400 per
      model to discover it.
    * **A model with no `thinkingConfig` thinks freely, and thinking is charged
      against `maxOutputTokens`.**  A 64-token budget came back empty with 61
      tokens spent thinking.  So a thinking-capable model is always given an
      explicit level.
    * **`maxOutputTokens` above the model's own ceiling is refused**, so it is
      capped rather than passed through.
    """
    config = dict(config or {})
    schema = config.pop("responseJsonSchema", None)
    if schema is None:
        schema = config.pop("response_json_schema", None)
    else:
        config.pop("response_json_schema", None)
    if schema is not None and "responseSchema" not in config:
        config["responseSchema"] = schema
    thinking = dict(config.get("thinkingConfig")
                    or config.get("thinking_config") or {})
    config.pop("thinking_config", None)
    if caps is not None and int(caps["supports_thinking"] or 0):
        level = str(thinking.get("thinkingLevel")
                    or thinking.get("thinking_level") or "").casefold()
        if level == "minimal" or not level:
            thinking = {"thinkingLevel": "low"}
        else:
            thinking = {"thinkingLevel": level}
        config["thinkingConfig"] = thinking
    elif thinking:
        config.pop("thinkingConfig", None)
    ceiling = int(caps["max_output"] or 0) if caps is not None else 0
    requested = config.get("maxOutputTokens") or config.get("max_output_tokens")
    if ceiling and isinstance(requested, int) and requested > ceiling:
        config["maxOutputTokens"] = ceiling
        config.pop("max_output_tokens", None)
    return config


def build_request(model, key_index, body):
    """(url, payload, headers, api_model, opener) for one lane request.

    Called from `_gemini_request_one` before any reservation, exactly where the
    OpenAI-compatible providers are translated.
    """
    api_model = api_model_of(model)
    if not api_model:
        return None
    if not lane_enabled():
        raise LaneAccountError("لایهٔ اکانت‌ها خاموش است", retry_after=600,
                               reason="off")
    row = account_for_key(key_index)
    if not row or str(row["status"] or "") != "active":
        raise LaneAccountError("اکانت این کلید فعال نیست", retry_after=600)
    # Every caller in this system hands `_gemini_generate` serialized bytes, but
    # a dict is just as readable a body and refusing one would be a failure with
    # no cause.
    if isinstance(body, dict):
        doc = body
    else:
        try:
            doc = json.loads(body.decode("utf-8")
                             if isinstance(body, (bytes, bytearray)) else body)
        except Exception as exc:
            raise LaneBodyError("بدنهٔ درخواست خوانده نشد") from exc
    if not isinstance(doc, dict):
        raise LaneBodyError("بدنهٔ درخواست خوانده نشد")
    catalog_row = model_row(api_model)
    _check_body(doc, catalog_row)
    request = dict(doc)
    # `safetySettings` is not part of this endpoint's contract.
    request.pop("safetySettings", None)
    request.pop("safety_settings", None)
    request["sessionId"] = _session_id(doc)
    config = _translate_config(request.get("generationConfig"), catalog_row)
    if config:
        request["generationConfig"] = config
    else:
        request.pop("generationConfig", None)
    if "claude" in api_model.casefold() and request.get("tools"):
        # The Claude bases behind this endpoint validate tool arguments; without
        # it a call can come back with arguments that do not match the schema.
        tool_config = dict(request.get("toolConfig") or {})
        calling = dict(tool_config.get("functionCallingConfig") or {})
        calling.setdefault("mode", "VALIDATED")
        tool_config["functionCallingConfig"] = calling
        request["toolConfig"] = tool_config
    envelope = {
        "model": api_model,
        "userAgent": "antigravity",
        "requestType": "agent",
        "requestId": "agent-" + str(uuid.uuid4()),
        "project": str(row["project_id"] or "").strip() or _QUOTA_PROJECT,
        "request": request,
    }
    opener = account_opener(row)
    token = access_token_for(row)
    headers = {"Content-Type": "application/json", "Accept": "*/*",
               "User-Agent": _CLIENT_UA,
               "x-goog-api-client": _GOOG_API_CLIENT,
               "Authorization": "Bearer " + token}
    payload = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    _touch(row["id"], last_used_at=_now_iso())
    return (_API_DAILY + _PATH_GENERATE, payload, headers, api_model, opener)


def to_gemini_response(doc, api_model):
    """The endpoint's answer, as an ordinary Gemini generateContent response.

    The answer arrives wrapped — `{"response": {...}, "traceId": ...}` — and a
    tool call from a Claude base finishes with `OTHER` where Gemini says `STOP`.
    Both are unwrapped/normalized here so every existing caller, tool loop and
    telemetry field keeps working untouched.
    """
    if not isinstance(doc, dict):
        raise LaneBodyError("پاسخ خوانده نشد")
    inner = doc.get("response")
    if isinstance(inner, dict):
        doc = inner
    candidates = doc.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        # An answer with no candidate is not a transport failure — it is a
        # safety block or an empty MAX_TOKENS turn, and the public path returns
        # exactly this shape. Handing back the same shape keeps the callers'
        # existing «از سمت سرویس فیلتر شد» answer instead of turning a filtered
        # reply into a fail-over to another model.
        empty = {"candidates": [{"content": {"role": "model", "parts": []},
                                 "finishReason": str(doc.get("finishReason")
                                                     or "OTHER")}],
                 "modelVersion": str(doc.get("modelVersion") or api_model)[:120]}
        feedback = doc.get("promptFeedback")
        if isinstance(feedback, dict):
            empty["promptFeedback"] = feedback
        usage = doc.get("usageMetadata")
        if isinstance(usage, dict):
            empty["usageMetadata"] = usage
        return empty
    cleaned = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        content = dict(candidate.get("content") or {})
        parts = _visible_parts(content.get("parts"))
        content["role"] = content.get("role") or "model"
        content["parts"] = parts
        entry = dict(candidate)
        entry["content"] = content
        finish = str(entry.get("finishReason") or "").upper()
        if parts and finish in ("", "OTHER"):
            entry["finishReason"] = "STOP"
        elif not finish:
            entry["finishReason"] = "STOP"
        cleaned.append(entry)
    if not cleaned:
        cleaned = [{"content": {"role": "model", "parts": []},
                    "finishReason": "OTHER"}]
    out = {"candidates": cleaned,
           "modelVersion": str(doc.get("modelVersion") or api_model)[:120]}
    usage = doc.get("usageMetadata")
    if isinstance(usage, dict):
        out["usageMetadata"] = usage
    feedback = doc.get("promptFeedback")
    if isinstance(feedback, dict):
        out["promptFeedback"] = feedback
    return out


def note_http_error(model, key_index, status, raw):
    """Record what Google just said about this account, for the next pick.

    A 429 here is not the same event as a 429 on an API key: it means this
    *subscription* window is spent, so the account leaves the rotation until
    its own reset time instead of being retried in a minute.
    """
    api_model = api_model_of(model)
    if not api_model:
        return
    row = account_for_key(key_index)
    if not row:
        return
    pool = model_pool(api_model)
    message = ""
    reason = ""
    retry_after = None
    try:
        doc = json.loads((raw or b"{}").decode("utf-8", "replace"))
        error = doc.get("error") or {}
        message = str(error.get("message") or "")[:200]
        for detail in error.get("details") or []:
            if not isinstance(detail, dict):
                continue
            if str(detail.get("reason") or ""):
                reason = str(detail["reason"])
            delay = str(detail.get("retryDelay") or "")
            if delay.endswith("s"):
                try:
                    retry_after = float(delay[:-1])
                except ValueError:
                    pass
    except Exception:
        pass
    if status == 429:
        seconds = retry_after
        if seconds is None:
            when = None
            rows = quota_map(row["id"])
            for window in ("5h", "weekly"):
                bucket = rows.get("%s-%s" % (pool, window))
                candidate = _parse_reset(bucket["reset_time"]) if bucket else None
                if candidate and (when is None or candidate < when):
                    when = candidate
            seconds = ((when - datetime.now(timezone.utc)).total_seconds()
                       if when else 900)
        set_block(row["id"], pool, max(60.0, min(seconds, 8 * 3600)),
                  reason or "quota")
        _touch(row["id"], last_error="سهمیهٔ %s تمام شد" % pool)
        _log("warn", "ai account #%d pool %s exhausted (%s)"
             % (int(row["id"]), pool, reason or "429"))
        _schedule_refresh(int(row["id"]))
        return
    if status in (401, 403):
        # A revoked grant or an account Google wants verified: both need a
        # human, so keep it out of rotation long enough to stop the churn.
        set_block(row["id"], pool, 1800, reason or str(status))
        _touch(row["id"], last_error=message or "دسترسی رد شد (%s)" % status)
        _schedule_refresh(int(row["id"]))
        return
    if status >= 500:
        set_block(row["id"], pool, 120, "server")
        return
    if status == 400 and message:
        _touch(row["id"], last_error=message)


def note_success(model, key_index):
    api_model = api_model_of(model)
    if not api_model:
        return
    row = account_for_key(key_index)
    if not row:
        return
    clear_block(row["id"], model_pool(api_model))
    _touch(row["id"], last_ok_at=_now_iso(), last_error=None)


# ---------------------------------------------------------------------------
# Live check + background upkeep
# ---------------------------------------------------------------------------

def check_account(row, timeout=25):
    """Everything about one account, measured rather than assumed.

    Returns a dict the UI prints as-is: the proxy's real exit address, whether
    it differs from this server's, who the account is, and the four numbers.
    """
    out = {"proxy": proxy_label(account_proxy(row)), "exit_ip": None,
           "server_ip": server_ip(), "email": row["email"], "quota": {},
           "error": None, "project": row["project_id"]}
    try:
        opener = account_opener(row, timeout=timeout)
    except LaneError as exc:
        out["error"] = str(exc)
        return out
    out["exit_ip"] = exit_ip(opener, timeout=timeout)
    try:
        token = access_token_for(row, force=True)
    except LaneError as exc:
        out["error"] = str(exc)
        _touch(row["id"], last_error=str(exc)[:200], exit_ip=out["exit_ip"])
        return out
    email = account_email(token, opener)
    if email:
        out["email"] = email
    project = account_project(token, opener)
    if project:
        out["project"] = project
    try:
        out["quota"] = fetch_quota(account(row["id"]) or row)
    except LaneError as exc:
        out["error"] = str(exc)
    fields = {"exit_ip": out["exit_ip"], "last_error": out["error"]}
    if email:
        fields["email"] = email
    if project:
        fields["project_id"] = project
    if not out["error"]:
        fields["last_ok_at"] = _now_iso()
    _touch(row["id"], **fields)
    return out


_refresh_queue: set = set()


def _schedule_refresh(account_id):
    with _lock:
        _refresh_queue.add(int(account_id))


def _notify(text):
    sender = _D.get("notify")
    if not sender:
        return
    try:
        sender(text)
    except Exception:
        pass


def _alert_once(row, kind, text):
    """Say something the first time it becomes true, and not again.

    The whole point of the lane is that one account running out is ORDINARY —
    the next one takes over and nobody needs to hear about it. Only the two
    things Mohsen has to act on are worth a message, and each is said once
    until the account is healthy again.
    """
    if str(row["alerted"] or "") == kind:
        return
    _touch(row["id"], alerted=kind)
    _notify(text)


def refresh_all(force=False):
    """One pass of token + quota upkeep. Safe to call from anywhere."""
    if not configured():
        return 0
    done = 0
    with _lock:
        urgent = set(_refresh_queue)
        _refresh_queue.clear()
    live = accounts()
    for row in live:
        if str(row["status"] or "") != "active":
            continue
        if not row["proxy_enc"] and not row["allow_direct"]:
            continue
        stale = True
        if not force and int(row["id"]) not in urgent:
            newest = None
            for quota in quota_rows(row["id"]):
                when = _parse_reset(quota["checked_at"])
                if when and (newest is None or when > newest):
                    newest = when
            if newest and (datetime.now(timezone.utc) - newest).total_seconds() \
                    < _QUOTA_TTL:
                stale = False
        if not stale:
            continue
        try:
            fetch_quota(row)
            _touch(row["id"], last_error=None, last_ok_at=_now_iso(),
                   alerted=None)
            done += 1
        except LaneAccountError as exc:
            _touch(row["id"], last_error=str(exc)[:200])
            if exc.reason == "reauth":
                _alert_once(row, "reauth",
                            "⚠️ ورود «%s» باطل شده — از «اکانت‌های هوش "
                            "مصنوعی» دوباره وصلش کن." % (row["label"] or "اکانت"))
            elif exc.reason == "proxy":
                _alert_once(row, "proxy",
                            "⚠️ پروکسی «%s» جواب نمی‌دهد؛ تا درست شدنش این "
                            "اکانت استفاده نمی‌شود."
                            % (row["label"] or "اکانت"))
            elif exc.reason == "verify":
                _alert_once(row, "verify",
                            "⚠️ گوگل برای «%s» تأیید هویت می‌خواهد."
                            % (row["label"] or "اکانت"))
        except LaneError as exc:
            _touch(row["id"], last_error=str(exc)[:200])
        except Exception as exc:
            _touch(row["id"], last_error=type(exc).__name__)
        # A small gap between accounts: several identical calls leaving at the
        # same instant from different addresses is a pattern, not traffic.
        time.sleep(0.6)
    _check_dry()
    return done


def _check_dry():
    """Say so once when the lane as a whole has nothing left to give.

    One account out of three being spent is the mechanism working. All of them
    at once is the day he wanted to know about, because from then on every
    answer comes from the API keys until a window resets.
    """
    if not accounts():
        return
    setter = _D.get("set_setting")
    getter = _D.get("get_setting")
    if not setter or not getter:
        return
    dry = not eligible_accounts(_POOL_GEMINI)
    was = str(getter(_SETTING_DRY, "0") or "0") == "1"
    if dry == was:
        return
    setter(_SETTING_DRY, "1" if dry else "0")
    if dry:
        when = None
        for row in accounts():
            candidate = next_reset(row["id"], _POOL_GEMINI)
            if candidate and (when is None or candidate < when):
                when = candidate
        _notify("⏳ سهمیهٔ همهٔ اکانت‌ها تمام شد؛ تا بازگشتشان همه‌چیز با "
                "کلیدهای API پیش می‌رود.%s"
                % (("\nنزدیک‌ترین بازنشانی: %s" % when.isoformat(timespec="minutes"))
                   if when else ""))
    else:
        _notify("✅ سهمیهٔ اکانت‌ها برگشت.")


def _worker():
    while True:
        try:
            if lane_enabled():
                refresh_all()
        except Exception as exc:
            _log("warn", "ai account upkeep: %s" % type(exc).__name__)
        time.sleep(60)


def start_worker():
    global _worker_started
    with _lock:
        if _worker_started or not configured():
            return
        _worker_started = True
    threading.Thread(target=_worker, daemon=True,
                     name="ai-accounts-upkeep").start()


# ---------------------------------------------------------------------------
# Status, for the one screen that shows all of it
# ---------------------------------------------------------------------------

def status():
    """Everything the «اکانت‌های هوش مصنوعی» screen needs, already resolved."""
    rows = accounts()
    out = {"enabled": lane_enabled(), "placement": placement(),
           "accounts": [], "models_on": len(enabled_catalog_models()),
           "models_known": len(model_rows()), "server_ip": _ip_cache["direct"]}
    now = time.time()
    for row in rows:
        quota = quota_map(row["id"])
        entry = {
            "id": int(row["id"]), "label": row["label"],
            "email": row["email"], "status": row["status"],
            "proxy": proxy_label(safe_proxy(row)),
            "allow_direct": bool(row["allow_direct"]),
            "exit_ip": row["exit_ip"], "last_error": row["last_error"],
            "last_ok_at": row["last_ok_at"], "buckets": {},
            "blocked": {}, "ready": True,
        }
        for bucket in _BUCKETS:
            quota_row = quota.get(bucket)
            entry["buckets"][bucket] = {
                "remaining": (float(quota_row["remaining"])
                              if quota_row is not None
                              and quota_row["remaining"] is not None else None),
                "reset_time": quota_row["reset_time"] if quota_row else None,
                "description": quota_row["description"] if quota_row else None,
                "checked_at": quota_row["checked_at"] if quota_row else None,
            }
        for pool in (_POOL_GEMINI, _POOL_3P):
            until = block_until(row["id"], pool)
            entry["blocked"][pool] = max(0.0, until - now)
        if str(row["status"] or "") != "active":
            entry["ready"] = False
        elif not row["proxy_enc"] and not row["allow_direct"]:
            entry["ready"] = False
        out["accounts"].append(entry)
    return out


