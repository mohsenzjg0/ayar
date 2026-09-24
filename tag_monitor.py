"""Tag monitor — «مانیتورینگ تگ».

Tells the owner when somebody mentions one of his X accounts.

It is deliberately the SAME accounts as «کار» ([[giveaway-monitor]]): the same
cookie jars in the «کار» folder, the same per-account proxies, the same
`_SessionPool` accounting. Mohsen's words were "اصلاً اکانت‌ها مشترک هستند …
کلاً یکی‌ان" — so this module does not keep an account list of its own at all.
It asks `giveaway_monitor` for the sessions and works with whatever it gets,
which makes "add a jar to «کار» and the tag monitor picks it up" true by
construction rather than by two lists being kept in step by hand.

The rules that are not negotiable, all inherited from «کار» for the same
reasons and NOT to be "simplified" away:

1. **No proxy, no read.** An account whose own exit is missing or dead is not
   swept. There is no temporarily-direct: one read from the server's address is
   enough to tell X that these accounts belong to one person. When nothing is
   left with a way out the monitor HOLDS and says so, rather than looking for
   another route.
2. **No mention is lost.** A fetched mention is committed to `tag_mentions`
   before anything tries to deliver it, and an account's watermark only moves
   across mentions already stored. A Telegram outage or a crash delays a
   message; it never drops one.
3. **One thread, taking turns.** The sweep is single-threaded on purpose —
   that is what makes fetching or announcing the same mention twice
   structurally impossible. The ceiling is X's per-session budget, not threads.

The sweep spreads every account across `interval_minutes` (10 by default), so
with ten accounts one is checked each minute and each account comes round every
ten.

That pace is only worth anything if X answers with what is actually there, and
asked without a cursor it does not — it answers from a page that can be a day
old, which is why tags used to arrive in a batch at four in the morning. Every
read carries the account's own cursor now; see the note over `_MENTIONS_URL`.
"""

import json
import re
import sqlite3
import threading
import time
import urllib.parse

import ghost_monitor as _gm
import giveaway_monitor as _gvw

CTX = {
    "db_path": "",
    "notify": None,      # callable(mention) -> message_id; delivers to the channel
    "alert": None,       # callable(text); speaks to the admin only
    "log": None,
    "now": None,         # injectable clock, for the offline tests
}

DEFAULT_CHANNEL = "@adazadajdrin"

DEFAULT_SETTINGS = {
    "enabled": "1",
    "channel": DEFAULT_CHANNEL,
    "interval_minutes": "10",
    "min_gap_seconds": "8",
    "per_account_count": "20",
    "mentions_retention_days": "30",
    "include_replies": "1",
    "include_retweets": "0",
    "hold_until": "0",
    "hold_reason": "",
}

# Reasons the whole monitor stands down. Worded very differently in the panel:
# a chosen pause is not an outage.
HOLD_NO_PROXY = _gvw.HOLD_NO_PROXY
HOLD_BUDGET = _gvw.HOLD_BUDGET
# «کار» stores the transport error's own category as the hold reason; using the
# same strings keeps one vocabulary across both monitors.
HOLD_RATE_LIMIT = _gm.E_RATE_LIMIT
HOLD_AUTH = _gm.E_AUTH

_MAX_TEXT_CHARS = 2000
_CHANNEL_TEXT_LIMIT = 2800
_SEND_ERROR_GAP = 3600
_SEND_ERROR_AFTER = 3
_MAX_SEND_ATTEMPTS = 20
# A first sight of an account must not replay its whole mention history into
# the channel. Only this many of the newest are delivered on the first sweep;
# everything older is stored already-sent so it can never arrive later either.
_FIRST_RUN_DELIVER = 0

_STATE_LOCK = threading.RLock()
_threads = []
_stop = threading.Event()
_send_error_at = [0.0]


def configure(**kw):
    CTX.update({k: v for k, v in kw.items() if v is not None})


def _now():
    return float((CTX.get("now") or time.time)())


def _log(msg):
    fn = CTX.get("log")
    if callable(fn):
        try:
            fn(msg)
        except Exception:
            pass


def _alert(text):
    fn = CTX.get("alert")
    if callable(fn):
        try:
            fn(text)
        except Exception:
            pass


def db(timeout=15):
    conn = sqlite3.connect(CTX["db_path"], timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
    return conn


# ---------------------------------------------------------------------------
# Schema + settings
# ---------------------------------------------------------------------------

def ensure_schema(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        cur = conn.cursor()
        cur.execute(
            "CREATE TABLE IF NOT EXISTS tag_settings ("
            " key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # One row per swept account. `handle_key` is the account label folded to
        # lower case — the cookie file's own name, so it survives a re-export.
        cur.execute(
            "CREATE TABLE IF NOT EXISTS tag_accounts ("
            " handle_key TEXT PRIMARY KEY,"
            " handle TEXT NOT NULL,"
            " x_user_id TEXT NOT NULL DEFAULT '',"
            " active INTEGER NOT NULL DEFAULT 1,"
            " last_seen_id TEXT NOT NULL DEFAULT '',"
            " next_due_at REAL NOT NULL DEFAULT 0,"
            " last_checked_at REAL NOT NULL DEFAULT 0,"
            " last_error TEXT NOT NULL DEFAULT '',"
            " checks INTEGER NOT NULL DEFAULT 0,"
            " found INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL DEFAULT '',"
            # X's own "everything newer than this" mark. Without it the
            # notifications page answers from a cache that is hours stale — see
            # the note over `_MENTIONS_URL`.
            " top_cursor TEXT NOT NULL DEFAULT '',"
            " full_read_at REAL NOT NULL DEFAULT 0)")
        _gvw._add_column(cur, "tag_accounts", "top_cursor",
                         "TEXT NOT NULL DEFAULT ''")
        _gvw._add_column(cur, "tag_accounts", "full_read_at",
                         "REAL NOT NULL DEFAULT 0")
        # Insert-then-send: a row exists before anything tries to deliver it,
        # so nothing can be announced twice and nothing can be lost.
        cur.execute(
            "CREATE TABLE IF NOT EXISTS tag_mentions ("
            " tweet_id TEXT NOT NULL,"
            " handle_key TEXT NOT NULL,"
            " handle TEXT NOT NULL DEFAULT '',"
            " author TEXT NOT NULL DEFAULT '',"
            " author_name TEXT NOT NULL DEFAULT '',"
            " body TEXT NOT NULL DEFAULT '',"
            " url TEXT NOT NULL DEFAULT '',"
            " created_at REAL NOT NULL DEFAULT 0,"
            " found_at REAL NOT NULL DEFAULT 0,"
            " sent INTEGER NOT NULL DEFAULT 0,"
            " send_attempts INTEGER NOT NULL DEFAULT 0,"
            " send_error TEXT NOT NULL DEFAULT '',"
            " message_id INTEGER,"
            " PRIMARY KEY (tweet_id, handle_key))")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tag_mentions_pending "
                    "ON tag_mentions(sent, found_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tag_accounts_due "
                    "ON tag_accounts(active, next_due_at)")
        for key, value in DEFAULT_SETTINGS.items():
            cur.execute("INSERT OR IGNORE INTO tag_settings(key, value) "
                        "VALUES (?,?)", (key, value))
        conn.commit()
    finally:
        if own:
            conn.close()


def get_setting(key, default=None, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute("SELECT value FROM tag_settings WHERE key=?",
                           (key,)).fetchone()
    except sqlite3.Error:
        return DEFAULT_SETTINGS.get(key, default)
    finally:
        if own:
            conn.close()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    return row["value"]


def set_setting(key, value, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        conn.execute("INSERT INTO tag_settings(key, value) VALUES (?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, str(value)))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def _int_setting(key, conn=None):
    try:
        return int(float(get_setting(key, conn=conn)))
    except (TypeError, ValueError):
        return int(float(DEFAULT_SETTINGS.get(key, 0) or 0))


def _bool_setting(key, conn=None):
    return str(get_setting(key, conn=conn) or "").strip() in ("1", "true", "yes", "on")


def channel(conn=None):
    return (get_setting("channel", conn=conn) or DEFAULT_CHANNEL).strip() or DEFAULT_CHANNEL


# ---------------------------------------------------------------------------
# Hold — the whole monitor standing down
# ---------------------------------------------------------------------------

def hold_state(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        try:
            until = float(get_setting("hold_until", conn=conn) or 0)
        except (TypeError, ValueError):
            until = 0.0
        if until <= _now():
            return 0.0, ""
        return until, get_setting("hold_reason", "", conn=conn) or ""
    finally:
        if own:
            conn.close()


def _set_hold(seconds, reason, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        set_setting("hold_until", "%.3f" % (_now() + max(1.0, float(seconds))),
                    conn=conn)
        set_setting("hold_reason", reason, conn=conn)
        conn.commit()
    finally:
        if own:
            conn.close()


def clear_hold(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        set_setting("hold_until", "0", conn=conn)
        set_setting("hold_reason", "", conn=conn)
        conn.commit()
    finally:
        if own:
            conn.close()


def _hold_reason_is(reason):
    hold, held = hold_state()
    return bool(hold) and held == reason


# ---------------------------------------------------------------------------
# Accounts — mirrored from «کار», never kept by hand
# ---------------------------------------------------------------------------

def _handle_key(label):
    return (label or "").strip().lstrip("@").casefold()


def _jar_labels(conn):
    """Every «کار» cookie jar, whether or not it currently yields a session.

    build_observers() only returns the jars that produced a WORKING session, so
    an account whose proxy is missing or dead is simply absent from it. Reading
    the jar list separately is what lets a newly-added account appear here at
    all: it used to be invisible until somebody happened to give it a proxy,
    which read exactly like "adding an account for tagging does not work".
    """
    try:
        return [(_gvw.account_label(row), row)
                for row in _gvw.cookie_file_rows(conn)]
    except Exception:
        return []


def sync_accounts(conn=None):
    """Make the account table agree with the «کار» cookie jars.

    Returns (observers, problems). Every jar is registered. One whose session or
    proxy is not usable is registered DEACTIVATED with the reason rather than
    left out, so it is visible and one proxy away from working; and an account
    that «کار» can no longer use is deactivated rather than deleted, so its
    watermark and its history survive a proxy going down and coming back —
    which is exactly the case Mohsen asked to be sure about.
    """
    own = conn is None
    conn = conn or db()
    try:
        observers, problems = _gvw.build_observers()
        live = {}
        for observer in observers:
            label = getattr(observer, "label", "") or observer.screen_name or ""
            key = _handle_key(label)
            if key:
                live[key] = observer
        # Jars that exist but produced no session, and why. build_observers
        # reports those as "<label>: <reason>", which is the message worth
        # showing — it names the thing to fix.
        reasons = {}
        for problem in problems:
            label, _, why = str(problem).partition(":")
            key = _handle_key(label.strip())
            if key:
                reasons[key] = why.strip()[:200]
        try:
            proxies = _gvw.proxy_map(conn=conn)
        except Exception:
            proxies = {}
        idle = {}
        for label, _row in _jar_labels(conn):
            key = _handle_key(label)
            if not key or key in live:
                continue
            idle[key] = (label, reasons.get(key)
                         or ("پروکسی ندارد" if not proxies.get(label)
                             else "نشست/پروکسی جواب نداد"))

        now = _now()
        known = {r["handle_key"]: r for r in conn.execute(
            "SELECT * FROM tag_accounts").fetchall()}
        for key, observer in live.items():
            label = getattr(observer, "label", "") or observer.screen_name or key
            if key in known:
                conn.execute(
                    "UPDATE tag_accounts SET handle=?, x_user_id=?, active=1, "
                    "last_error='' WHERE handle_key=?",
                    (label, observer.x_user_id or known[key]["x_user_id"], key))
            else:
                # A new account starts due immediately but with no watermark;
                # the first sweep sets the watermark and delivers nothing, so
                # adding a jar never floods the channel with old mentions.
                conn.execute(
                    "INSERT INTO tag_accounts(handle_key, handle, x_user_id, "
                    "active, next_due_at, created_at) VALUES (?,?,?,1,?,?)",
                    (key, label, observer.x_user_id or "", now,
                     time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())))
        for key, (label, why) in idle.items():
            if key in known:
                conn.execute(
                    "UPDATE tag_accounts SET handle=?, active=0, last_error=? "
                    "WHERE handle_key=?", (label, why, key))
            else:
                conn.execute(
                    "INSERT INTO tag_accounts(handle_key, handle, x_user_id, "
                    "active, last_error, next_due_at, created_at) "
                    "VALUES (?,?,'',0,?,?,?)",
                    (key, label, why, now,
                     time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())))
        gone = [k for k in known if k not in live and k not in idle]
        for key in gone:
            conn.execute("UPDATE tag_accounts SET active=0 WHERE handle_key=?",
                         (key,))
        conn.commit()
        return observers, problems
    finally:
        if own:
            conn.close()


def account_rows(active_only=False, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        sql = "SELECT * FROM tag_accounts"
        if active_only:
            sql += " WHERE active=1"
        sql += " ORDER BY handle COLLATE NOCASE"
        return conn.execute(sql).fetchall()
    finally:
        if own:
            conn.close()


def account_count(active_only=True, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        sql = "SELECT COUNT(*) AS n FROM tag_accounts"
        if active_only:
            sql += " WHERE active=1"
        row = conn.execute(sql).fetchone()
        return int((row or {"n": 0})["n"] or 0)
    finally:
        if own:
            conn.close()


def cycle_gap(conn=None):
    """Seconds between two X calls.

    The owner's wish is the whole list inside `interval_minutes`, so ten
    accounts across ten minutes is one call a minute. X's own per-window
    budget is the second pacing and the slower of the two wins — a sweep that
    runs late beats one that runs on time and then sits frozen for a quarter of
    an hour.
    """
    own = conn is None
    conn = conn or db()
    try:
        active = account_count(active_only=True, conn=conn)
        interval = _int_setting("interval_minutes", conn=conn) * 60
        floor = _int_setting("min_gap_seconds", conn=conn)
        if active <= 0:
            return max(floor, 30)
        budget = _gvw._RATE_WINDOW / float(_gvw.rate_budget())
        return max(floor, interval / float(active), budget)
    finally:
        if own:
            conn.close()


def claim_due(conn=None):
    """The account most overdue for a visit, or None."""
    own = conn is None
    conn = conn or db()
    try:
        now = _now()
        row = conn.execute(
            "SELECT * FROM tag_accounts WHERE active=1 AND next_due_at <= ? "
            "ORDER BY next_due_at LIMIT 1", (now,)).fetchone()
        if row is None:
            return None
        # Lease it at once so a manual «بررسی فوری» running at the same moment
        # cannot pick the same account.
        conn.execute("UPDATE tag_accounts SET next_due_at=? WHERE handle_key=?",
                     (now + 120, row["handle_key"]))
        conn.commit()
        return row
    finally:
        if own:
            conn.close()


def scan_now(handle_keys=None, conn=None):
    """Make accounts due right now. Returns how many were queued."""
    own = conn is None
    conn = conn or db()
    try:
        if handle_keys:
            marks = ",".join("?" * len(handle_keys))
            cur = conn.execute(
                "UPDATE tag_accounts SET next_due_at=0 WHERE active=1 "
                "AND handle_key IN (%s)" % marks, list(handle_keys))
        else:
            cur = conn.execute(
                "UPDATE tag_accounts SET next_due_at=0 WHERE active=1")
        conn.commit()
        return cur.rowcount or 0
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Fetching mentions
# ---------------------------------------------------------------------------

# The account's own mentions timeline. A plain REST endpoint on purpose:
#
#  * it is literally the "who tagged me" feed, not a keyword query that has to
#    be filtered back down to real mentions;
#  * it carries no GraphQL query id, so unlike every /graphql path there is
#    nothing for X to rotate out from under us. `SearchTimeline` was tried
#    first and X answers 404 to it for this client on every host, with a valid
#    id read live from its own bundle — measured 2026-08-09, with
#    UserByScreenName returning 200 through the same session as the control.
#
# ASKED WITHOUT A CURSOR IT ANSWERS FROM A STALE PAGE, and that was the whole
# "the tag arrives at four in the morning" bug. Measured live on 2026-08-14 on
# @bullmode18: the plain call had answered the same 31-hour-old top for a whole
# day of ten-minute sweeps, while the very same session asking with the page's
# own `cursor-top` came straight back with a mention from three hours earlier.
# The moment that cursored call is made the plain page catches up too — X's
# cache is refreshed by it — which is why the delayed tags all used to land in
# one batch: they waited for whatever refreshed that page on X's side.
#
# So the cursor is the read. `full_read_at` still forces a plain page now and
# then: it is the re-baseline that recovers anything a bad or consumed cursor
# would otherwise have skipped, and asking the same cursor twice returns
# nothing the second time.
_MENTIONS_URL = ("https://x.com/i/api/2/notifications/mentions.json"
                 "?count=%d&tweet_mode=extended")

# How long an account may go without a plain, cursor-less read.
_FULL_READ_GAP = 1800


def _top_cursor(data):
    """X's "everything newer than this" mark for the next read.

    Present on every answer, including the empty ones, so a quiet account still
    moves its mark forward instead of re-asking a cursor X has already spent.
    """
    timeline = (data or {}).get("timeline") or {}
    for instruction in timeline.get("instructions") or []:
        entries = (instruction.get("addEntries") or {}).get("entries") or []
        for entry in entries:
            if not str(entry.get("entryId") or "").startswith("cursor-top"):
                continue
            value = (((entry.get("content") or {}).get("operation") or {})
                     .get("cursor") or {}).get("value")
            if value:
                return str(value)
    return ""


def fetch_mentions(observer, count=20, cursor=""):
    """Every recent post that tagged this account, newest first.

    Returns `(posts, next_cursor)`. Hand back the cursor on the next call and X
    answers with what has arrived since instead of a cached page.
    """
    url = _MENTIONS_URL % int(count)
    if cursor:
        url += "&cursor=" + urllib.parse.quote(str(cursor), safe="")
    data = observer.get_json(url)
    objects = (data or {}).get("globalObjects")
    if objects is None:
        raise _gm.ObserverError(_gm.E_SCHEMA, "mentions payload had no globalObjects")
    tweets = objects.get("tweets") or {}
    users = objects.get("users") or {}
    posts = []
    for key, tweet in tweets.items():
        tweet_id = str(tweet.get("id_str") or key)
        if not tweet_id.isdigit():
            continue
        author_id = str(tweet.get("user_id_str") or "")
        author = users.get(author_id) or {}
        posts.append({
            "id": tweet_id,
            "author_id": author_id,
            "handle": str(author.get("screen_name") or ""),
            "name": str(author.get("name") or ""),
            "text": str(tweet.get("full_text") or tweet.get("text") or "")[:_MAX_TEXT_CHARS],
            "lang": str(tweet.get("lang") or ""),
            "created_at": _gm._parse_x_time(tweet.get("created_at")),
            "is_retweet": bool(tweet.get("retweeted_status_id_str")
                               or str(tweet.get("full_text") or "").startswith("RT @")),
            "is_reply": bool(tweet.get("in_reply_to_status_id_str")),
            # X already resolved who was tagged; trusting its own entity list
            # beats re-deriving it from the text.
            "mentions": [str(m.get("screen_name") or "") for m in
                         ((tweet.get("entities") or {}).get("user_mentions") or [])],
        })
    posts.sort(key=lambda p: int(p["id"]), reverse=True)
    return posts, _top_cursor(data)


_MENTION_RE_CACHE = {}


def _mentions_handle(text, handle):
    """Does this text really tag the account?

    The fallback for when X sent no entity list. A bare substring would match
    the handle inside a longer one (@bullmode18x) or an email, so this wants a
    real @handle token.
    """
    bare = (handle or "").lstrip("@")
    if not bare:
        return False
    pattern = _MENTION_RE_CACHE.get(bare.casefold())
    if pattern is None:
        pattern = re.compile(r"(?<![A-Za-z0-9_])@%s(?![A-Za-z0-9_])"
                             % re.escape(bare), re.I)
        _MENTION_RE_CACHE[bare.casefold()] = pattern
    return bool(pattern.search(text or ""))


def _tags_account(post, handle):
    """X's own entity list first, the text only when it did not send one."""
    listed = post.get("mentions")
    if listed:
        bare = (handle or "").lstrip("@").casefold()
        return any((name or "").casefold() == bare for name in listed)
    return _mentions_handle(post.get("text"), handle)


def tweet_url(handle, tweet_id):
    return "https://twitter.com/%s/status/%s" % ((handle or "i").lstrip("@"),
                                                 tweet_id)


def _record_mentions(conn, row, posts, first_run):
    """Store what was found, then move the watermark. Never the other way.

    The watermark only ever moves across mentions that are already committed,
    so a crash between the two leaves work to redo — never work silently
    skipped.
    """
    handle_key = row["handle_key"]
    handle = row["handle"]
    own_id = str(row["x_user_id"] or "")
    last_seen = str(row["last_seen_id"] or "")
    fresh = []
    for post in posts:
        if last_seen and int(post["id"]) <= int(last_seen):
            continue
        # Your own post landing in your own notifications is not somebody
        # tagging you.
        if own_id and str(post.get("author_id") or "") == own_id:
            continue
        if post.get("is_retweet") and not _bool_setting("include_retweets", conn=conn):
            continue
        if post.get("is_reply") and not _bool_setting("include_replies", conn=conn):
            continue
        if not _tags_account(post, handle):
            continue
        fresh.append(post)
    if not fresh:
        newest = max((int(p["id"]) for p in posts), default=0)
        if newest and (not last_seen or newest > int(last_seen)):
            conn.execute("UPDATE tag_accounts SET last_seen_id=? WHERE handle_key=?",
                         (str(newest), handle_key))
        return 0
    fresh.sort(key=lambda p: int(p["id"]))
    # The first sight of an account records where it stands without replaying
    # its history into the channel. Those rows go in already marked sent, so a
    # later pass cannot deliver them either.
    deliver_from = len(fresh) - _FIRST_RUN_DELIVER if first_run else 0
    now = _now()
    stored = 0
    for i, post in enumerate(fresh):
        pre_sent = 1 if (first_run and i < deliver_from) else 0
        cur = conn.execute(
            "INSERT OR IGNORE INTO tag_mentions(tweet_id, handle_key, handle, "
            "author, author_name, body, url, created_at, found_at, sent) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (post["id"], handle_key, handle, post.get("handle") or "",
             post.get("name") or "", (post.get("text") or "")[:_MAX_TEXT_CHARS],
             tweet_url(post.get("handle") or handle, post["id"]),
             float(post.get("created_at") or 0), now, pre_sent))
        stored += cur.rowcount or 0
    newest = max(int(p["id"]) for p in fresh)
    if not last_seen or newest > int(last_seen):
        conn.execute("UPDATE tag_accounts SET last_seen_id=? WHERE handle_key=?",
                     (str(newest), handle_key))
    conn.execute("UPDATE tag_accounts SET found = found + ? WHERE handle_key=?",
                 (stored, handle_key))
    return stored


def _row_value(row, key, default=""):
    """A column that older rows — and the offline tests' hand-built ones — may
    not carry at all."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def check_account(row, observer, conn=None):
    """One account's sweep. Never raises."""
    own = conn is None
    conn = conn or db()
    try:
        first_run = not str(row["last_seen_id"] or "")
        gap = cycle_gap(conn=conn)
        cursor = str(_row_value(row, "top_cursor") or "")
        # A cursor-less read every half hour is the re-baseline: it is what
        # recovers a mention a spent cursor would have skipped, and it is how an
        # account with no cursor yet gets its first one.
        full = (not cursor
                or _now() - float(_row_value(row, "full_read_at", 0) or 0)
                > _FULL_READ_GAP)
        try:
            posts, next_cursor = fetch_mentions(
                observer, count=_int_setting("per_account_count", conn=conn),
                cursor="" if full else cursor)
        except _gm.ObserverError as exc:
            # Drop the cursor: whatever X objected to, the next read being a
            # plain one costs a cycle and cannot make things worse.
            conn.execute(
                "UPDATE tag_accounts SET last_error=?, last_checked_at=?, "
                "next_due_at=?, checks = checks + 1, top_cursor='' "
                "WHERE handle_key=?",
                (_gm.redact(str(exc))[:200], _now(), _now() + gap,
                 row["handle_key"]))
            conn.commit()
            _note_transport_error(exc, observer=observer, conn=conn)
            return 0
        except Exception as exc:
            conn.execute(
                "UPDATE tag_accounts SET last_error=?, last_checked_at=?, "
                "next_due_at=?, checks = checks + 1, top_cursor='' "
                "WHERE handle_key=?",
                (type(exc).__name__, _now(), _now() + gap, row["handle_key"]))
            conn.commit()
            return 0
        found = _record_mentions(conn, row, posts, first_run)
        # The cursor moves in the SAME commit as the mentions it read past. A
        # crash in between rolls both back, and the re-baseline finds them
        # again — the watermark rolled back with them.
        conn.execute(
            "UPDATE tag_accounts SET last_error='', last_checked_at=?, "
            "next_due_at=?, checks = checks + 1, top_cursor=?, full_read_at=? "
            "WHERE handle_key=?",
            (_now(), _now() + gap, next_cursor or cursor,
             _now() if full else float(_row_value(row, "full_read_at", 0) or 0),
             row["handle_key"]))
        conn.commit()
        return found
    finally:
        if own:
            conn.close()


def _note_transport_error(exc, observer=None, conn=None):
    """Park what X pushed back on, and only freeze when nothing is left.

    Delegated to «کار»'s pool so one 429 is accounted against the account that
    earned it in BOTH monitors — they are the same X sessions, and pretending
    otherwise is how a budget gets spent twice.
    """
    category = getattr(exc, "category", "")
    retry_after = int(getattr(exc, "retry_after", 0) or 0)
    pool = _gvw.current_pool()
    if pool is not None and observer is not None:
        try:
            pool.penalise(observer, category, retry_after)
        except Exception:
            pass
    if category == _gm.E_RATE_LIMIT:
        _set_hold(max(retry_after, 60), HOLD_RATE_LIMIT, conn=conn)
    elif category == _gm.E_AUTH:
        _set_hold(_gvw._HTTP_HOLD_ON_AUTH, HOLD_AUTH, conn=conn)


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------

def pending_mentions(limit=5, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        return conn.execute(
            "SELECT * FROM tag_mentions WHERE sent=0 AND send_attempts < ? "
            "ORDER BY found_at, tweet_id LIMIT ?",
            (_MAX_SEND_ATTEMPTS, int(limit))).fetchall()
    finally:
        if own:
            conn.close()


def _report_send_error(exc, attempts):
    """One "the channel refused" message an hour, not one per mention."""
    if attempts < _SEND_ERROR_AFTER:
        return
    now = _now()
    if now - _send_error_at[0] < _SEND_ERROR_GAP:
        return
    _send_error_at[0] = now
    _alert("⚠️ <b>مانیتورینگ تگ</b> — ارسال به کانال انجام نشد\n"
           "%s\n\nتگ‌ها گم نشده‌اند؛ ذخیره شده‌اند و دوباره تلاش می‌شود."
           % _gm.redact(str(exc))[:200])


def deliver_one(conn=None):
    """Send one stored mention. Returns True when something was delivered."""
    own = conn is None
    conn = conn or db()
    try:
        rows = pending_mentions(limit=1, conn=conn)
        if not rows:
            return False
        row = rows[0]
        notify = CTX.get("notify")
        if not callable(notify):
            return False
        attempts = int(row["send_attempts"] or 0) + 1
        # Count the attempt BEFORE the network call, and commit it. A crash
        # mid-send must not leave a mention that is retried forever.
        conn.execute("UPDATE tag_mentions SET send_attempts=? "
                     "WHERE tweet_id=? AND handle_key=?",
                     (attempts, row["tweet_id"], row["handle_key"]))
        conn.commit()
        try:
            message_id = notify(dict(row))
        except Exception as exc:
            conn.execute("UPDATE tag_mentions SET send_error=? "
                         "WHERE tweet_id=? AND handle_key=?",
                         (str(exc)[:200], row["tweet_id"], row["handle_key"]))
            conn.commit()
            _report_send_error(exc, attempts)
            return False
        conn.execute("UPDATE tag_mentions SET sent=1, send_error='', message_id=? "
                     "WHERE tweet_id=? AND handle_key=?",
                     (message_id, row["tweet_id"], row["handle_key"]))
        conn.commit()
        return True
    finally:
        if own:
            conn.close()


def format_message(mention):
    """The channel message, exactly as Mohsen specified it.

    The tagged account in bold, a row of hearts, the tweet's own words, a rule,
    then the link.
    """
    handle = (mention.get("handle") or "").lstrip("@")
    body = (mention.get("body") or "").strip()
    if len(body) > _CHANNEL_TEXT_LIMIT:
        body = body[:_CHANNEL_TEXT_LIMIT].rstrip() + " …"
    return ("اکانت تگ شده : <b>@%s</b>\n"
            "😍😍😍😍😍😍😍\n\n"
            "%s\n\n"
            "--------------------------\n"
            "لینک 👇\n\n"
            "%s" % (_esc(handle), _esc(body), _esc(mention.get("url") or "")))


def _esc(text):
    return (str(text or "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


# ---------------------------------------------------------------------------
# Loops
# ---------------------------------------------------------------------------

def _sweep_loop():
    """X calls only. Delivery lives on the other thread so a slow or refused
    Telegram send can never stretch the sweep."""
    last_sync = [0.0]
    while not _stop.is_set():
        try:
            if not _bool_setting("enabled"):
                _stop.wait(15)
                continue
            hold, _reason = hold_state()
            if hold:
                _stop.wait(min(30, max(1, hold - _now())))
                continue
            gap = 0.0
            observers = []
            # Re-read the jars every couple of minutes so a proxy that comes
            # back, or a newly uploaded account, joins without a restart.
            if _now() - last_sync[0] > 120:
                observers, problems = sync_accounts()
                last_sync[0] = _now()
                if problems:
                    _log("tag monitor: %s" % "; ".join(problems)[:300])
            conn = db()
            try:
                # «کار»'s adapter is asked for only so this monitor takes its
                # sessions — and its rate accounting — from exactly the same
                # pool. The mentions read itself needs no adapter.
                adapter = _gvw.get_adapter(conn=conn)
                if adapter is None:
                    gap = 60
                else:
                    pause = _gvw.rate_guard()
                    if pause:
                        _set_hold(pause, _gvw.HOLD_BUDGET, conn=conn)
                        gap = 0
                    else:
                        row = claim_due(conn=conn)
                        if row is None:
                            gap = 2
                        else:
                            observer = _observer_for(adapter, row["handle_key"])
                            if observer is None:
                                # No session of its own means no proxy of its
                                # own. Skipping is the correct outcome — see
                                # the module docstring.
                                conn.execute(
                                    "UPDATE tag_accounts SET active=0, "
                                    "last_error=? WHERE handle_key=?",
                                    ("نشست/پروکسی در دسترس نیست",
                                     row["handle_key"]))
                                conn.commit()
                                gap = 2
                            else:
                                gap = cycle_gap(conn=conn)
                                check_account(row, observer, conn=conn)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            if gap:
                _stop.wait(gap)
        except Exception as exc:
            _log("tag monitor: sweep error %s" % type(exc).__name__)
            _stop.wait(10)


def _observer_for(adapter, handle_key):
    """The session belonging to this account, and no other.

    Reading account A's mentions through account B's session would charge the
    wrong budget and, far worse, put two accounts on one exit — so there is no
    fallback here on purpose.
    """
    pool = getattr(adapter, "pool", None)
    for observer in (getattr(pool, "observers", None) or []):
        label = getattr(observer, "label", "") or observer.screen_name or ""
        if _handle_key(label) == handle_key:
            return observer
    return None


def _deliver_loop():
    while not _stop.is_set():
        try:
            if not _bool_setting("enabled"):
                _stop.wait(15)
                continue
            if not deliver_one():
                _stop.wait(5)
        except Exception as exc:
            _log("tag monitor: deliver error %s" % type(exc).__name__)
            _stop.wait(15)


def _proxy_loop():
    """«کار» owns the proxy testing; this loop only reacts to its verdicts.

    Two monitors testing the same exits twice as often would double the
    traffic on them for no extra information, so the health map is shared and
    this thread just watches whether anything is left standing.
    """
    first = True
    while not _stop.is_set():
        if _stop.wait(90 if first else _gvw._PROXY_RECHECK):
            return
        first = False
        try:
            if not _bool_setting("enabled"):
                continue
            health = _gvw.proxy_health()
            if not health:
                continue
            alive = [lab for lab, info in health.items() if info.get("ok")]
            dead = [lab for lab, info in health.items() if not info.get("ok")]
            if alive:
                if _hold_reason_is(HOLD_NO_PROXY):
                    clear_hold()
                    _alert("🟢 <b>مانیتورینگ تگ</b> — پروکسی‌ها برگشتند\n"
                           "%d اکانت دوباره فعال شد. هیچ تگی از قلم نیفتاده؛ "
                           "از همان‌جا که مانده بود ادامه می‌دهد."
                           % len(alive))
                continue
            # Nothing left with a way out. Doing nothing is the correct
            # behaviour: the alternative is reading X from the server's own
            # address, which is what all of this exists to prevent.
            if not _hold_reason_is(HOLD_NO_PROXY):
                _alert("🔴 <b>مانیتورینگ تگ متوقف شد</b>\n"
                       "هیچ‌کدام از پروکسی‌ها جواب نمی‌دهند، و بدون پروکسی از "
                       "آی‌پی خود سرور به توییتر وصل نمی‌شویم.\n"
                       "اکانت‌های خاموش: <code>%s</code>\n"
                       "به‌محض اینکه یک پروکسی برگردد، خودش ادامه می‌دهد و "
                       "چیزی گم نمی‌شود."
                       % _gm.redact(", ".join(dead))[:200])
            _set_hold(_gvw._PROXY_RECHECK + 60, HOLD_NO_PROXY)
        except Exception as exc:
            _log("tag monitor: proxy loop error %s" % type(exc).__name__)


def _prune_loop():
    while not _stop.is_set():
        if _stop.wait(6 * 3600):
            return
        try:
            days = _int_setting("mentions_retention_days")
            if days <= 0:
                continue
            cutoff = _now() - days * 86400
            conn = db()
            try:
                conn.execute("DELETE FROM tag_mentions WHERE sent=1 AND found_at < ?",
                             (cutoff,))
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:
            _log("tag monitor: prune error %s" % type(exc).__name__)


def start(**kw):
    configure(**kw)
    if not CTX.get("db_path"):
        raise RuntimeError("tag monitor needs db_path")
    ensure_schema()
    _stop.clear()
    with _STATE_LOCK:
        if _threads:
            return False
        for target, name in ((_sweep_loop, "tag-sweep"),
                             (_deliver_loop, "tag-deliver"),
                             (_proxy_loop, "tag-proxy"),
                             (_prune_loop, "tag-prune")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            _threads.append(thread)
    return True


def stop():
    _stop.set()
    with _STATE_LOCK:
        _threads.clear()


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def overview(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        rows = account_rows(conn=conn)
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM tag_mentions WHERE sent=0").fetchone()
        sent = conn.execute(
            "SELECT COUNT(*) AS n FROM tag_mentions WHERE sent=1").fetchone()
        hold, reason = hold_state(conn=conn)
        return {
            "enabled": _bool_setting("enabled", conn=conn),
            "channel": channel(conn=conn),
            "interval": _int_setting("interval_minutes", conn=conn),
            "accounts": [dict(r) for r in rows],
            "active": sum(1 for r in rows if r["active"]),
            "total": len(rows),
            "pending": int((pending or {"n": 0})["n"] or 0),
            "sent": int((sent or {"n": 0})["n"] or 0),
            "hold_until": hold,
            "hold_reason": reason,
            "gap": cycle_gap(conn=conn),
        }
    finally:
        if own:
            conn.close()


def recent(limit=8, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        return conn.execute(
            "SELECT * FROM tag_mentions WHERE sent=1 "
            "ORDER BY found_at DESC LIMIT ?", (int(limit),)).fetchall()
    finally:
        if own:
            conn.close()
