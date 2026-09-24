"""Giveaway / airdrop watcher for X — «مانیتورینگ کار».

Watches a list of X accounts, notices every new post, decides whether the post
is a giveaway/airdrop the owner could take part in, and forwards the ones that
are to a Telegram channel.

Three rules drive the whole design, and every one of them comes from a real
failure of the IFTTT setup this replaces:

  1. **A post is never lost.** A fetched post is written to `giveaway_posts`
     BEFORE anything tries to judge it, and the account watermark only moves
     past a post that is already stored. Judging happens afterwards, on its own
     thread, with retries. A crash, an AI outage or a Telegram hiccup delays a
     notification; it can never drop one.
  2. **The keyword library is an override, not just a fallback.** If the owner
     put a phrase in the library and a watched account's post contains it, that
     post is forwarded — no AI opinion required and none able to veto it. The
     library is also what keeps the system working while the AI is down.
  3. **Doubt sends.** A missed giveaway costs a lot; an extra notification
     costs nothing. The classifier is told to say so, and an `uncertain`
     verdict is delivered.

X access uses the ghost-ban monitor's transport (`ghost_monitor.Observer` /
`XAdapter` machinery) but a SEPARATE session: the cookie jar uploaded as
`giveaway.txt`. Sharing one X account between a once-an-hour ghost-ban probe
and a 200-account 10-minute polling loop would put the account the ghost
monitor depends on at risk, which is exactly why the owner made a second one.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timezone

import ghost_monitor as _gm

# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------

CTX = {
    "db_path": None,
    "read_upload": None,   # callable(row, max_bytes) -> file text
    "notify": None,        # callable(post_dict) -> {"message_id","chat_id"}
    "delete_message": None,  # callable(chat_id, message_id) -> telegram dict
    "alert": None,         # callable(text) -> None   (owner-facing warnings)
    "ai_json": None,       # callable(system, payload, schema, timeout)
                           #   -> (dict, model_name)
    "log": None,
    "now": time.time,
}

COOKIE_FOLDER = "cookies"
COOKIE_NAME_KEY = "giveaway"
# Sub-folder of `cookies` that holds one cookie jar per X account, each file
# named after the account it belongs to. Matched by substring so both «کار» and
# «کوکی های کار» are the work folder — the owner named it, not the code.
COOKIE_WORK_FOLDER_KEY = "کار"
_COOKIE_MAX_BYTES = 1 * 1024 * 1024

DEFAULT_SETTINGS = {
    "enabled": "1",
    # Every watched account is visited once per this window, spread evenly
    # across it rather than fired in one burst.
    "interval_minutes": "10",
    # Floor on the delay between two X calls, whatever the spread maths says.
    "min_gap_seconds": "2",
    # Ceiling on X calls per 15-minute window, PER SESSION. X's Posts endpoint
    # allows about 50 a window to a logged-in session; 40 leaves room for the
    # calls this monitor does not control (handle lookups, query-id refreshes)
    # and for X counting a little differently than we do. Whatever budget X
    # states in its own headers wins over this number when it is lower.
    # Every cookie jar in the «کار» folder is a session of its own, so the
    # ceiling for the whole sweep is this number times the number of jars —
    # which is why adding an account is the way to make the sweep faster.
    "rate_budget": "40",
    # Posts pulled per account per visit. 20 covers an account that posted a
    # dozen times inside one window; the watermark makes re-reads free.
    "fetch_count": "20",
    # A post older than this when first seen is recorded but not delivered —
    # it is history, not an opportunity. Only applies to accounts that already
    # have a watermark, so a newly added account never floods the channel.
    "max_post_age_hours": "24",
    # Deliver posts the classifier was unsure about.
    "send_on_uncertain": "1",
    "notify_ai_errors": "1",
    # Who judges a post. See MODE_* below — «auto» is the shipped behaviour and
    # the other two are the owner's manual override.
    "decide_mode": "auto",
    # How long a post keeps asking the AI for a verdict after a fallback
    # decision. Answers that arrive late still get delivered.
    "ai_retry_hours": "12",
    "channel": "@her85932o",
    "posts_retention_days": "45",
}

# Who judges a post.
#
# «auto» is what the monitor has always done and what the owner is happy with:
# the AI decides, and the keyword library carries the whole thing whenever the
# AI cannot answer. The other two exist because he also wants to be able to say
# so himself, rather than only ever finding out after the fact.
#
# What is true in ALL THREE: a library phrase can still send a post, and so can
# what the mode has learned to want. No setting on this panel may cause a post
# to be LOST — that invariant outranks every other line here.
#
# What is NOT true in all three, and used to be: that those two speak BEFORE the
# judge. In «ai» they speak only if the AI cannot answer. Picking «ai» is the
# owner saying "the model looks at everything", and a phrase match firing first
# turned that into a substring search wearing the AI's name.
MODE_AUTO = "auto"        # AI decides, library is the safety net
MODE_AI = "ai"            # only the AI judges; library covers outages only
MODE_LIBRARY = "library"  # never call the AI at all
MODES = (MODE_AUTO, MODE_AI, MODE_LIBRARY)

# The two brains that learn. «auto» and «ai» share one, because they are the
# same judge with different patience — teaching them apart would split the
# owner's examples across two half-empty sets for no gain.
LEARN_AI = "ai"
LEARN_LIBRARY = "library"
LEARN_BOTH = "both"       # taught by hand: belongs to whichever brain is asking

# Bump to re-seed the built-in keyword library into existing databases.
_LIBRARY_VERSION = "1"

# The starter library. Every one of these is deletable — it is a head start,
# not policy. Kept lowercase; matching is case-insensitive substring against a
# normalised copy of the post.
_BUILTIN_KEYWORDS = (
    "giveaway", "give away", "give-away", "airdrop", "air drop",
    "$giveaway", "#giveaway", "#airdrop", "#giveawayalert",
    "retweet to win", "rt to win", "rt & win", "rt and win",
    "like & retweet", "like and retweet", "like, rt", "tag 3 friends",
    "tag a friend", "tag 2 friends", "winners will", "lucky winner",
    "lucky winners", "random winner", "prize pool", "reward pool",
    "claim your", "claim now", "free mint", "whitelist spot",
    "wl spot", "testnet reward", "points campaign", "quest campaign",
    "trading competition", "trading contest", "share the prize",
    "prize", "raffle", "sweepstake", "lucky draw", "lottery",
    "🎁", "🎉", "🏆",
    # Non-English wording the owner's accounts actually use.
    "空投", "抽奖", "免费领取",           # zh: airdrop, lucky draw, claim free
    "エアドロップ", "プレゼント企画",        # ja
    "에어드랍", "이벤트 참여",              # ko
    "sorteio", "sorteo",                  # pt / es
    "розыгрыш", "раздача",                # ru
    "çekiliş",                            # tr
    "هدية", "سحب",                        # ar
    "ایردراپ", "گیواوی", "قرعه‌کشی",       # fa
)

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_STATUS_URL_RE = re.compile(
    r"(?:twitter\.com|x\.com)/(?:#!/)?([A-Za-z0-9_]{1,15})/status(?:es)?/(\d+)",
    re.I)
_BARE_STATUS_RE = re.compile(r"(?:twitter\.com|x\.com)/i/(?:web/)?status/(\d+)", re.I)
_PROFILE_URL_RE = re.compile(
    r"(?:twitter\.com|x\.com)/(?:#!/)?@?([A-Za-z0-9_]{1,15})/?(?:\?|$)", re.I)
# Invisible junk that carries no meaning: zero-width space/joiner, the
# bidi marks and the BOM. U+200C (ZWNJ) is deliberately NOT here — it is a
# real Persian letter-joining character, and deleting it turns «زنده‌باد» into
# a different word. It is handled separately, as a space, so «قرعه‌کشی» and
# «قرعه کشی» match each other.
_ZERO_WIDTH = re.compile("[​‍‎‏‪-‮⁦-⁩﻿]")
_ZWNJ = "‌"

_MAX_TEXT_CHARS = 2000
_MAX_LESSONS = 24           # few-shot examples handed to the classifier

# ── What the library mode learns from ──────────────────────────────────────
# The AI is taught by handing it the owner's examples inside the prompt. The
# library has no prompt, so it learns the only way something without a language
# model can: by noticing which words and word-pairs appear in the posts he
# wanted and NOT in the ones he did not. Everything that appears in both is
# thrown away, because a word that shows up on either side tells us nothing.
_LESSON_MAX_DOCS = 200      # newest examples per label that build the profile
_LESSON_MIN_DOCS = 2        # below this a label has not said anything yet
_LESSON_MIN_MATCHES = 2     # one shared word is a coincidence, not a signal
_LESSON_SEND_SCORE = 0.34   # ≥ this and the post reads like one he wanted
_LESSON_BLOCK_SCORE = 0.55  # ≤ −this and it reads like one he waved away
_LESSON_MIN_TOKEN = 3       # shorter latin runs are noise («the», «rt», «a»)
_LESSON_STOP = frozenset((
    "the", "and", "for", "you", "your", "our", "with", "from", "this", "that",
    "are", "will", "have", "has", "was", "were", "not", "but", "all", "can",
    "http", "https", "com", "www", "twitter", "status",
    "این", "که", "برای", "است", "های", "شده", "کنید", "هست", "بود", "خود",
))
_LESSON_CACHE_MAX = 4
_HTTP_HOLD_ON_RATE_LIMIT = 900   # only when X refuses to say when it resets
_HTTP_HOLD_ON_AUTH = 1800
_HTTP_HOLD_MIN = 30
_HTTP_HOLD_MAX = 1800
# X's rate-limit window is always a quarter of an hour, per endpoint.
_RATE_WINDOW = 900
_RATE_BUCKET = "UserTweets"      # the one endpoint a sweep spends
_RATE_SAFETY = 0.8               # spend at most this share of a stated budget
_RATE_MIN_BUDGET = 8             # never pace slower than this, whatever happens
_RATE_RESERVE = 2                # stand down with this many calls still left
_RATE_PENALTY_FACTOR = 0.75      # how hard a 429 cuts the budget
_RATE_PENALTY_TTL = 3600         # …and how long the cut lasts
# A pause we chose in order to stay inside the budget, as opposed to one of
# ghost_monitor's error categories. The panel words the two very differently:
# this one is the monitor working correctly, not X failing.
HOLD_BUDGET = "budget"
_MAX_CLASSIFY_ATTEMPTS = 6
# The pending loop gives up on a post after _MAX_CLASSIFY_ATTEMPTS and lets the
# library's verdict stand. The late-answer sweep keeps asking well past that,
# because a two-hour AI outage must not be the same thing as "these posts were
# never really looked at". `ai_retry_hours` is the real bound.
_MAX_AI_RETRIES = 20

_STATE_LOCK = threading.RLock()
_threads = []
_stop = threading.Event()
_ai_error_last = 0.0
_AI_ERROR_GAP = 1800        # at most one "AI is down" message per 30 minutes

# ---------------------------------------------------------------------------
# How long the judge may wait, and when the owner is actually told
# ---------------------------------------------------------------------------
#
# The budget is for the WHOLE answer — the router spends it walking models and
# projects — and 45s was borrowed from a feature a person sits in front of.
# Nobody sits in front of this one: judging runs on its own thread, one post at
# a time, and the sweep that fetches posts is a different thread entirely, so a
# slow answer costs nothing but its own seconds. Measured over 1,015 real
# classifications on 2026-09-03..05: the median answer took 6.9s and the 95th
# percentile 41.7s, i.e. the old budget cut the ladder off exactly where one
# call in twenty still needed it — and every one of those became «هوش مصنوعی
# جواب نداد» in Mohsen's Telegram. Ninety seconds covers the 99th percentile
# with room for two failovers.
_AI_BUDGET_SECONDS = 90

# One failure is not an outage. `_retry_ai` collects the verdict the AI owed,
# the library covers the post meanwhile, and nothing is lost — so a blip is
# genuinely not news. Only a RUN of failures is: 31 of 553 operations failed on
# 2026-09-04, scattered through the day, and each one was allowed to interrupt
# him. Now the message waits for three in a row AND for the outage to have
# lasted long enough to be one.
_AI_ERROR_STREAK = 3
_AI_ERROR_MIN_OUTAGE = 600
_ai_error_streak = 0
_ai_error_first = 0.0
_send_error_last = 0.0
_SEND_ERROR_GAP = 3600
# Failed deliveries before the owner is told the channel itself is the problem.
_SEND_ERROR_AFTER = 3


def configure(**kw):
    CTX.update({k: v for k, v in kw.items() if v is not None})


def _now():
    return float(CTX.get("now", time.time)())


def _now_iso(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else _now(),
                                  timezone.utc).isoformat()


def _log(msg):
    fn = CTX.get("log")
    if callable(fn):
        try:
            fn(_gm.redact(str(msg))[:300])
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def db(timeout=15):
    conn = sqlite3.connect(CTX["db_path"], timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
    return conn


def _add_column(cur, table, column, decl):
    """Add a column to an existing table, once. Safe to re-run."""
    try:
        existing = {r["name"] for r in cur.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return False
    if column in existing:
        return False
    try:
        cur.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))
        return True
    except sqlite3.Error:
        return False


def ensure_schema(conn=None):
    """Create/upgrade every table this module owns. Safe to re-run."""
    own = conn is None
    conn = conn or db()
    try:
        cur = conn.cursor()
        cur.execute("""
        CREATE TABLE IF NOT EXISTS giveaway_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS giveaway_watch (
            handle_key TEXT PRIMARY KEY,
            handle TEXT NOT NULL,
            x_user_id TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            added_at TEXT NOT NULL,
            last_tweet_id TEXT NOT NULL DEFAULT '',
            last_checked_at REAL NOT NULL DEFAULT 0,
            last_ok_at REAL NOT NULL DEFAULT 0,
            next_due_at REAL NOT NULL DEFAULT 0,
            error_streak INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            posts_seen INTEGER NOT NULL DEFAULT 0,
            hits INTEGER NOT NULL DEFAULT 0
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS giveaway_watch_due "
                    "ON giveaway_watch(active, next_due_at)")
        # One row per post ever seen from a watched account. This table IS the
        # no-post-lost guarantee: the row exists before any judgement is made.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS giveaway_posts (
            tweet_id TEXT PRIMARY KEY,
            handle_key TEXT NOT NULL,
            handle TEXT NOT NULL,
            author_name TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            posted_at REAL NOT NULL DEFAULT 0,
            found_at REAL NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending',
            decision TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            confidence REAL NOT NULL DEFAULT 0,
            ai_pending INTEGER NOT NULL DEFAULT 1,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_try_at REAL NOT NULL DEFAULT 0,
            sent INTEGER NOT NULL DEFAULT 0,
            sent_at REAL NOT NULL DEFAULT 0,
            message_id INTEGER,
            delivery_chat_id TEXT NOT NULL DEFAULT '',
            feedback TEXT NOT NULL DEFAULT '',
            delete_state TEXT NOT NULL DEFAULT '',
            delete_attempts INTEGER NOT NULL DEFAULT 0,
            delete_next_at REAL NOT NULL DEFAULT 0,
            delete_error TEXT NOT NULL DEFAULT '',
            deleted_at REAL NOT NULL DEFAULT 0
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS giveaway_posts_work "
                    "ON giveaway_posts(state, next_try_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS giveaway_posts_ai "
                    "ON giveaway_posts(ai_pending, next_try_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS giveaway_posts_sent "
                    "ON giveaway_posts(sent, sent_at)")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS giveaway_keywords (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phrase TEXT NOT NULL UNIQUE,
            display TEXT NOT NULL,
            added_at TEXT NOT NULL,
            hits INTEGER NOT NULL DEFAULT 0,
            builtin INTEGER NOT NULL DEFAULT 0
        )""")
        # What the owner taught. One row per example post; the label is replaced
        # in place, so 👍 then 👎 leaves one honest lesson.
        #
        # `mode` is which brain the lesson belongs to. A 👍 under a post the AI
        # chose teaches the AI; a 👍 under one the library chose teaches the
        # library; a post taught by hand teaches both, because the owner was
        # talking about the post, not about the machinery.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS giveaway_lessons (
            tweet_id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            handle TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT 'both'
        )""")
        # Databases that predate the split. Everything taught before there were
        # two brains was taught to the only one there was, so it belongs to
        # both — dropping it on the floor would throw away every lesson the
        # owner has given so far.
        _add_column(cur, "giveaway_lessons", "mode", "TEXT NOT NULL DEFAULT 'both'")
        # 👎 does not only teach any more, it takes the post back out of the
        # channel. That needs the delivery address it was actually sent to —
        # the channel setting can change afterwards, and deleting from the
        # CURRENT channel would then remove a stranger's message — plus a
        # small retry ledger, because Telegram says 429 and 5xx and neither
        # of those means the post is allowed to stay.
        if _add_column(cur, "giveaway_posts", "delivery_chat_id",
                        "TEXT NOT NULL DEFAULT ''"):
            # Everything already delivered went to the channel that is
            # configured RIGHT NOW — this upgrade is the last moment that is
            # still true. Stamping it here is what lets the delete path refuse
            # to guess later: after this, an address is either recorded or the
            # post is left alone.
            channel = get_setting("channel", "", conn=conn) or ""
            if channel:
                cur.execute("UPDATE giveaway_posts SET delivery_chat_id=? "
                            "WHERE sent=1 AND delivery_chat_id=''", (channel,))
        _add_column(cur, "giveaway_posts", "delete_state", "TEXT NOT NULL DEFAULT ''")
        _add_column(cur, "giveaway_posts", "delete_attempts", "INTEGER NOT NULL DEFAULT 0")
        _add_column(cur, "giveaway_posts", "delete_next_at", "REAL NOT NULL DEFAULT 0")
        _add_column(cur, "giveaway_posts", "delete_error", "TEXT NOT NULL DEFAULT ''")
        _add_column(cur, "giveaway_posts", "deleted_at", "REAL NOT NULL DEFAULT 0")
        cur.execute("CREATE INDEX IF NOT EXISTS giveaway_posts_delete "
                    "ON giveaway_posts(delete_state, delete_next_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS giveaway_lessons_mode "
                    "ON giveaway_lessons(mode, label)")
        conn.commit()
        _seed_library(conn)
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def _seed_library(conn):
    version = get_setting("library_version", "", conn=conn)
    if version == _LIBRARY_VERSION:
        return
    ts = _now_iso()
    for phrase in _BUILTIN_KEYWORDS:
        conn.execute(
            "INSERT INTO giveaway_keywords(phrase, display, added_at, builtin) "
            "VALUES (?,?,?,1) ON CONFLICT(phrase) DO NOTHING",
            (_norm_phrase(phrase), phrase, ts))
    set_setting("library_version", _LIBRARY_VERSION, conn=conn)
    conn.commit()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_setting(key, default=None, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute("SELECT value FROM giveaway_settings WHERE key=?",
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
        conn.execute(
            "INSERT INTO giveaway_settings(key,value) VALUES (?,?) "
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
        return int(float(DEFAULT_SETTINGS[key]))


def _bool_setting(key, conn=None):
    return str(get_setting(key, conn=conn) or "").strip() not in ("", "0", "false")


def _num_setting(key, default, conn=None):
    """For the runtime bookkeeping keys that have no entry in DEFAULT_SETTINGS
    — a missing one is normal, not a misconfiguration."""
    try:
        return float(get_setting(key, default, conn=conn))
    except (TypeError, ValueError):
        return float(default)


# ---------------------------------------------------------------------------
# Per-account proxies
# ---------------------------------------------------------------------------
# Several of his X accounts read from this one server, on one IP, while he also
# uses those same accounts by hand from home. Two things follow from that, and
# only one of them is the one people usually talk about:
#
#   * The accounts are already linked to each other by far stronger signals
#     than an IP — they are his, on his devices, with his phone numbers. A
#     proxy does not unlink them and nothing here pretends it does.
#   * What a shared server IP DOES cost is per-IP throttling shared across all
#     of them, a datacenter address behind several logged-in sessions, and — the
#     one that actually bites — a login pattern that flips between his home
#     country and a datacenter all day, which is what "suspicious login"
#     checks are built to catch.
#
# So a proxy here is bound to ONE account and meant to stay put for months.
# Rotating them is worse than not having them: every new address is a new login
# location, and that is the signal we are trying to stop generating.
_PROXY_SETTING = "account_proxies"


def proxy_map(conn=None):
    """{account label: proxy url}. Never raises — a corrupt value must not stop
    the monitor from reading, only from proxying."""
    raw = get_setting(_PROXY_SETTING, "", conn=conn) or ""
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if v}


def _ghost_proxy():
    """The ghost-ban observer's exit, read through ghost_monitor's OWN handle.

    The two tables live in one file in production, but that is a deployment
    fact rather than a guarantee: handing a giveaway connection to a ghost read
    would make the clash check silently answer "no clash" anywhere they are
    separate. A monitor that is not configured at all is not a clash either,
    hence the swallow.
    """
    try:
        return _gm.observer_proxy()
    except Exception:
        return ""


def _ghost_proxy_ip():
    try:
        return (_gm.observer_proxy_health() or {}).get("ip") or ""
    except Exception:
        return ""


def set_account_proxy(label, url, conn=None, verify=True):
    """Point one account's traffic at one proxy. Empty `url` clears it.

    Returns {"proxy": url, "ip": egress ip}. Raises ValueError with a Persian
    reason if what he typed is unusable, ALREADY BELONGS TO ANOTHER ACCOUNT, or
    does not actually carry traffic. All three are refused here rather than
    accepted and discovered later, because an account whose proxy does not work
    is an account that does not read — and the whole arrangement depends on
    every account having an exit of its own.
    """
    own = conn is None
    conn = conn or db()
    try:
        clean = _gm.parse_proxy(url)
        data = proxy_map(conn=conn)
        label = str(label or "").strip()
        if not label:
            raise ValueError("اکانت مشخص نیست")
        if not clean:
            data.pop(label, None)
            _forget_proxy_health(label, conn=conn)
            set_setting(_PROXY_SETTING, json.dumps(data, ensure_ascii=False),
                        conn=conn)
            conn.commit()
            return {"proxy": "", "ip": ""}
        # One exit per account. Sharing one proxy between two accounts puts
        # them back on a single address, which is the thing this exists to
        # stop — and it would do it invisibly.
        mine = _gm.proxy_identity(clean)
        for other, existing in data.items():
            if other != label and _gm.proxy_identity(existing) == mine:
                raise ValueError(
                    "این پروکسی روی اکانت «%s» است. هر اکانت باید پروکسی "
                    "جدا داشته باشد." % other)
        # The ghost-ban observer is an X account too, and it is on this same
        # server. Letting it share an exit with a «کار» account would put two
        # unrelated identities back on one address — the thing all of this
        # exists to prevent — and it would do it invisibly.
        if mine and _gm.proxy_identity(_ghost_proxy()) == mine:
            raise ValueError("این پروکسی روی اکانت ناظر گوست‌بن است. هر اکانت "
                             "باید پروکسی جدا داشته باشد.")
        ip = ""
        if verify:
            try:
                ip = _gm.proxy_egress_ip(clean)
            except Exception as exc:
                raise ValueError("پروکسی جواب نداد: %s"
                                 % _gm.redact(str(exc))[:110])
            # Two accounts can also collide on the far side of two different
            # proxy hostnames. The egress IP is the thing X actually sees.
            health = proxy_health(conn=conn)
            for other, info in health.items():
                if other != label and info.get("ip") and info["ip"] == ip:
                    raise ValueError(
                        "این پروکسی از همان آی‌پی اکانت «%s» بیرون می‌رود "
                        "(%s)." % (other, ip))
            ghost_ip = _ghost_proxy_ip()
            if ghost_ip and ghost_ip == ip:
                raise ValueError("این پروکسی از همان آی‌پی اکانت ناظر گوست‌بن "
                                 "بیرون می‌رود (%s)." % ip)
        data[label] = clean
        set_setting(_PROXY_SETTING, json.dumps(data, ensure_ascii=False),
                    conn=conn)
        if verify:
            _record_proxy_health(label, ok=True, ip=ip, error="", conn=conn)
        else:
            # UNTESTED, not BROKEN. Recording ok=False here would switch the
            # account off the moment its proxy was saved without a probe, and
            # leave it off until the half-hourly watchdog contradicted it.
            _forget_proxy_health(label, conn=conn)
        conn.commit()
        return {"proxy": clean, "ip": ip}
    finally:
        if own:
            conn.close()


# ── Proxy health ───────────────────────────────────────────────────────────
# An account is only allowed to read while its own proxy is known to work. The
# health map is what `build_observers` consults, so a dead proxy takes exactly
# one account out of service and leaves its neighbours sweeping.
_PROXY_HEALTH_SETTING = "account_proxy_health"
_PROXY_RECHECK = 1800          # how old a verdict may be before it is re-tested


def proxy_health(conn=None):
    raw = get_setting(_PROXY_HEALTH_SETTING, "", conn=conn) or ""
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_proxy_health(label, ok, ip="", error="", conn=None):
    data = proxy_health(conn=conn)
    data[label] = {"ok": bool(ok), "ip": ip, "error": error, "at": _now()}
    set_setting(_PROXY_HEALTH_SETTING, json.dumps(data, ensure_ascii=False),
                conn=conn)


def _forget_proxy_health(label, conn=None):
    data = proxy_health(conn=conn)
    if data.pop(label, None) is not None:
        set_setting(_PROXY_HEALTH_SETTING, json.dumps(data, ensure_ascii=False),
                    conn=conn)


def check_proxies(labels=None, conn=None):
    """Test each account's proxy for real and record the verdict.

    Deliberately does its network work with NO database connection held: each
    probe is up to three HTTP requests with a 12s timeout, and holding SQLite's
    single writer across that would take the whole system read-only.
    """
    own = conn is None
    conn = conn or db()
    try:
        mapping = proxy_map(conn=conn)
    finally:
        if own:
            conn.close()
    if labels is not None:
        mapping = {k: v for k, v in mapping.items() if k in set(labels)}
    results = {}
    for label, url in mapping.items():
        try:
            ip = _gm.proxy_egress_ip(url)
            results[label] = {"ok": True, "ip": ip, "error": ""}
        except Exception as exc:
            results[label] = {"ok": False, "ip": "",
                              "error": _gm.redact(str(exc))[:110]}
    write = db()
    try:
        for label, info in results.items():
            _record_proxy_health(label, ok=info["ok"], ip=info["ip"],
                                 error=info["error"], conn=write)
        write.commit()
    finally:
        write.close()
    return results


def decide_mode(conn=None):
    """Which brain is judging right now. Never returns anything but a MODE."""
    value = str(get_setting("decide_mode", conn=conn) or "").strip().lower()
    return value if value in MODES else MODE_AUTO


def set_decide_mode(value, conn=None):
    """Switch the judging mode by hand. Unknown values fall back to «auto»
    rather than quietly stopping the monitor from deciding anything."""
    mode = str(value or "").strip().lower()
    if mode not in MODES:
        mode = MODE_AUTO
    set_setting("decide_mode", mode, conn=conn)
    return mode


def learn_mode_for(mode=None, conn=None):
    """The lesson set a judging mode reads and writes.

    «auto» and «ai» are the same judge, so they share one set of examples.
    """
    mode = mode or decide_mode(conn=conn)
    return LEARN_LIBRARY if mode == MODE_LIBRARY else LEARN_AI


def settings_snapshot(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        snap = dict(DEFAULT_SETTINGS)
        try:
            for row in conn.execute("SELECT key,value FROM giveaway_settings"):
                snap[row["key"]] = row["value"]
        except sqlite3.Error:
            pass
        return snap
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def _norm_phrase(text):
    """The form both a phrase and a post are compared in.

    Lowercased, invisible marks dropped, ZWNJ folded to a space and whitespace
    collapsed — so the same phrase matches whichever way it was typed.
    """
    body = _ZERO_WIDTH.sub("", str(text or "")).replace(_ZWNJ, " ")
    return re.sub(r"\s+", " ", body).strip().lower()


def normalize_handle(handle):
    return str(handle or "").strip().lstrip("@").strip().lower()


def parse_target(text):
    """Understand every way the owner might name an account.

    Returns {'kind': 'status'|'handle', 'handle': str, 'tweet_id': str} or None.
    A post link wins over a bare handle: the link identifies the author
    authoritatively, and the owner may well have copied it from a retweet.
    """
    body = str(text or "").strip()
    if not body:
        return None
    match = _STATUS_URL_RE.search(body)
    if match:
        return {"kind": "status", "handle": normalize_handle(match.group(1)),
                "tweet_id": match.group(2)}
    match = _BARE_STATUS_RE.search(body)
    if match:
        return {"kind": "status", "handle": "", "tweet_id": match.group(1)}
    match = _PROFILE_URL_RE.search(body)
    if match:
        return {"kind": "handle", "handle": normalize_handle(match.group(1)),
                "tweet_id": ""}
    token = body.split()[0].strip().strip("«».,،:()[]<>")
    if token.isdigit() and len(token) >= 15:
        # A bare snowflake is a post id, not an account id.
        return {"kind": "status", "handle": "", "tweet_id": token}
    handle = normalize_handle(token)
    if _HANDLE_RE.match(handle or ""):
        return {"kind": "handle", "handle": handle, "tweet_id": ""}
    return None


def tweet_url(handle, tweet_id):
    return "https://twitter.com/%s/status/%s" % (handle or "i", tweet_id)


def _tweet_text(result):
    """Full post text, long-form included, with t.co links expanded.

    `legacy.full_text` is truncated for a note tweet, and a giveaway's rules
    routinely live past the cut. The expanded urls matter too — a bare t.co
    tells neither the classifier nor a keyword anything.
    """
    if not isinstance(result, dict):
        return ""
    if result.get("__typename") == "TweetWithVisibilityResults":
        result = result.get("tweet") or {}
    legacy = result.get("legacy") or {}
    note = (((result.get("note_tweet") or {}).get("note_tweet_results") or {})
            .get("result") or {})
    text = str(note.get("text") or legacy.get("full_text") or "")
    urls = ((note.get("entity_set") or {}).get("urls")
            or (legacy.get("entities") or {}).get("urls") or [])
    for item in urls:
        if not isinstance(item, dict):
            continue
        short, expanded = item.get("url"), item.get("expanded_url")
        if short and expanded:
            text = text.replace(short, expanded)
    return text


def _flat_post(result):
    """GraphQL tweet node -> the flat shape this module works with."""
    if not isinstance(result, dict):
        return None
    if result.get("__typename") == "TweetWithVisibilityResults":
        result = result.get("tweet") or {}
    if result.get("__typename") == "TweetTombstone":
        return None
    legacy = result.get("legacy") or {}
    tweet_id = str(result.get("rest_id") or legacy.get("id_str") or "")
    if not tweet_id.isdigit():
        return None
    user = ((result.get("core") or {}).get("user_results") or {}).get("result") or {}
    user_legacy = user.get("legacy") or {}
    text = _tweet_text(result)
    # A RETWEET's own full_text is the useless "RT @who: …" stub, cut at 140
    # characters — the rules of the giveaway are in the retweeted post. An
    # exchange amplifying a partner's giveaway is a normal way for one of these
    # to arrive, so reading the stub would throw the offer away.
    retweet = (legacy.get("retweeted_status_result") or {}).get("result")
    if retweet:
        inner = _tweet_text(retweet)
        if inner:
            rt_user = ((retweet.get("core") or {}).get("user_results")
                       or {}).get("result") or {}
            rt_handle = str((rt_user.get("legacy") or {}).get("screen_name") or "")
            text = "🔁 RT @%s: %s" % (rt_handle, inner) if rt_handle \
                else "🔁 RT: " + inner
        quoted = ((retweet.get("quoted_status_result") or {}).get("result"))
    else:
        quoted = ((result.get("quoted_status_result") or {}).get("result"))
    # A quote-tweet's own text is often just "👀" — the offer is in the quoted
    # post, so it travels with the post as context rather than being lost.
    quoted_text = _tweet_text(quoted) if quoted else ""
    if quoted_text:
        text = (text + "\n\n↪ " + quoted_text).strip()
    return {
        "id": tweet_id,
        "author_id": str(legacy.get("user_id_str") or user.get("rest_id") or ""),
        "handle": str(user_legacy.get("screen_name") or ""),
        "name": str(user_legacy.get("name") or ""),
        "text": text[:_MAX_TEXT_CHARS],
        "lang": str(legacy.get("lang") or ""),
        "created_at": _gm._parse_x_time(legacy.get("created_at")),
        "is_retweet": bool(retweet
                           or str(legacy.get("full_text") or "").startswith("RT @")),
        "is_reply": bool(legacy.get("in_reply_to_status_id_str")),
    }


# ---------------------------------------------------------------------------
# X sessions — SEPARATE accounts from the ghost-ban observer
#
# One cookie jar per X account, each file in the «کار» folder named after the
# account it belongs to. X's Posts allowance is per session, so every jar the
# owner adds raises the ceiling by a whole window's worth of reads; the sweep
# spends them in turn on one thread, which is what keeps a post from ever being
# fetched — or announced — twice.
# ---------------------------------------------------------------------------

def _work_folder_ids(conn):
    """Ids of the folders under `cookies` that hold the per-account jars."""
    try:
        rows = conn.execute(
            "SELECT c.id AS id, c.name AS name FROM file_folders c "
            "JOIN file_folders p ON p.id = c.parent_id "
            "WHERE c.deleted_at IS NULL AND p.deleted_at IS NULL "
            "AND LOWER(p.name) = ?", (COOKIE_FOLDER,)).fetchall()
    except sqlite3.Error:
        return []
    return [r["id"] for r in rows
            if COOKIE_WORK_FOLDER_KEY in (r["name"] or "")]


def cookie_file_rows(conn):
    """Every uploaded jar that is a giveaway session, in a stable order.

    Two places are read, and both stay live at once. The «کار» folder is the
    real home — one file per account, the file name IS the account name. The
    lone legacy `giveaway.txt` sitting directly in `cookies` still counts,
    because a half-finished move must never leave the sweep with no session:
    losing every session is how the monitor goes quiet, and a quiet monitor is
    a lost giveaway.
    """
    folder_ids = _work_folder_ids(conn)
    rows = []
    seen = set()
    if folder_ids:
        marks = ",".join("?" * len(folder_ids))
        try:
            found = conn.execute(
                "SELECT * FROM file_uploads WHERE deleted_at IS NULL "
                "AND folder_id IN (%s) ORDER BY original_name" % marks,
                folder_ids).fetchall()
        except sqlite3.Error:
            found = []
        for row in found:
            if (row["size_bytes"] or 0) > _COOKIE_MAX_BYTES:
                continue
            rows.append(row)
            seen.add(row["id"])
    try:
        legacy = conn.execute(
            "SELECT u.* FROM file_uploads u "
            "JOIN file_folders f ON f.id = u.folder_id "
            "WHERE u.deleted_at IS NULL AND f.deleted_at IS NULL "
            "AND LOWER(f.name) = ? "
            "ORDER BY COALESCE(u.updated_at, u.created_at) DESC",
            (COOKIE_FOLDER,)).fetchall()
    except sqlite3.Error:
        legacy = []
    for row in legacy:
        if row["id"] in seen:
            continue
        if COOKIE_NAME_KEY not in (row["original_name"] or "").lower():
            continue
        if (row["size_bytes"] or 0) > _COOKIE_MAX_BYTES:
            continue
        rows.append(row)
        seen.add(row["id"])
    return rows


def cookie_file_row(conn):
    """The first giveaway jar, for callers that only need to know there is one."""
    rows = cookie_file_rows(conn)
    return rows[0] if rows else None


def account_label(row):
    """The account's name, which is the file's name without its extension."""
    name = (row["original_name"] or "").strip() if row is not None else ""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem or name


def session_status(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        rows = cookie_file_rows(conn)
        error = get_setting("session_error", "", conn=conn)
        if not rows:
            return {"present": False, "name": "", "uploaded_at": "",
                    "count": 0, "accounts": [], "error": error}
        newest = max(rows, key=lambda r: r["updated_at"] or r["created_at"] or "")
        proxies = proxy_map(conn=conn)
        labels = [account_label(r) for r in rows]
        return {"present": True, "name": rows[0]["original_name"],
                "uploaded_at": newest["updated_at"] or newest["created_at"] or "",
                "count": len(rows),
                "accounts": labels,
                # Redacted at the source. These end up in Telegram messages,
                # and the password in a proxy URL is the whole secret.
                "proxies": {lab: _gm.redact_proxy(proxies[lab])
                            for lab in labels if proxies.get(lab)},
                "error": error}
    finally:
        if own:
            conn.close()


def _fingerprint(row):
    if row is None:
        return ""
    return "%s|%s|%s" % (row["stored_name"],
                         row["updated_at"] or row["created_at"] or "",
                         row["size_bytes"] or 0)


def _session_key(x_user_id, auth_token):
    """Identity of the ACCOUNT, not of the file.

    X counts its allowance per account, so renaming a jar or re-exporting it
    must not hand the monitor a second budget it does not really have. The
    numeric user id from `twid` is the account; the auth token stands in when a
    jar was exported without it.
    """
    if x_user_id:
        return "u%s" % x_user_id
    return "t%s" % hashlib.sha1(
        (auth_token or "").encode("utf-8")).hexdigest()[:16]


def _observer_from_row(row, conn):
    """One session from one jar. Returns (observer, error_text)."""
    reader = CTX.get("read_upload")
    if not callable(reader):
        return None, "storage reader unavailable"
    try:
        text = reader(row, _COOKIE_MAX_BYTES)
    except Exception as exc:
        return None, _gm.redact("فایل خوانده نشد: %s" % type(exc).__name__)
    jar = _gm.parse_cookie_file(text)
    token, ct0 = jar.get("auth_token", "").strip(), jar.get("ct0", "").strip()
    if not (token and ct0):
        missing = ", ".join(n for n in ("auth_token", "ct0") if not jar.get(n))
        return None, "%s ندارد — دوباره در حالت لاگین‌شده خروجی بگیر" % missing
    label = account_label(row)
    # ── The gate. No proxy, no session. ────────────────────────────────────
    # This is the rule the whole «کار» design now rests on, and it is stated
    # as a refusal rather than a preference on purpose. These accounts have
    # unrelated emails and phone numbers and are not connected to each other in
    # any way X can see — until they all read from one server, at which point
    # the server IS the connection. So an account with no working exit of its
    # own does not read AT ALL. It is never "temporarily" put back on the
    # server's address, because there is no such thing as a temporary link:
    # one read is enough to record it.
    wanted = proxy_map(conn=conn).get(label, "")
    if not wanted:
        return None, ("پروکسی ندارد — تا وقتی پروکسی اختصاصی نگیرد خاموش "
                      "می‌ماند و اصلاً از آن خوانده نمی‌شود")
    health = proxy_health(conn=conn).get(label) or {}
    if health and not health.get("ok"):
        return None, ("پروکسی‌اش کار نمی‌کند (%s) — این اکانت کنار گذاشته شد"
                      % (health.get("error") or "بی‌جواب"))
    observer = _gm.Observer("gw:%s" % label, auth_token=token, ct0=ct0,
                            kind="authed")
    # The last line of defence. Everything above can be got round by some path
    # nobody thought about; this makes the transport itself refuse.
    observer.requires_proxy = True
    try:
        observer.set_proxy(wanted)
    except ValueError as exc:
        return None, "پروکسی این اکانت نامعتبر است: %s" % exc
    if not observer.proxy:
        # Belt and braces: a session that reached this line without an opener
        # would read from the server's address, and nothing downstream checks.
        return None, "پروکسی این اکانت اعمال نشد"
    twid = urllib.parse.unquote(jar.get("twid", "") or "")
    if twid.startswith("u="):
        observer.x_user_id = twid[2:].strip('"')
    observer.screen_name = label
    observer.label = label
    observer.session_key = _session_key(observer.x_user_id, token)
    # Its own browser, keyed to the ACCOUNT — so it survives a re-export of the
    # cookie jar and a rename of the file. Several accounts on several exit IPs
    # all sending byte-identical headers would have made the IP the only thing
    # that differed, which is a thinner story than not separating them at all.
    observer.adopt_identity(observer.session_key)
    observer.source_fingerprint = _fingerprint(row)
    return observer, ""


def build_observers(conn=None):
    """Every usable giveaway session, plus what was wrong with the rest.

    Returns (observers, problems) where `problems` is a list of
    "<file>: <reason>" — the panel names the file the owner has to fix, which
    is the whole point of naming each jar after its account.
    """
    own = conn is None
    conn = conn or db()
    try:
        rows = cookie_file_rows(conn)
        if not rows:
            set_setting("session_error",
                        "هیچ فایل کوکی‌ای در پوشهٔ «%s» زیر «%s» نیست"
                        % (COOKIE_WORK_FOLDER_KEY, COOKIE_FOLDER), conn=conn)
            conn.commit()
            return [], []
        observers, problems, by_key = [], [], {}
        for row in rows:
            label = account_label(row)
            observer, error = _observer_from_row(row, conn)
            if observer is None:
                problems.append("%s: %s" % (label, error))
                continue
            key = observer.session_key
            if key in by_key:
                # The same X account under two file names is one budget, not
                # two. Spending it twice is exactly how a 429 is earned.
                problems.append("%s: همان اکانت «%s» است و نادیده گرفته شد"
                                % (label, by_key[key]))
                continue
            by_key[key] = label
            observers.append(observer)
        if observers:
            set_setting("session_error", "; ".join(problems), conn=conn)
        else:
            set_setting("session_error",
                        "; ".join(problems) or "هیچ نشست سالمی پیدا نشد",
                        conn=conn)
        set_setting("session_fingerprint",
                    "|".join(o.source_fingerprint for o in observers), conn=conn)
        set_setting("session_count", str(len(observers)), conn=conn)
        # This function's writes end here, always. The caller is free to sleep
        # or to open a second connection next, and either one with our write
        # still pending would pin SQLite's single writer slot and take the
        # whole database read-only for every other thread in the process.
        conn.commit()
        return observers, problems
    finally:
        if own:
            conn.close()


def build_observer(conn=None):
    """The first usable giveaway session, or None. Kept for callers that only
    need *a* session (handle lookups, the «تست نشست» button)."""
    observers, _problems = build_observers(conn=conn)
    return observers[0] if observers else None


class _SessionPool:
    """Rotation and per-account budget across the «کار» cookie jars.

    `ghost_monitor.XAdapter` asks a pool for `.pick()` and `.guest`, so this is
    also the one place that knows an X allowance belongs to a session. Picking
    the session with the most window left is what spreads the sweep evenly;
    picking nothing at all is what keeps it from earning a 429.
    """

    def __init__(self, observers):
        self.observers = list(observers)
        # NO GUEST SESSION. `XAdapter._call` falls back to `pool.guest` for
        # every `guest_ok=True` operation — lookup_user, fetch_tweet — and a
        # guest observer has no proxy, so that fallback was a hole straight
        # through to the server's own IP: logged out, but from the same address
        # that a moment earlier carried a logged-in session. Handing back None
        # turns those calls into a loud "no observer" error instead, which is
        # the correct outcome when no account has a working exit.
        self.guest = None
        self._lock = threading.RLock()
        # session_key -> {"spent": [timestamps], "cooldown_until": ts,
        #                 "penalty_until": ts, "budget": int}
        self._state = {}

    def _slot(self, observer):
        return self._state.setdefault(
            observer.session_key,
            {"spent": [], "cooldown_until": 0.0, "penalty_until": 0.0,
             "budget": 0})

    def _spent_in_window(self, slot, now):
        slot["spent"] = [t for t in slot["spent"] if now - t < _RATE_WINDOW]
        return len(slot["spent"])

    def budget_for(self, observer, ceiling):
        """Calls this session may spend in a window: the owner's dial, cut while
        a 429 penalty is live, and never above what X itself states."""
        slot = self._slot(observer)
        allowed = ceiling
        if slot["penalty_until"] > _now() and slot["budget"]:
            allowed = min(allowed, slot["budget"])
        try:
            stated = int((observer.rate_for(_RATE_BUCKET) or {}).get("limit") or 0)
        except Exception:
            stated = 0
        if stated > 0:
            allowed = min(allowed, int(stated * _RATE_SAFETY))
        return max(_RATE_MIN_BUDGET, int(allowed))

    def headroom(self, observer, ceiling):
        """Calls left in this session's window, floored at zero."""
        now = _now()
        slot = self._slot(observer)
        if slot["cooldown_until"] > now:
            return 0
        left = self.budget_for(observer, ceiling) - self._spent_in_window(slot, now)
        # X reports what is left of the window on every answer, and its count
        # is the real one — ours only knows the calls this process made.
        try:
            seen = observer.rate_for(_RATE_BUCKET) or {}
        except Exception:
            seen = {}
        remaining = seen.get("remaining")
        reset = float(seen.get("reset") or 0)
        if remaining is not None and int(remaining) >= 0 and reset > now:
            left = min(left, int(remaining) - _RATE_RESERVE)
        return max(0, int(left))

    def pick(self, exclude=(), ceiling=None):
        """The session with the most window left, or None when all are spent."""
        with self._lock:
            if ceiling is None:
                ceiling = _int_setting("rate_budget")
            candidates = [(self.headroom(o, ceiling), o)
                          for o in self.observers if o.id not in exclude]
            candidates = [(h, o) for h, o in candidates if h > 0]
            if not candidates:
                return None
            best = max(h for h, _o in candidates)
            # Fewest calls made wins the tie, so the spread stays even instead
            # of one jar carrying the whole sweep until it is empty.
            now = _now()
            return min((o for h, o in candidates if h == best),
                       key=lambda o: (len(self._slot(o)["spent"]),
                                      self._slot(o)["spent"][-1]
                                      if self._slot(o)["spent"] else 0.0,
                                      o.id))

    def note_spend(self, observer):
        with self._lock:
            self._slot(observer)["spent"].append(_now())

    def penalise(self, observer, category, retry_after=0):
        """Park ONE session. The others keep sweeping — a rate limit belongs to
        the account that earned it, and freezing all of them was the old bug."""
        now = _now()
        with self._lock:
            slot = self._slot(observer)
            if category == _gm.E_RATE_LIMIT:
                wait = int(retry_after or 0) or _HTTP_HOLD_ON_RATE_LIMIT
                slot["cooldown_until"] = now + min(max(wait, _HTTP_HOLD_MIN),
                                                   _HTTP_HOLD_MAX)
                slot["budget"] = max(
                    _RATE_MIN_BUDGET,
                    int(self.budget_for(observer, _int_setting("rate_budget"))
                        * _RATE_PENALTY_FACTOR))
                slot["penalty_until"] = now + _RATE_PENALTY_TTL
            elif category == _gm.E_AUTH:
                slot["cooldown_until"] = now + _HTTP_HOLD_ON_AUTH
            else:
                slot["cooldown_until"] = now + 120

    def frozen_until(self):
        """When the earliest session comes back, for standing down exactly that
        long instead of guessing a quarter of an hour."""
        now = _now()
        soonest = 0.0
        for observer in self.observers:
            slot = self._slot(observer)
            if slot["cooldown_until"] > now:
                when = slot["cooldown_until"]
            elif slot["spent"]:
                when = min(slot["spent"]) + _RATE_WINDOW
            else:
                return now
            soonest = when if soonest == 0.0 else min(soonest, when)
        return soonest or now

    def total_budget(self, ceiling=None):
        """Calls per 15-minute window across every live session."""
        if ceiling is None:
            ceiling = _int_setting("rate_budget")
        return sum(self.budget_for(o, ceiling) for o in self.observers) or ceiling

    def snapshot(self):
        now = _now()
        out = []
        for observer in self.observers:
            slot = self._slot(observer)
            out.append({
                "label": getattr(observer, "label", observer.id),
                "spent": self._spent_in_window(slot, now),
                "budget": self.budget_for(observer, _int_setting("rate_budget")),
                "frozen_for": max(0, int(slot["cooldown_until"] - now)),
            })
        return out


_client_lock = threading.RLock()
_client = {"fingerprint": None, "adapter": None, "pool": None}


def get_adapter(conn=None, force=False):
    """Adapter bound to the current set of giveaway sessions, rebuilt whenever
    the jars change. Adding or replacing a file in «کار» takes effect on the
    next sweep, with no restart."""
    own = conn is None
    conn = conn or db()
    try:
        rows = cookie_file_rows(conn)
        fingerprint = "|".join(_fingerprint(r) for r in rows)
        with _client_lock:
            if (not force and _client["adapter"] is not None
                    and _client["fingerprint"] == fingerprint):
                return _client["adapter"]
            # A jar the owner has just replaced is the answer to an auth freeze,
            # so don't make him sit out a pause his re-upload already fixed.
            # Only on a real rotation: a first build after boot has no previous
            # fingerprint and proves nothing.
            if (_client["fingerprint"] is not None
                    and _client["fingerprint"] != fingerprint
                    and hold_state(conn=conn)[1] == _gm.E_AUTH):
                clear_hold(conn=conn)
            observers, _problems = build_observers(conn=conn)
            if not observers:
                _client.update({"fingerprint": None, "adapter": None,
                                "pool": None})
                return None
            pool = _SessionPool(observers)
            # A session that survived the rebuild keeps what it has already
            # spent: X did not forget those calls just because a second file
            # was added next to it.
            old = _client.get("pool")
            if old is not None:
                for observer in observers:
                    if observer.session_key in old._state:
                        pool._state[observer.session_key] = \
                            old._state[observer.session_key]
            adapter = _gm.XAdapter(pool,
                                   settings=_gm.settings_snapshot(conn=conn))
            _client.update({"fingerprint": fingerprint, "adapter": adapter,
                            "pool": pool})
            return adapter
    finally:
        if own:
            conn.close()


def _ensure_user_tweets_qid(adapter, conn=None):
    """Resolve the Posts-tab query id once, from the live web bundle.

    Unlike the ghost-ban operations there is no historical default worth
    shipping: X rotates these ids, so the resolver is the source. An empty id
    would otherwise produce a 404 on every account and look like 200 broken
    accounts instead of one missing string.
    """
    if adapter.settings.get("qid_user_tweets"):
        return True
    observer = adapter.pool.pick()
    # Deliberately WITHOUT our connection: refresh_query_ids only commits the
    # ids it found when it owns the connection, and these must be durable —
    # re-crawling the web bundle costs ~15 seconds.
    changed = _gm.refresh_query_ids(observer, force=True)
    if changed:
        adapter.settings.update(
            {_gm._QID_KEYS[name]: qid for name, qid in changed.items()})
    return bool(adapter.settings.get("qid_user_tweets"))


def fetch_posts(adapter, user_id, count=20, observer=None):
    """The account's own Posts tab, newest first, with full text.

    `observer` is the session this read is charged to. The caller picks it so
    it knows which account's budget was spent and, if X pushes back, which one
    to park — the pool cannot be asked after the fact without guessing.
    """
    variables = {"userId": str(user_id), "count": int(count),
                 "includePromotedContent": False,
                 "withQuickPromoteEligibilityTweetFields": True,
                 "withVoice": True, "withV2Timeline": True}
    data = adapter._call("UserTweets", variables, _gm._TWEET_FEATURES,
                         observer if observer is not None else adapter.pool.pick())
    instructions = _gm._timeline_instructions(
        data, ("user", "result", "timeline_v2", "timeline", "instructions"))
    if instructions is None:
        instructions = _gm._timeline_instructions(
            data, ("user", "result", "timeline", "timeline", "instructions"))
    if instructions is None:
        raise _gm.ObserverError(_gm.E_SCHEMA, "timeline instructions missing")
    posts, seen = [], set()
    for entry in _gm._iter_entries(instructions):
        for node in _gm._entry_tweets(entry):
            post = _flat_post(node)
            if not post or post["id"] in seen:
                continue
            if str(post["author_id"]) != str(user_id):
                # Someone else's post inside a thread module is context.
                continue
            seen.add(post["id"])
            posts.append(post)
    posts.sort(key=lambda p: int(p["id"]), reverse=True)
    return posts


def lookup_account(handle, adapter=None, conn=None):
    """Resolve a handle to {'id','handle','name'}; raises ObserverError."""
    own = conn is None
    conn = conn or db()
    try:
        adapter = adapter or get_adapter(conn=conn)
        if adapter is None:
            raise _gm.ObserverError(_gm.E_OBSERVER_UNCONFIGURED,
                                    "no giveaway session")
        info = adapter.lookup_user(handle, adapter.pool.pick())
        if not info.get("ok"):
            return None
        return {"id": info["id"], "handle": info["screen_name"],
                "name": "", "protected": bool(info.get("protected"))}
    finally:
        if own:
            conn.close()


def lookup_post(tweet_id, adapter=None, conn=None):
    """Resolve a post id to its author and text."""
    own = conn is None
    conn = conn or db()
    try:
        adapter = adapter or get_adapter(conn=conn)
        if adapter is None:
            raise _gm.ObserverError(_gm.E_OBSERVER_UNCONFIGURED,
                                    "no giveaway session")
        data = adapter._call("TweetResultByRestId",
                             {"tweetId": str(tweet_id), "withCommunity": False,
                              "includePromotedContent": False,
                              "withVoice": False},
                             _gm._TWEET_FEATURES, adapter.pool.pick(),
                             guest_ok=True)
        result = (((data or {}).get("data") or {}).get("tweetResult")
                  or {}).get("result")
        return _flat_post(result)
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Watch list
# ---------------------------------------------------------------------------

def watch_count(active_only=True, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        q = "SELECT COUNT(*) AS n FROM giveaway_watch"
        if active_only:
            q += " WHERE active=1"
        return int(conn.execute(q).fetchone()["n"])
    finally:
        if own:
            conn.close()


def watch_list(query="", page=0, per_page=10, conn=None):
    """Paged, searchable watch list. Returns (rows, total, pages)."""
    own = conn is None
    conn = conn or db()
    try:
        needle = _norm_phrase(query).lstrip("@")
        params, where = [], ""
        if needle:
            where = ("WHERE LOWER(handle) LIKE ? OR LOWER(display_name) LIKE ? "
                     "OR x_user_id = ?")
            params = ["%" + needle + "%", "%" + needle + "%", needle]
        total = int(conn.execute(
            "SELECT COUNT(*) AS n FROM giveaway_watch " + where,
            params).fetchone()["n"])
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(int(page), pages - 1))
        rows = conn.execute(
            "SELECT * FROM giveaway_watch " + where +
            " ORDER BY active DESC, LOWER(handle) LIMIT ? OFFSET ?",
            params + [per_page, page * per_page]).fetchall()
        return list(rows), total, pages
    finally:
        if own:
            conn.close()


def get_watch(handle_key, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        return conn.execute("SELECT * FROM giveaway_watch WHERE handle_key=?",
                            (normalize_handle(handle_key),)).fetchone()
    finally:
        if own:
            conn.close()


def add_account(handle, x_user_id="", display_name="", baseline_tweet_id="",
                conn=None):
    """Add or re-activate one account.

    `baseline_tweet_id` is the newest post that already exists when the account
    is added: everything at or below it is history and must never be delivered.
    Without it, adding an account would replay its recent timeline into the
    channel.
    """
    own = conn is None
    conn = conn or db()
    try:
        key = normalize_handle(handle)
        if not _HANDLE_RE.match(key or ""):
            raise ValueError("نام کاربری معتبر نیست.")
        existing = conn.execute(
            "SELECT * FROM giveaway_watch WHERE handle_key=?", (key,)).fetchone()
        now = _now()
        if existing:
            conn.execute(
                "UPDATE giveaway_watch SET active=1, handle=?, "
                "x_user_id=COALESCE(NULLIF(?,''), x_user_id), "
                "display_name=COALESCE(NULLIF(?,''), display_name), "
                "error_streak=0, last_error='', next_due_at=? "
                "WHERE handle_key=?",
                (handle.lstrip("@"), str(x_user_id or ""),
                 str(display_name or ""), now, key))
        else:
            conn.execute(
                "INSERT INTO giveaway_watch(handle_key, handle, x_user_id, "
                "display_name, active, added_at, last_tweet_id, next_due_at) "
                "VALUES (?,?,?,?,1,?,?,?)",
                (key, handle.lstrip("@"), str(x_user_id or ""),
                 str(display_name or ""), _now_iso(now),
                 str(baseline_tweet_id or ""), now))
        conn.commit()
        return conn.execute("SELECT * FROM giveaway_watch WHERE handle_key=?",
                            (key,)).fetchone()
    finally:
        if own:
            conn.close()


def remove_account(handle_key, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        key = normalize_handle(handle_key)
        cur = conn.execute("DELETE FROM giveaway_watch WHERE handle_key=?", (key,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        if own:
            conn.close()


def toggle_account(handle_key, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        key = normalize_handle(handle_key)
        row = conn.execute("SELECT active FROM giveaway_watch WHERE handle_key=?",
                           (key,)).fetchone()
        if row is None:
            return None
        new = 0 if int(row["active"] or 0) else 1
        conn.execute("UPDATE giveaway_watch SET active=?, next_due_at=? "
                     "WHERE handle_key=?", (new, _now(), key))
        conn.commit()
        return bool(new)
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Keyword library
# ---------------------------------------------------------------------------

def library_list(page=0, per_page=12, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        total = int(conn.execute(
            "SELECT COUNT(*) AS n FROM giveaway_keywords").fetchone()["n"])
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(int(page), pages - 1))
        rows = conn.execute(
            "SELECT * FROM giveaway_keywords ORDER BY builtin, LOWER(display) "
            "LIMIT ? OFFSET ?", (per_page, page * per_page)).fetchall()
        return list(rows), total, pages
    finally:
        if own:
            conn.close()


def add_keywords(text, conn=None):
    """Accept one phrase per line (or comma separated). Returns (added, dupes)."""
    own = conn is None
    conn = conn or db()
    try:
        added, dupes = [], []
        ts = _now_iso()
        for raw in re.split(r"[\n,،;؛]+", str(text or "")):
            display = _ZERO_WIDTH.sub("", raw).strip()
            phrase = _norm_phrase(display)
            if not phrase or len(phrase) > 120:
                continue
            exists = conn.execute(
                "SELECT 1 FROM giveaway_keywords WHERE phrase=?",
                (phrase,)).fetchone()
            if exists:
                dupes.append(display)
                continue
            conn.execute(
                "INSERT INTO giveaway_keywords(phrase, display, added_at) "
                "VALUES (?,?,?)", (phrase, display[:120], ts))
            added.append(display)
        conn.commit()
        return added, dupes
    finally:
        if own:
            conn.close()


def remove_keyword(keyword_id, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        cur = conn.execute("DELETE FROM giveaway_keywords WHERE id=?",
                           (int(keyword_id),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        if own:
            conn.close()


def match_keywords(text, conn=None):
    """Every library phrase present in the post. A hit is a guaranteed send."""
    own = conn is None
    conn = conn or db()
    try:
        body = _norm_phrase(text)
        if not body:
            return []
        hits = []
        for row in conn.execute("SELECT id, phrase, display FROM giveaway_keywords"):
            if row["phrase"] and row["phrase"] in body:
                hits.append(row)
        return hits
    finally:
        if own:
            conn.close()


def _bump_keyword_hits(ids, conn):
    for keyword_id in ids:
        conn.execute("UPDATE giveaway_keywords SET hits=hits+1 WHERE id=?",
                     (int(keyword_id),))


# ---------------------------------------------------------------------------
# Smart learning
# ---------------------------------------------------------------------------

def learn(tweet_id, label, handle="", body="", source="feedback",
          mode=LEARN_BOTH, conn=None):
    """Record one example. Re-teaching the same post replaces the old label.

    `mode` is the brain being taught: LEARN_AI, LEARN_LIBRARY, or LEARN_BOTH
    when the owner taught the post by hand and was talking about the post
    rather than about which machinery happened to find it.
    """
    own = conn is None
    conn = conn or db()
    try:
        if label not in ("want", "unwanted"):
            raise ValueError("unknown lesson label")
        if mode not in (LEARN_AI, LEARN_LIBRARY, LEARN_BOTH):
            mode = LEARN_BOTH
        conn.execute(
            "INSERT INTO giveaway_lessons(tweet_id,label,handle,body,source,"
            "created_at,mode) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(tweet_id) DO UPDATE SET label=excluded.label, "
            "body=COALESCE(NULLIF(excluded.body,''), giveaway_lessons.body), "
            "source=excluded.source, created_at=excluded.created_at, "
            # Re-teaching the same post from the other side of the switch means
            # both brains have now heard it — never narrow a lesson.
            "mode=CASE WHEN giveaway_lessons.mode = excluded.mode "
            "THEN excluded.mode ELSE 'both' END",
            (str(tweet_id), label, str(handle or ""),
             str(body or "")[:_MAX_TEXT_CHARS], source, _now_iso(), mode))
        conn.commit()
        _lesson_cache_clear()
        return True
    finally:
        if own:
            conn.close()


def forget_lesson(tweet_id, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        cur = conn.execute("DELETE FROM giveaway_lessons WHERE tweet_id=?",
                           (str(tweet_id),))
        conn.commit()
        _lesson_cache_clear()
        return cur.rowcount > 0
    finally:
        if own:
            conn.close()


def lessons_list(page=0, per_page=6, mode=None, conn=None):
    """One page of examples. `mode` narrows to what a single brain was taught,
    counting the by-hand lessons that belong to both."""
    own = conn is None
    conn = conn or db()
    try:
        where, params = "", []
        if mode in (LEARN_AI, LEARN_LIBRARY):
            where = " WHERE mode IN (?, 'both')"
            params = [mode]
        total = int(conn.execute(
            "SELECT COUNT(*) AS n FROM giveaway_lessons" + where,
            params).fetchone()["n"])
        pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(int(page), pages - 1))
        rows = conn.execute(
            "SELECT * FROM giveaway_lessons" + where +
            " ORDER BY created_at DESC LIMIT ? OFFSET ?",
            params + [per_page, page * per_page]).fetchall()
        return list(rows), total, pages
    finally:
        if own:
            conn.close()


def lesson_counts(conn=None):
    """How much each brain has been taught, and which way."""
    own = conn is None
    conn = conn or db()
    try:
        out = {LEARN_AI: {"want": 0, "unwanted": 0},
               LEARN_LIBRARY: {"want": 0, "unwanted": 0}, "total": 0}
        for row in conn.execute(
                "SELECT mode, label, COUNT(*) AS n FROM giveaway_lessons "
                "GROUP BY mode, label"):
            count = int(row["n"] or 0)
            label = row["label"] if row["label"] in ("want", "unwanted") else None
            if label is None:
                continue
            out["total"] += count
            targets = ((LEARN_AI, LEARN_LIBRARY) if row["mode"] == LEARN_BOTH
                       else (row["mode"],))
            for target in targets:
                if target in out:
                    out[target][label] += count
        return out
    finally:
        if own:
            conn.close()


def _lesson_examples(conn, mode=LEARN_AI):
    """The newest lessons for one brain, balanced between both labels.

    An unbalanced set teaches the wrong thing: fifteen 👎 in a row and the
    classifier starts refusing everything, which is precisely the failure the
    owner is replacing.
    """
    pick = lambda label: conn.execute(
        "SELECT handle, body FROM giveaway_lessons WHERE label=? "
        "AND body != '' AND mode IN (?, 'both') "
        "ORDER BY created_at DESC LIMIT ?",
        (label, mode, _MAX_LESSONS // 2)).fetchall()
    trim = lambda rows: [{"account": r["handle"], "post": r["body"][:600]}
                         for r in rows]
    return trim(pick("want")), trim(pick("unwanted"))


# ---------------------------------------------------------------------------
# What the library learns
#
# The AI is taught by being handed the owner's examples inside its prompt. The
# library has no prompt, so when it is the one judging — either because he
# switched to it or because the AI is down — it has to learn some other way.
#
# It learns the only way a thing without a language model can: it notices which
# words and word-pairs turn up in the posts he kept and NOT in the ones he
# waved away. A feature that appears on both sides is discarded, because it
# separates nothing. That gives every brain its own opinion built from its own
# examples, which is the point — each mode learns what HE liked while THAT mode
# was the one choosing.
#
# The tie-break never changes: when the evidence is thin, send. One extra
# notification costs nothing; a missed giveaway costs real money.
# ---------------------------------------------------------------------------

_lesson_cache = {}


def _lesson_cache_clear():
    with _STATE_LOCK:
        _lesson_cache.clear()


def _lesson_features(text):
    """Words and adjacent word-pairs worth learning from, as a set.

    A set, not a count: a post that shouts «airdrop» nine times is still one
    post saying «airdrop», and letting it count nine times would let a single
    loud example outvote everything else.
    """
    body = _norm_phrase(text)
    if not body:
        return set()
    words = [w for w in re.split(r"\W+", body, flags=re.UNICODE) if w]
    keep = []
    for word in words:
        if word in _LESSON_STOP:
            continue
        # Length is a latin-alphabet idea. «空投» is two characters and means
        # airdrop; throwing it away would make the library blind to exactly the
        # non-English wording these accounts use.
        if len(word) < _LESSON_MIN_TOKEN and word.isascii():
            continue
        if word.isdigit():
            continue
        keep.append(word)
    features = set(keep)
    features.update("%s %s" % pair for pair in zip(keep, keep[1:]))
    return features


def _lesson_profile(mode, conn):
    """Per-feature weights for one brain, in [-1, 1].

    +1 means "in every post he wanted and none he did not"; -1 the reverse.
    Rebuilt whenever the lesson table changes, which is rare — a fingerprint of
    (row count, newest timestamp) is enough to notice, and far cheaper than
    re-reading a few hundred posts on every single judgement.
    """
    stamp_row = conn.execute(
        "SELECT COUNT(*) AS n, MAX(created_at) AS t FROM giveaway_lessons "
        "WHERE mode IN (?, 'both')", (mode,)).fetchone()
    stamp = (int(stamp_row["n"] or 0), str(stamp_row["t"] or ""))
    with _STATE_LOCK:
        cached = _lesson_cache.get(mode)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    docs = {"want": [], "unwanted": []}
    for label in ("want", "unwanted"):
        rows = conn.execute(
            "SELECT body FROM giveaway_lessons WHERE label=? AND body != '' "
            "AND mode IN (?, 'both') ORDER BY created_at DESC LIMIT ?",
            (label, mode, _LESSON_MAX_DOCS)).fetchall()
        for row in rows:
            features = _lesson_features(row["body"])
            if features:
                docs[label].append(features)
    n_want, n_unwanted = len(docs["want"]), len(docs["unwanted"])
    weights = {}
    if n_want or n_unwanted:
        share = {}
        for label, total in (("want", n_want), ("unwanted", n_unwanted)):
            if not total:
                continue
            counts = {}
            for features in docs[label]:
                for feature in features:
                    counts[feature] = counts.get(feature, 0) + 1
            for feature, seen in counts.items():
                slot = share.setdefault(feature, [0.0, 0.0])
                slot[0 if label == "want" else 1] = seen / float(total)
        for feature, (want_share, unwanted_share) in share.items():
            weight = want_share - unwanted_share
            # Anything this faint is one example clearing its throat.
            if abs(weight) >= 0.2:
                weights[feature] = weight
    profile = {"weights": weights, "want_docs": n_want,
               "unwanted_docs": n_unwanted}
    with _STATE_LOCK:
        if len(_lesson_cache) >= _LESSON_CACHE_MAX:
            _lesson_cache.clear()
        _lesson_cache[mode] = (stamp, profile)
    return profile


def lesson_signal(text, mode=LEARN_AI, conn=None):
    """How much one post looks like what this brain was taught.

    Returns {"verdict": "want" | "unwanted" | "", "score", "matched", "why"}.
    An empty verdict means the examples have nothing to say about this post —
    which is not the same as saying no, and callers must not treat it as one.
    """
    own = conn is None
    conn = conn or db()
    try:
        blank = {"verdict": "", "score": 0.0, "matched": [], "why": "",
                 "want_docs": 0, "unwanted_docs": 0}
        if mode not in (LEARN_AI, LEARN_LIBRARY):
            mode = LEARN_AI
        features = _lesson_features(text)
        if not features:
            return blank
        profile = _lesson_profile(mode, conn)
        weights = profile["weights"]
        if not weights:
            return dict(blank, want_docs=profile["want_docs"],
                        unwanted_docs=profile["unwanted_docs"])
        positive = [(weights[f], f) for f in features if weights.get(f, 0) > 0]
        negative = [(-weights[f], f) for f in features if weights.get(f, 0) < 0]
        pos = sum(w for w, _f in positive)
        neg = sum(w for w, _f in negative)
        # The +1 is a deliberate pull toward zero: two or three faint matches
        # must NOT read as certainty. Thin evidence lands near 0, which is
        # "nothing to say" — and nothing to say means the post still gets sent.
        score = (pos - neg) / (pos + neg + 1.0)
        verdict = ""
        matched = []
        if (score >= _LESSON_SEND_SCORE
                and len(positive) >= _LESSON_MIN_MATCHES
                and profile["want_docs"] >= _LESSON_MIN_DOCS):
            verdict = "want"
            matched = [f for _w, f in sorted(positive, reverse=True)[:3]]
        elif (score <= -_LESSON_BLOCK_SCORE
                and len(negative) >= _LESSON_MIN_MATCHES
                and profile["unwanted_docs"] >= _LESSON_MIN_DOCS):
            verdict = "unwanted"
            matched = [f for _w, f in sorted(negative, reverse=True)[:3]]
        return {"verdict": verdict, "score": round(score, 3),
                "matched": matched, "why": "، ".join(matched),
                "want_docs": profile["want_docs"],
                "unwanted_docs": profile["unwanted_docs"]}
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """You screen posts from crypto/tech accounts on X for ONE \
person. Your only job: decide whether this post is an opportunity he can take \
part in RIGHT NOW to win or receive something.

SEND (is_opportunity = true):
- Giveaways, raffles, lucky draws, prize draws, sweepstakes.
- Airdrops, token claims, retro/retroactive drops, points or quest campaigns \
that pay out, testnet reward programmes.
- Contests, trading/competition events with prizes, referral or invite \
contests with rewards.
- Whitelist / free-mint / early-access allocations that anyone may enter.
- Posts asking for like + repost + tag/follow/comment in exchange for a \
chance at a reward.
- A post that merely ANNOUNCES that such an event is open or is about to \
open, with a link to enter.

DO NOT SEND (is_opportunity = false):
- News, market commentary, price talk, charts, "we are up X%".
- Listing announcements, partnerships, roadmaps, AMAs with no prize, hiring \
posts, maintenance notices, product releases, security warnings.
- Results/winner announcements for an event that is already OVER.
- Generic engagement bait with no reward at stake ("gm", "who is bullish?").
- Advertising with no participation and no prize.

Rules:
- Posts arrive in ANY language — Chinese, Japanese, Korean, Portuguese, \
Russian, Turkish, Arabic, Persian, English and others. Judge the MEANING, not \
the language, and never treat a non-English post as unreadable.
- Emoji, hashtags and rules-in-a-thread are normal for this kind of post.
- If you are genuinely torn, set uncertain = true and is_opportunity = true. \
A missed giveaway costs him real money; one extra notification costs nothing. \
Being cautious here means SENDING, not withholding.
- Judge only the post you are given, and be concrete in `reason`.
- `reason` must be a short Persian phrase (max 12 words).

The owner has personally marked example posts as wanted or unwanted. Those \
examples outrank your own instincts when they conflict."""


def _classify_schema():
    return {
        "type": "object",
        "properties": {
            "is_opportunity": {"type": "boolean"},
            "kind": {"type": "string",
                     "enum": ["giveaway", "airdrop", "contest", "whitelist",
                              "quest", "other"]},
            "confidence": {"type": "number"},
            "uncertain": {"type": "boolean"},
            "reason": {"type": "string"},
        },
        "required": ["is_opportunity", "kind", "confidence", "uncertain",
                     "reason"],
    }


def classify_post(post, conn=None):
    """Ask the AI about one post. Returns a verdict dict; raises on failure.

    Raising is deliberate: the caller's fallback to the keyword library is a
    product decision that belongs with the caller, not buried in a swallowed
    exception that silently downgrades every post.
    """
    own = conn is None
    conn = conn or db()
    try:
        ai = CTX.get("ai_json")
        if not callable(ai):
            raise RuntimeError("no AI backend configured")
        want, unwanted = _lesson_examples(conn, mode=LEARN_AI)
        payload = {
            "account": post.get("handle") or "",
            "account_name": post.get("author_name") or post.get("name") or "",
            "language_hint": post.get("lang") or "",
            "post": (post.get("body") or post.get("text") or "")[:_MAX_TEXT_CHARS],
            "owner_marked_wanted": want,
            "owner_marked_unwanted": unwanted,
        }
        data, model = ai(_SYSTEM_PROMPT, payload, _classify_schema(),
                         _AI_BUDGET_SECONDS)
        if not isinstance(data, dict):
            raise ValueError("classifier returned no object")
        try:
            confidence = float(data.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        # A verdict arrived, so whatever run of failures was building is over
        # and the next blip starts counting from scratch.
        _note_ai_ok()
        return {
            "is_opportunity": bool(data.get("is_opportunity")),
            "kind": str(data.get("kind") or "other")[:32],
            "confidence": max(0.0, min(1.0, confidence)),
            "uncertain": bool(data.get("uncertain")),
            "reason": str(data.get("reason") or "")[:200],
            "model": model or "",
        }
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Ingest — the no-post-lost half
# ---------------------------------------------------------------------------

def _record_posts(conn, watch, posts):
    """Store new posts and move the watermark. Nothing is judged here.

    The watermark advances only across posts that are already committed to
    `giveaway_posts`, so a crash between the fetch and the verdict re-delivers
    at worst, never skips.
    """
    key = watch["handle_key"]
    last = watch["last_tweet_id"] or ""
    baseline = int(last) if str(last).isdigit() else 0
    fresh = [p for p in posts if int(p["id"]) > baseline]
    if not fresh:
        return 0, baseline
    now = _now()
    max_age = _int_setting("max_post_age_hours", conn=conn) * 3600
    stored = 0
    highest = baseline
    for post in sorted(fresh, key=lambda p: int(p["id"])):
        exists = conn.execute("SELECT 1 FROM giveaway_posts WHERE tweet_id=?",
                              (post["id"],)).fetchone()
        highest = max(highest, int(post["id"]))
        if exists:
            continue
        # An account with no watermark yet is being seeded: record its recent
        # posts as history so a later edit of the library cannot resurrect
        # them, but never notify.
        too_old = (baseline == 0
                   or (post["created_at"] and max_age
                       and now - post["created_at"] > max_age))
        conn.execute(
            "INSERT INTO giveaway_posts(tweet_id, handle_key, handle, "
            "author_name, body, posted_at, found_at, state, decision, source, "
            "reason, ai_pending, next_try_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (post["id"], key, post["handle"] or watch["handle"],
             post.get("name") or "", post["text"], post["created_at"] or 0, now,
             "decided" if too_old else "pending",
             "skip" if too_old else "",
             "history" if too_old else "",
             "پست قدیمی‌تر از پنجرهٔ اعلان" if too_old else "",
             0 if too_old else 1,
             0 if too_old else now))
        stored += 1
    conn.execute(
        "UPDATE giveaway_watch SET last_tweet_id=?, posts_seen=posts_seen+? "
        "WHERE handle_key=?", (str(highest), stored, key))
    conn.commit()
    return stored, highest


def check_account(watch, adapter, conn=None):
    """Visit one account. Returns (new_posts, error_text)."""
    own = conn is None
    conn = conn or db()
    try:
        now = _now()
        interval = _int_setting("interval_minutes", conn=conn) * 60
        if not watch["x_user_id"]:
            info = lookup_account(watch["handle"], adapter=adapter, conn=conn)
            if not info:
                conn.execute(
                    "UPDATE giveaway_watch SET last_checked_at=?, next_due_at=?, "
                    "error_streak=error_streak+1, last_error=? WHERE handle_key=?",
                    (now, now + interval, "اکانت پیدا نشد", watch["handle_key"]))
                conn.commit()
                return 0, "اکانت پیدا نشد"
            conn.execute("UPDATE giveaway_watch SET x_user_id=?, handle=? "
                         "WHERE handle_key=?",
                         (info["id"], info["handle"], watch["handle_key"]))
            conn.commit()
            watch = get_watch(watch["handle_key"], conn=conn)
        count = _int_setting("fetch_count", conn=conn)
        observer = adapter.pool.pick()
        if observer is None:
            # Every session is spent or parked. Say so without touching the
            # account: it is not the account's fault and its place in the
            # overdue queue must not move.
            return 0, "همهٔ نشست‌ها فعلاً سهمیه ندارند"
        adapter.pool.note_spend(observer)
        try:
            posts = fetch_posts(adapter, watch["x_user_id"], count=count,
                                observer=observer)
        except _gm.ObserverError as exc:
            _note_transport_error(exc, conn=conn, observer=observer,
                                  pool=adapter.pool)
            conn.execute(
                "UPDATE giveaway_watch SET last_checked_at=?, next_due_at=?, "
                "error_streak=error_streak+1, last_error=? WHERE handle_key=?",
                (now, now + interval, _gm.redact(str(exc))[:120],
                 watch["handle_key"]))
            conn.commit()
            return 0, _gm.redact(str(exc))[:120]
        stored, _highest = _record_posts(conn, watch, posts)
        conn.execute(
            "UPDATE giveaway_watch SET last_checked_at=?, last_ok_at=?, "
            "next_due_at=?, error_streak=0, last_error='' WHERE handle_key=?",
            (now, now, now + interval, watch["handle_key"]))
        conn.commit()
        return stored, ""
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Staying inside X's budget
#
# The failure this whole section exists to prevent: X allows a logged-in
# session about 50 Posts-tab reads per 15 minutes. `cycle_gap` used to pace
# only by `interval_minutes`, so 44 accounts on a 10-minute dial asked for 66
# reads a window — over the line. X answered 429, the monitor froze all 44
# accounts for a hard-coded 900s, then resumed at the same illegal pace and
# earned the next 429 immediately. A minute of work, fifteen minutes frozen,
# forever, and the panel could only say «توییتر موقتاً جواب نمی‌دهد».
# ---------------------------------------------------------------------------

def hold_state(conn=None):
    """(until, reason) of the current freeze, or (0, "") when running.

    Persisted rather than held in memory: a restart used to forget an active
    pause and walk straight back into the wall it was waiting out.
    """
    until = _num_setting("hold_until", 0, conn=conn)
    if until <= _now():
        return 0.0, ""
    return until, str(get_setting("hold_reason", "", conn=conn) or "")


def _set_hold(seconds, reason, conn=None):
    """Extend the freeze to at least `seconds` from now. Never shortens it."""
    own = conn is None
    conn = conn or db()
    try:
        until = _now() + max(0.0, float(seconds))
        if until > _num_setting("hold_until", 0, conn=conn):
            set_setting("hold_until", "%.0f" % until, conn=conn)
            set_setting("hold_reason", str(reason or ""), conn=conn)
            conn.commit()
        return until
    finally:
        if own:
            conn.close()


def clear_hold(conn=None):
    """Drop the freeze, for when the thing it was waiting out has been fixed —
    a re-uploaded cookie jar answers an auth pause immediately.

    Deliberately NOT wired to «بررسی فوری»: a rate-limit pause is X's budget
    talking, and pushing through it just earns another one.
    """
    own = conn is None
    conn = conn or db()
    try:
        set_setting("hold_until", "0", conn=conn)
        set_setting("hold_reason", "", conn=conn)
        conn.commit()
    finally:
        if own:
            conn.close()


def current_pool():
    """The live session pool, or None before the first jar is read."""
    with _client_lock:
        return _client.get("pool")


def rate_budget(conn=None):
    """Calls per 15-minute window the WHOLE sweep may spend.

    This is the sum over the live sessions, because X's allowance is per
    session: two jars in «کار» really do buy twice the reads. Before any jar
    has been read the single-session ceiling is the honest answer.
    """
    ceiling = _int_setting("rate_budget", conn=conn)
    pool = current_pool()
    if pool is None:
        return max(_RATE_MIN_BUDGET, int(ceiling))
    return max(_RATE_MIN_BUDGET, int(pool.total_budget(ceiling)))


def rate_guard():
    """Seconds to stand down because every session is out of window.

    With one jar this is the old behaviour. With several it almost never
    fires: a session at its wall is simply not picked, and the sweep carries on
    with the next one. Standing down is the last resort, and it waits exactly
    until the earliest session comes back rather than guessing a quarter hour.
    """
    pool = current_pool()
    if pool is None or not pool.observers:
        return 0.0
    if pool.pick() is not None:
        return 0.0
    wait = pool.frozen_until() - _now()
    # A reset stamp far in the future is a clock skew, not a real wait.
    if wait <= 0 or wait > _RATE_WINDOW + 60:
        return 0.0
    return wait


def _note_transport_error(exc, conn=None, observer=None, pool=None):
    """Park the session X pushed back on, and only that session.

    A rate limit belongs to the SESSION, not to the account that happened to
    hit it: continuing down the list on the same jar would burn the limit again
    200 times and turn a 15-minute pause into a locked account. But it does not
    belong to the OTHER sessions either — freezing all of them was the bug that
    made a 44-account list spend half its life frozen. So the jar that earned
    the push-back sits out X's own reset stamp while its neighbours keep
    sweeping, and the monitor as a whole only stops when nothing is left.
    """
    category = getattr(exc, "category", "")
    retry_after = int(getattr(exc, "retry_after", 0) or 0)
    pool = pool if pool is not None else current_pool()
    if pool is not None and observer is not None:
        pool.penalise(observer, category, retry_after=retry_after)
        label = getattr(observer, "label", observer.id)
        if category == _gm.E_RATE_LIMIT:
            _log("giveaway monitor: «%s» hit X's limit; the other sessions "
                 "carry on" % label)
        elif category == _gm.E_AUTH:
            _log("giveaway monitor: «%s» was refused by X" % label)
            _alert("⚠️ نشست «<code>%s</code>» توسط توییتر رد شد.\n"
                   "فایل کوکی این اکانت را دوباره در پوشهٔ «کار» آپلود کن."
                   % label)
        if pool.pick() is not None:
            # Something is still able to read. No monitor-wide freeze.
            return
    hold = 0
    if category == _gm.E_RATE_LIMIT:
        hold = retry_after if retry_after > 0 else _HTTP_HOLD_ON_RATE_LIMIT
        hold = min(max(hold, _HTTP_HOLD_MIN), _HTTP_HOLD_MAX)
    elif category == _gm.E_AUTH:
        hold = _HTTP_HOLD_ON_AUTH
    if hold:
        _set_hold(hold, category, conn=conn)
        _log("giveaway monitor: every session is out (%s); holding %ds"
             % (category, hold))
        if category == _gm.E_AUTH:
            _alert("⚠️ هیچ نشست سالمی برای مانیتورینگ کار نمانده.\n"
                   "کوکی اکانت‌ها را دوباره در پوشهٔ «کار» زیر "
                   "<code>cookies</code> آپلود کن.")


def _alert(text):
    fn = CTX.get("alert")
    if callable(fn):
        try:
            fn(text)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Decide + deliver — the judging half
# ---------------------------------------------------------------------------

def _decide(conn, row):
    """Judge one stored post. Never raises; always leaves the row consistent.

    Three things get a say, in this order, and the order is the design:

    1. The keyword library. The owner's own phrases are an instruction, and
       nothing downstream may overrule them — not the AI, not what either brain
       has learned. If a phrase sends junk, the answer is to delete the phrase.
    2. What THIS mode has learned to want. Also an override: he taught it by
       marking real posts, which is no less deliberate than typing a phrase.
    3. The judge itself — the AI, or nobody at all in library mode.

    …with one exception, and it is the whole point of MODE_AI: there, 1 and 2
    do not get to speak FIRST. «هوش مصنوعی» is a mode the owner picks in order
    to say "I want the model's judgement on everything", and a library phrase
    firing ahead of it meant he asked for the AI and got a substring match — a
    post the AI never saw. So in that mode the library and the learned signal
    stay behind the AI and speak only when it cannot answer at all. That keeps
    the promise the button makes without giving up the one invariant that
    outranks it: no setting on this panel may cause a post to be LOST.

    A learned dislike is the one signal that only ever WITHHOLDS, and even then
    only from the courtesy send (the AI said "not really, but I am unsure").
    It can never cancel a confident yes. Withholding is the expensive mistake
    here, so it is kept on the shortest possible leash.
    """
    body = row["body"] or ""
    mode = decide_mode(conn=conn)
    brain = learn_mode_for(mode)
    hits = match_keywords(body, conn=conn)
    if hits and mode != MODE_AI:
        return _keyword_send(conn, hits)
    signal = lesson_signal(body, mode=brain, conn=conn)
    if signal["verdict"] == "want" and mode != MODE_AI:
        return {"decision": "send", "source": "learned",
                "reason": "شبیه پست‌هایی است که پسندیدی%s"
                          % ((" — " + signal["why"]) if signal["why"] else ""),
                "model": "", "confidence": 1.0, "ai_pending": 0}
    if mode == MODE_LIBRARY:
        # He asked for the library, so the AI is not called at all — not even
        # later. ai_pending stays 0 so nothing queues up an AI bill he switched
        # off, and the post is simply not an opportunity by the only two
        # measures this mode has.
        return {"decision": "skip", "source": "library",
                "reason": "نه عبارتی از کتابخانه داشت، نه شبیه نمونه‌های پسندیده بود",
                "model": "", "confidence": 0.0, "ai_pending": 0}
    try:
        verdict = classify_post(dict(row), conn=conn)
    except Exception as exc:
        _report_ai_error(exc)
        # The AI is unreachable. THIS is where the library earns its keep, in
        # every mode including «ai»: a phrase the owner typed is the only thing
        # left that can still speak for the post, so an outage costs him
        # nothing. With no hit the post is parked as "not now" while staying
        # eligible for a late verdict.
        if hits:
            return _keyword_send(conn, hits, outage=True)
        return {"decision": "skip", "source": "library",
                "reason": "هوش مصنوعی در دسترس نبود؛ کتابخانه عبارتی پیدا نکرد",
                "model": "", "confidence": 0.0, "ai_pending": 1,
                "retry_in": 300}
    send_uncertain = _bool_setting("send_on_uncertain", conn=conn)
    courtesy = bool(send_uncertain and verdict["uncertain"]
                    and not verdict["is_opportunity"])
    if courtesy and signal["verdict"] == "unwanted":
        # The AI shrugged and the owner has, repeatedly, waved this kind away.
        # That is the one place "show me less of this" is allowed to win.
        return {"decision": "skip", "source": "learned",
                "reason": "مطمئن نبود و شبیه پست‌هایی بود که نپسندیدی%s"
                          % ((" — " + signal["why"]) if signal["why"] else ""),
                "model": verdict["model"], "confidence": verdict["confidence"],
                "ai_pending": 0, "kind": verdict["kind"]}
    send = bool(verdict["is_opportunity"]) or courtesy
    reason = verdict["reason"] or verdict["kind"]
    if courtesy:
        reason = "مطمئن نبود، محض احتیاط فرستادم — " + reason
    return {"decision": "send" if send else "skip", "source": "ai",
            "reason": reason, "model": verdict["model"],
            "confidence": verdict["confidence"], "ai_pending": 0,
            "kind": verdict["kind"]}


def _keyword_send(conn, hits, outage=False):
    """A library phrase decided this post. `outage` only changes the wording,
    so the owner can tell "the library ran ahead" from "the library covered for
    the AI" without opening anything."""
    _bump_keyword_hits([h["id"] for h in hits], conn)
    # Commit before returning. The caller's very next move on a send is a
    # network round-trip to Telegram, and an uncommitted write held across it
    # pins SQLite's single writer slot — which takes the database read-only for
    # the bot, the files app and everything else in this process for as long as
    # Telegram takes to answer.
    conn.commit()
    phrases = "، ".join(h["display"] for h in hits[:3])
    return {"decision": "send", "source": "keyword",
            "reason": (("هوش مصنوعی در دسترس نبود؛ عبارت کتابخانه: " + phrases)
                       if outage else ("عبارت کتابخانه: " + phrases)),
            "model": "", "confidence": 1.0, "ai_pending": 0}


def _note_ai_ok():
    """A verdict arrived. Whatever the run of failures was, it is over."""
    global _ai_error_streak, _ai_error_first
    with _STATE_LOCK:
        _ai_error_streak = 0
        _ai_error_first = 0.0


def _report_ai_error(exc):
    """Tell the owner only when the AI is actually DOWN.

    A single failed classification is invisible by design: the library speaks
    for the post, `_retry_ai` re-asks later, and nothing is lost. Announcing
    each one turned a 3%-of-requests failure rate into several alarms a day
    about a system that was working.
    """
    global _ai_error_last, _ai_error_streak, _ai_error_first
    if not _bool_setting("notify_ai_errors"):
        return
    now = _now()
    with _STATE_LOCK:
        _ai_error_streak += 1
        if not _ai_error_first:
            _ai_error_first = now
        if _ai_error_streak < _AI_ERROR_STREAK:
            return
        if now - _ai_error_first < _AI_ERROR_MIN_OUTAGE:
            return
        if now - _ai_error_last < _AI_ERROR_GAP:
            return
        _ai_error_last = now
        minutes = max(1, int((now - _ai_error_first) // 60))
        streak = _ai_error_streak
    _alert("⚠️ <b>مانیتورینگ کار</b> — هوش مصنوعی جواب نمی‌دهد\n"
           "‏%s بار پیاپی، در %s دقیقهٔ گذشته.\n"
           "آخرین خطا: <code>%s</code>\n"
           "فعلاً کتابخانهٔ عبارت‌ها کار را ادامه می‌دهد و پست‌ها گم نمی‌شوند؛ "
           "هر پست دوباره از هوش مصنوعی پرسیده می‌شود."
           % (_gm._fa(streak), _gm._fa(minutes),
              _gm.redact(type(exc).__name__ + ": " + str(exc))[:200]))


def _report_send_error(exc, attempts):
    """Tell the owner when the CHANNEL is the thing that is broken.

    A post that cannot be delivered is retried forever, which is correct and
    also completely silent — so the one case where nothing arrives and nothing
    is wrong with the watching has to announce itself.
    """
    global _send_error_last
    if attempts < _SEND_ERROR_AFTER:
        return
    now = _now()
    with _STATE_LOCK:
        if now - _send_error_last < _SEND_ERROR_GAP:
            return
        _send_error_last = now
    _alert("⚠️ <b>مانیتورینگ کار</b> — ارسال به کانال انجام نشد\n"
           "کانال: <code>%s</code>\n"
           "خطا: <code>%s</code>\n"
           "مطمئن شو ربات هنوز ادمین کانال است. پست‌ها نگه داشته شده‌اند و به "
           "محض درست شدن کانال فرستاده می‌شوند."
           % (_gm.redact(get_setting("channel") or ""),
              _gm.redact(str(exc))[:160]))


def _deliver(conn, row, outcome):
    """Send one post to the channel. Returns True when it left the building."""
    notify = CTX.get("notify")
    if not callable(notify):
        return False
    payload = {"tweet_id": row["tweet_id"], "handle": row["handle"],
               "author_name": row["author_name"], "body": row["body"],
               "reason": outcome.get("reason", ""),
               "source": outcome.get("source", ""),
               "kind": outcome.get("kind", ""),
               "url": tweet_url(row["handle"], row["tweet_id"])}
    try:
        receipt = notify(payload)
    except Exception as exc:
        _log("giveaway monitor: delivery failed: %s" % type(exc).__name__)
        _report_send_error(exc, int(row["attempts"] or 0) + 1)
        return False
    # The delivery receipt says WHERE it landed, not just that it did. A 👎
    # tomorrow has to delete from that chat even if the channel setting has
    # been pointed somewhere else since.
    if isinstance(receipt, dict):
        message_id = receipt.get("message_id")
        chat_id = receipt.get("chat_id")
    else:
        message_id, chat_id = receipt, None
    conn.execute(
        "UPDATE giveaway_posts SET sent=1, sent_at=?, message_id=?, "
        "delivery_chat_id=? WHERE tweet_id=?",
        (_now(), int(message_id) if message_id else None,
         str(chat_id) if chat_id not in (None, "") else "",
         row["tweet_id"]))
    conn.execute("UPDATE giveaway_watch SET hits=hits+1 WHERE handle_key=?",
                 (row["handle_key"],))
    conn.commit()
    return True


def process_one(conn=None):
    """Judge and deliver the oldest post still waiting. Returns True if it did
    work, so the caller knows whether to keep going or sleep."""
    own = conn is None
    conn = conn or db()
    try:
        now = _now()
        row = conn.execute(
            "SELECT * FROM giveaway_posts WHERE state='pending' "
            "AND next_try_at <= ? ORDER BY posted_at, tweet_id LIMIT 1",
            (now,)).fetchone()
        if row is None:
            return _retry_ai(conn)
        outcome = _decide(conn, row)
        attempts = int(row["attempts"] or 0) + 1
        retry_in = outcome.pop("retry_in", 0)
        sent_ok = False
        if outcome["decision"] == "send":
            sent_ok = _deliver(conn, row, outcome)
            if not sent_ok:
                # Telegram refused. Keep the post pending — a delivery failure
                # must not be recorded as a decision not to deliver.
                conn.execute(
                    "UPDATE giveaway_posts SET attempts=?, next_try_at=? "
                    "WHERE tweet_id=?",
                    (attempts, now + min(600, 30 * attempts), row["tweet_id"]))
                conn.commit()
                return True
        if retry_in and attempts < _MAX_CLASSIFY_ATTEMPTS:
            # Fallback verdict recorded, AI still owed an answer.
            conn.execute(
                "UPDATE giveaway_posts SET decision=?, source=?, reason=?, "
                "model=?, confidence=?, attempts=?, next_try_at=?, "
                "ai_pending=1 WHERE tweet_id=?",
                (outcome["decision"], outcome["source"], outcome["reason"],
                 outcome["model"], outcome["confidence"], attempts,
                 now + retry_in, row["tweet_id"]))
            conn.commit()
            return True
        conn.execute(
            "UPDATE giveaway_posts SET state='decided', decision=?, source=?, "
            "reason=?, model=?, confidence=?, attempts=?, ai_pending=?, "
            "next_try_at=? WHERE tweet_id=?",
            (outcome["decision"], outcome["source"], outcome["reason"],
             outcome["model"], outcome["confidence"], attempts,
             int(outcome.get("ai_pending", 0)),
             now + 900 if outcome.get("ai_pending") else 0, row["tweet_id"]))
        conn.commit()
        return True
    finally:
        if own:
            conn.close()


def _retry_ai(conn):
    """Re-ask the AI about a post the library decided on during an outage.

    Without this, "the AI was down for twenty minutes" and "those posts were
    never really looked at" would be the same thing.
    """
    if decide_mode(conn=conn) == MODE_LIBRARY:
        # He switched the AI off. Debts owed by the AI wait for him to switch
        # it back on rather than being quietly collected behind his back.
        return False
    now = _now()
    window = _int_setting("ai_retry_hours", conn=conn) * 3600
    row = conn.execute(
        "SELECT * FROM giveaway_posts WHERE ai_pending=1 AND state='decided' "
        "AND sent=0 AND next_try_at <= ? AND found_at >= ? "
        "AND attempts < ? ORDER BY posted_at LIMIT 1",
        (now, now - window, _MAX_AI_RETRIES)).fetchone()
    if row is None:
        return False
    attempts = int(row["attempts"] or 0) + 1
    try:
        verdict = classify_post(dict(row), conn=conn)
    except Exception as exc:
        _report_ai_error(exc)
        conn.execute("UPDATE giveaway_posts SET attempts=?, next_try_at=? "
                     "WHERE tweet_id=?",
                     (attempts, now + 600 * attempts, row["tweet_id"]))
        conn.commit()
        return True
    send = bool(verdict["is_opportunity"]) or (
        _bool_setting("send_on_uncertain", conn=conn) and verdict["uncertain"])
    outcome = {"decision": "send" if send else "skip", "source": "ai-late",
               "reason": verdict["reason"], "kind": verdict["kind"]}
    if send:
        _deliver(conn, row, outcome)
    conn.execute(
        "UPDATE giveaway_posts SET decision=?, source=?, reason=?, model=?, "
        "confidence=?, attempts=?, ai_pending=0, next_try_at=0 WHERE tweet_id=?",
        (outcome["decision"], outcome["source"], verdict["reason"],
         verdict["model"], verdict["confidence"], attempts, row["tweet_id"]))
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# 👎 takes the post back out of the channel
# ---------------------------------------------------------------------------
#
# A 👎 used to mean one thing: teach the classifier not to send this KIND of
# post again. It left the post itself sitting in the channel, so the channel
# slowly filled with exactly the things he had already said no to. Now it
# means both — learn, and remove the message that provoked it.
#
# Deleting is not a side effect of the tap, it is a job with a record:
#   delete_state ''        never asked for
#                'pending' asked for, not gone yet
#                'done'    gone (or already gone — same thing)
#                'failed'  Telegram will never allow it; he has been told why
# Retries are spaced out because 429 and 5xx are Telegram being busy, and
# "busy" is not permission for the post to stay.

_DELETE_BACKOFF = (30, 120, 600, 3600)

#: Telegram's way of saying "there is nothing there any more". A 👎 on a post
#: he already deleted by hand must land as success, not as a permanent error.
_DELETE_GONE = ("message to delete not found", "message_id_invalid",
                "message identifier is not specified")

#: No amount of waiting fixes these — the bot is not an admin any more, or the
#: message is past what Telegram lets anyone delete.
_DELETE_FOREVER = ("not enough rights", "message can't be deleted",
                    "chat_admin_required", "bot is not a member",
                    "chat not found")


def _delete_verdict(resp):
    """('done'|'retry'|'failed', detail) from one deleteMessage answer."""
    resp = resp or {}
    if resp.get("ok"):
        return "done", ""
    detail = str(resp.get("description") or "")[:200]
    low = detail.lower()
    if any(marker in low for marker in _DELETE_GONE):
        return "done", detail          # already gone is the goal, not a failure
    if resp.get("_network"):
        return "retry", detail
    params = resp.get("parameters") or {}
    if params.get("retry_after") or "too many requests" in low:
        return "retry", detail
    if any(marker in low for marker in _DELETE_FOREVER):
        return "failed", detail
    if re.search(r"\bHTTP 5\d\d\b", detail):
        return "retry", detail
    return "failed", detail


def _delete_retry_after(resp, attempts):
    params = (resp or {}).get("parameters") or {}
    try:
        asked = float(params.get("retry_after") or 0)
    except (TypeError, ValueError):
        asked = 0
    step = _DELETE_BACKOFF[min(attempts, len(_DELETE_BACKOFF) - 1)]
    return max(asked, step)


def delete_delivered_post(row, conn):
    """Try once to remove one delivered post from the channel it went to.

    Returns the new delete_state. Idempotent: a post already marked 'done',
    never delivered, or with no address to delete from resolves immediately
    instead of retrying forever.
    """
    tweet_id = str(row["tweet_id"])
    if str(row["delete_state"] or "") == "done":
        return "done"
    # The address is the one recorded AT DELIVERY, never today's setting: he
    # can point «کار» at a different channel, and message id 4242 over there
    # belongs to somebody else entirely.
    chat_id = str(row["delivery_chat_id"] or "")
    message_id = row["message_id"]
    if not (chat_id and message_id):
        # Never delivered, or delivered so long ago that no address was ever
        # recorded. There is nothing safe to take back; say so and stop.
        conn.execute("UPDATE giveaway_posts SET delete_state='failed', "
                     "delete_error=? WHERE tweet_id=?",
                     ("no delivery address recorded", tweet_id))
        conn.commit()
        return "failed"
    fn = CTX.get("delete_message")
    if not callable(fn):
        return str(row["delete_state"] or "")
    try:
        resp = fn(chat_id, int(message_id))
    except Exception as exc:
        resp = {"ok": False, "_network": True,
                "description": "%s: %s" % (type(exc).__name__, exc)}
    state, detail = _delete_verdict(resp)
    attempts = int(row["delete_attempts"] or 0) + 1
    if state == "retry":
        if attempts > len(_DELETE_BACKOFF):
            state = "failed"
        else:
            conn.execute(
                "UPDATE giveaway_posts SET delete_state='pending', "
                "delete_attempts=?, delete_next_at=?, delete_error=? "
                "WHERE tweet_id=?",
                (attempts, _now() + _delete_retry_after(resp, attempts - 1),
                 detail, tweet_id))
            conn.commit()
            return "pending"
    if state == "done":
        conn.execute("UPDATE giveaway_posts SET delete_state='done', "
                     "delete_attempts=?, delete_next_at=0, delete_error='', "
                     "deleted_at=? WHERE tweet_id=?",
                     (attempts, _now(), tweet_id))
        conn.commit()
        return "done"
    conn.execute("UPDATE giveaway_posts SET delete_state='failed', "
                 "delete_attempts=?, delete_next_at=0, delete_error=? "
                 "WHERE tweet_id=?", (attempts, detail, tweet_id))
    conn.commit()
    _report_delete_failure(tweet_id, detail)
    return "failed"


_delete_error_last = 0.0
_DELETE_ERROR_GAP = 3600


def _report_delete_failure(tweet_id, detail):
    """Tell him once an hour, not once per post: a channel the bot can no
    longer delete from fails for EVERY 👎, and forty identical alerts is how
    a real problem gets muted."""
    global _delete_error_last
    now = _now()
    with _STATE_LOCK:
        if now - _delete_error_last < _DELETE_ERROR_GAP:
            return
        _delete_error_last = now
    _alert("⚠️ <b>مانیتورینگ کار</b> — پست دیس‌لایک‌شده از کانال حذف نشد\n"
           "پست: <code>%s</code>\n"
           "خطا: <code>%s</code>\n"
           "درس منفی ثبت شد، ولی حذف انجام نشد. مطمئن شو ربات هنوز ادمین "
           "کانال است و اجازهٔ حذف پیام دارد."
           % (_gm.redact(str(tweet_id)), _gm.redact(str(detail))[:160]))


def request_delete(tweet_id, conn=None):
    """Mark one delivered post for removal and try it right now.

    Returns the delete_state, so the caller can tell him what happened in the
    same callback answer instead of leaving him guessing.
    """
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute("SELECT * FROM giveaway_posts WHERE tweet_id=?",
                           (str(tweet_id),)).fetchone()
        if row is None:
            return None
        if str(row["delete_state"] or "") == "done":
            return "done"
        conn.execute("UPDATE giveaway_posts SET delete_state='pending', "
                     "delete_next_at=0 WHERE tweet_id=?", (str(tweet_id),))
        conn.commit()
        row = conn.execute("SELECT * FROM giveaway_posts WHERE tweet_id=?",
                           (str(tweet_id),)).fetchone()
        return delete_delivered_post(row, conn)
    finally:
        if own:
            conn.close()


def process_due_deletes(conn=None, limit=10):
    """Retry every delete whose backoff has expired. Returns how many it took
    on."""
    own = conn is None
    conn = conn or db()
    try:
        rows = conn.execute(
            "SELECT * FROM giveaway_posts WHERE delete_state='pending' "
            "AND delete_next_at <= ? ORDER BY delete_next_at LIMIT ?",
            (_now(), int(limit))).fetchall()
        for row in rows:
            delete_delivered_post(row, conn)
        return len(rows)
    finally:
        if own:
            conn.close()


_FEEDBACK_BRAIN = {"keyword": LEARN_LIBRARY, "library": LEARN_LIBRARY,
                   "learned": None,  # resolved from the mode that was running
                   "ai": LEARN_AI, "ai-late": LEARN_AI}


def record_feedback(tweet_id, positive, conn=None):
    """👍/👎 under a delivered post. Silence teaches nothing, by design.

    The lesson goes to whichever brain actually chose the post, so each one
    learns from its OWN calls. A 👎 on something the AI picked must not make the
    library timid about a post it would have been right to send, and the other
    way round.
    """
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute("SELECT * FROM giveaway_posts WHERE tweet_id=?",
                           (str(tweet_id),)).fetchone()
        if row is None:
            return None
        label = "want" if positive else "unwanted"
        source = str(row["source"] or "")
        brain = _FEEDBACK_BRAIN.get(source, LEARN_BOTH)
        if brain is None:
            # A post the learned signal itself sent: it belongs to whichever
            # brain owns that signal, which is the mode running right now.
            brain = learn_mode_for(conn=conn)
        conn.execute("UPDATE giveaway_posts SET feedback=? WHERE tweet_id=?",
                     ("up" if positive else "down", str(tweet_id)))
        conn.commit()
        learn(str(tweet_id), label, handle=row["handle"], body=row["body"],
              source="feedback", mode=brain, conn=conn)
        out = dict(row)
        out["learn_mode"] = brain
        # A 👎 on a keyword send is not the library being wrong, it is a PHRASE
        # being wrong — and nothing the classifier learns can hold back a
        # library hit. Hand the caller the phrases so it can offer to remove
        # the one that did it, which is the only thing that actually stops it.
        out["keyword_hits"] = (
            [dict(h) for h in match_keywords(row["body"] or "", conn=conn)]
            if (not positive and source == "keyword") else [])
        return out
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def cycle_gap(conn=None):
    """Seconds between two X calls: slow enough for the list AND for X.

    Two independent pacings, and the slower one wins.

    Spreading the list across `interval_minutes` is the owner's wish: 200
    accounts across 10 minutes is one call every 3 seconds, ten accounts across
    the same window is one every minute — no burst either way.

    Staying inside X's per-window budget is not negotiable. Past ~45 accounts
    on a 10-minute dial one session asks for more reads than X allows, and
    honouring it earns a 429 that stops *everything* for a quarter of an hour.
    A sweep that takes 15 minutes instead of 10 is strictly better than one
    that takes 10 minutes and then sits frozen for 15.

    The budget here is the sum across every jar in «کار», so the honest way to
    make the sweep faster is to add an account, not to turn the dial down.
    """
    own = conn is None
    conn = conn or db()
    try:
        active = watch_count(active_only=True, conn=conn)
        interval = _int_setting("interval_minutes", conn=conn) * 60
        floor = _int_setting("min_gap_seconds", conn=conn)
        budget = _RATE_WINDOW / float(rate_budget(conn=conn))
        if active <= 0:
            return max(floor, 5)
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
            "SELECT * FROM giveaway_watch WHERE active=1 AND next_due_at <= ? "
            "ORDER BY next_due_at LIMIT 1", (now,)).fetchone()
        if row is None:
            return None
        # Lease it immediately so a second worker (or a manual scan running at
        # the same time) cannot pick the same account.
        conn.execute("UPDATE giveaway_watch SET next_due_at=? WHERE handle_key=?",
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
        now = _now()
        if handle_keys:
            keys = [normalize_handle(k) for k in handle_keys]
            marks = ",".join("?" * len(keys))
            cur = conn.execute(
                "UPDATE giveaway_watch SET next_due_at=? WHERE handle_key IN (%s)"
                % marks, [now] + keys)
        else:
            cur = conn.execute(
                "UPDATE giveaway_watch SET next_due_at=? WHERE active=1", (now,))
        conn.commit()
        return cur.rowcount
    finally:
        if own:
            conn.close()


def _fetch_loop():
    """X calls only. Judging lives on the other thread so a slow AI answer can
    never stretch the 10-minute sweep."""
    while not _stop.is_set():
        try:
            if not _bool_setting("enabled"):
                _stop.wait(15)
                continue
            hold, _reason = hold_state()
            if hold:
                _stop.wait(min(30, max(1, hold - _now())))
                continue
            # Whatever this pass decides, the wait happens AFTER the connection
            # is closed. SQLite has one writer slot for the whole file, and a
            # thread that dozes off still holding it takes the database
            # read-only for the bot, the files app and everything else in this
            # process — which is exactly how a missing cookie file once brought
            # the entire system down.
            gap = 0.0
            conn = db()
            try:
                adapter = get_adapter(conn=conn)
                if adapter is None:
                    gap = 60
                elif not _ensure_user_tweets_qid(adapter, conn=conn):
                    _log("giveaway monitor: UserTweets query id unresolved")
                    gap = 300
                else:
                    # Before claiming an account, not after: standing down with
                    # the account still unleased keeps its place in the overdue
                    # queue.
                    pause = rate_guard()
                    if pause:
                        _set_hold(pause, HOLD_BUDGET, conn=conn)
                        _log("giveaway monitor: every session is out of window; "
                             "standing down %ds" % int(pause))
                    else:
                        watch = claim_due(conn=conn)
                        if watch is None:
                            gap = 2
                        else:
                            gap = cycle_gap(conn=conn)
                            check_account(watch, adapter, conn=conn)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            if gap:
                _stop.wait(gap)
        except Exception as exc:
            _log("giveaway monitor: fetch loop error %s" % type(exc).__name__)
            _stop.wait(10)


def _judge_loop():
    while not _stop.is_set():
        try:
            if not _bool_setting("enabled"):
                _stop.wait(15)
                continue
            conn = db()
            try:
                did_work = process_one(conn=conn)
            finally:
                conn.close()
            _stop.wait(0.5 if did_work else 5)
        except Exception as exc:
            _log("giveaway monitor: judge loop error %s" % type(exc).__name__)
            _stop.wait(10)


HOLD_NO_PROXY = "no_proxy"


def _proxy_loop():
    """Keep testing every proxy, and stop the monitor if they all go.

    Waiting for a sweep to fail is not good enough. A dying proxy shows up as
    a network error that looks exactly like X being slow, and the account would
    keep being retried for as long as that lasted. Testing the exits directly
    means a dead one is a KNOWN dead one within half an hour, its account is
    set aside, and — the part that matters — if nothing is left with a working
    exit, «کار» stops rather than looking for another way out.
    """
    first = True
    while not _stop.is_set():
        # A short first pass so a restart does not run for half an hour on
        # verdicts recorded before whatever caused the restart.
        if _stop.wait(60 if first else _PROXY_RECHECK):
            return
        first = False
        try:
            if not _bool_setting("enabled"):
                continue
            results = check_proxies()
            if not results:
                continue
            alive = [lab for lab, info in results.items() if info["ok"]]
            dead = [lab for lab, info in results.items() if not info["ok"]]
            if dead:
                _log("giveaway monitor: proxy down for %s" % ", ".join(dead))
            # Rebuild the pool so a newly dead account stops being handed work
            # and a newly recovered one starts again, without waiting for a
            # cookie upload or a restart.
            get_adapter(force=True)
            if alive:
                if _hold_reason_is(HOLD_NO_PROXY):
                    clear_hold()
                    _alert("🟢 <b>مانیتورینگ کار</b> — پروکسی‌ها برگشتند\n"
                           "%d اکانت دوباره فعال شد و کار ادامه دارد."
                           % len(alive))
                continue
            # Nothing left with a way out. This is the one failure where doing
            # nothing is the correct behaviour: the alternative is reading X
            # from the server's own address, which is what all of this exists
            # to prevent.
            if not _hold_reason_is(HOLD_NO_PROXY):
                _alert("🔴 <b>مانیتورینگ کار متوقف شد</b>\n"
                       "هیچ‌کدام از پروکسی‌ها جواب نمی‌دهند، و بدون پروکسی از "
                       "آی‌پی خود سرور به توییتر وصل نمی‌شویم.\n"
                       "اکانت‌های خاموش: <code>%s</code>\n"
                       "به‌محض اینکه یک پروکسی برگردد، خودش ادامه می‌دهد."
                       % _gm.redact(", ".join(dead))[:200])
            _set_hold(_PROXY_RECHECK + 60, HOLD_NO_PROXY)
        except Exception as exc:
            _log("giveaway monitor: proxy loop error %s" % type(exc).__name__)


def _hold_reason_is(reason):
    hold, held_reason = hold_state()
    return bool(hold) and held_reason == reason


def _prune_loop():
    while not _stop.is_set():
        if _stop.wait(6 * 3600):
            return
        try:
            days = _int_setting("posts_retention_days")
            conn = db()
            try:
                conn.execute(
                    "DELETE FROM giveaway_posts WHERE state='decided' "
                    "AND sent=0 AND ai_pending=0 AND found_at < ?",
                    (_now() - days * 86400,))
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass


def _delete_loop():
    """Keep retrying the deletes Telegram was too busy to do. Short interval:
    a post he has already thumbed down should not sit in the channel for the
    six hours the prune loop sleeps."""
    while not _stop.is_set():
        if _stop.wait(60):
            return
        try:
            process_due_deletes()
        except Exception:
            pass


def start(**kw):
    configure(**kw)
    if not CTX.get("db_path"):
        raise RuntimeError("giveaway monitor needs db_path")
    ensure_schema()
    _stop.clear()
    with _STATE_LOCK:
        if _threads:
            return False
        for target, name in ((_fetch_loop, "giveaway-fetch"),
                             (_judge_loop, "giveaway-judge"),
                             (_proxy_loop, "giveaway-proxy"),
                             (_delete_loop, "giveaway-delete"),
                             (_prune_loop, "giveaway-prune")):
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
        now = _now()
        day_ago = now - 86400
        row = lambda q, p=(): conn.execute(q, p).fetchone()
        total = int(row("SELECT COUNT(*) AS n FROM giveaway_watch")["n"])
        active = int(row("SELECT COUNT(*) AS n FROM giveaway_watch "
                         "WHERE active=1")["n"])
        pending = int(row("SELECT COUNT(*) AS n FROM giveaway_posts "
                          "WHERE state='pending'")["n"])
        seen_today = int(row("SELECT COUNT(*) AS n FROM giveaway_posts "
                             "WHERE found_at >= ?", (day_ago,))["n"])
        sent_today = int(row("SELECT COUNT(*) AS n FROM giveaway_posts "
                             "WHERE sent=1 AND sent_at >= ?", (day_ago,))["n"])
        sent_total = int(row("SELECT COUNT(*) AS n FROM giveaway_posts "
                             "WHERE sent=1")["n"])
        keywords = int(row("SELECT COUNT(*) AS n FROM giveaway_keywords")["n"])
        lessons = int(row("SELECT COUNT(*) AS n FROM giveaway_lessons")["n"])
        mode = decide_mode(conn=conn)
        by_brain = lesson_counts(conn=conn)
        errors = int(row("SELECT COUNT(*) AS n FROM giveaway_watch "
                         "WHERE active=1 AND error_streak > 0")["n"])
        last_ok = row("SELECT MAX(last_ok_at) AS t FROM giveaway_watch")["t"] or 0
        hold, hold_reason = hold_state(conn=conn)
        gap = cycle_gap(conn=conn)
        pool = current_pool()
        sessions = pool.snapshot() if pool is not None else []
        left = sum(max(0, s["budget"] - s["spent"]) for s in sessions)
        return {"total": total, "active": active, "pending": pending,
                "seen_today": seen_today, "sent_today": sent_today,
                "sent_total": sent_total, "keywords": keywords,
                "lessons": lessons, "errors": errors,
                "last_ok_at": float(last_ok or 0),
                "hold_until": hold, "hold_reason": hold_reason,
                "enabled": _bool_setting("enabled", conn=conn),
                "interval": _int_setting("interval_minutes", conn=conn),
                "gap": gap,
                # What one full pass really costs once X's budget is respected;
                # it can be longer than `interval` and that is not a fault.
                "sweep": gap * max(1, active),
                "budget": rate_budget(conn=conn),
                "budget_left": left if sessions else -1,
                "sessions": sessions,
                "channel": get_setting("channel", conn=conn),
                "mode": mode,
                "brain": learn_mode_for(mode),
                "lessons_by_brain": by_brain,
                "session": session_status(conn=conn)}
    finally:
        if own:
            conn.close()


def recent_sent(limit=8, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        return list(conn.execute(
            "SELECT * FROM giveaway_posts WHERE sent=1 "
            "ORDER BY sent_at DESC LIMIT ?", (int(limit),)))
    finally:
        if own:
            conn.close()
