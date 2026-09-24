"""Ghost Ban / thread-visibility monitoring for the X (Twitter) accounts that
live in the Accounts System.

Why this module exists
----------------------
A "Ghost Ban" (a.k.a. thread ban) is a *visibility* condition: the account can
still post, and the author still sees their own reply, but a neutral observer
looking at the parent conversation cannot find it. The only way to measure that
honestly is to look with somebody else's eyes — never the monitored account's.

Design notes that are easy to get wrong, so they are stated up front:

* The classifier is DETERMINISTIC. No LLM is involved at runtime. A ghost ban is
  an observation, not an opinion.
* A transport failure is never a health result. `network error != healthy`,
  `empty payload != healthy`, `no eligible replies != healthy`. Every path that
  cannot gather evidence lands on UNTESTABLE or MONITOR_ERROR.
* One anomaly is never a confirmed ghost ban. A strong signal opens a CONFIRMING
  state and schedules an independent second pass.
* Observer secrets never reach the database, the logs, Telegram, exceptions or
  test fixtures. `redact()` is the single choke point and every stored string
  goes through it.

Live capability audit (run against this VPS, read-only, 2026-08-03)
------------------------------------------------------------------
Logged-out ("guest token") access still works for single-object lookups:

    UserByScreenName        200   -> profile lookup, protected/suspended flags
    TweetResultByRestId     200   -> direct reply visibility
    cdn.syndication.twimg   200   -> independent second transport for the above

Everything conversation-shaped is closed to guests:

    TweetDetail             404   (5 historical query ids tried)
    UserTweetsAndReplies    404
    /2/timeline/conversation 404
    syndication timeline    429   (IP rate limit, immediate)

Therefore reply DISCOVERY and MAIN-THREAD visibility require an authenticated
neutral-observer session. Until one is configured the monitor reports
CONFIG_REQUIRED / MONITOR_ERROR — it does not guess.

Configuration
-------------
Set one env var (never entered through Telegram, so no secret ever lands in a
chat log):

    X_OBSERVER_SESSIONS=[{"id":"obs1","auth_token":"...","ct0":"..."}]

The observer must NOT be one of the monitored accounts; that is enforced at
runtime and such an observer is disabled with reason
`observer_is_monitored_account`.

The module is deliberately free of Telegram/app imports: it is handed its
dependencies through `configure()` so it can be exercised offline.
"""

import hashlib
import json
import os
import queue  # noqa: F401  (kept for parity with the bot's threading style)
import random
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# X's own published ranking and visibility code, as this app models it. Pure
# stdlib and no I/O, so importing it here keeps this module's "no network at
# import" promise. It is what turns «دیده نشد» into a named rule.
import x_algorithm as _xalg

PARSER_VERSION = "gm-1"
#: Bumped when the classifier's OUTPUT changes shape, which it now has: every
#: check carries the visibility-filtering family that best explains it.
CLASSIFIER_VERSION = "gc-2"

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Persistent per-account states.
S_UNINITIALIZED = "UNINITIALIZED"
S_HEALTHY = "HEALTHY"
S_SUSPECTED = "SUSPECTED"
S_CONFIRMING = "CONFIRMING"
S_GHOST_BANNED = "GHOST_BANNED"
S_RECOVERY_PENDING = "RECOVERY_PENDING"
S_UNTESTABLE = "UNTESTABLE"
S_MONITOR_ERROR = "MONITOR_ERROR"

ALL_STATES = (S_UNINITIALIZED, S_HEALTHY, S_SUSPECTED, S_CONFIRMING,
              S_GHOST_BANNED, S_RECOVERY_PENDING, S_UNTESTABLE, S_MONITOR_ERROR)

# Per-reply verdicts.
R_VISIBLE_MAIN = "VISIBLE_MAIN"
R_VISIBLE_SHOW_MORE = "VISIBLE_SHOW_MORE"
R_MISSING_FROM_CONVERSATION = "MISSING_FROM_CONVERSATION"
R_DIRECT_NOT_VISIBLE = "DIRECT_NOT_VISIBLE"
R_INELIGIBLE = "INELIGIBLE"
R_UNKNOWN_ERROR = "UNKNOWN_ERROR"
# Absent from a conversation X itself only shows a sliver of. Measured on live
# threads: a 1085-reply thread exposes 9 replies to any observer (0.8%), a
# 644-reply one exposes 64 (10%). In those threads a healthy account is missing
# too, so absence carries no information and must not be counted as evidence.
R_UNPROVEN_CROWDED = "UNPROVEN_CROWDED"

# Risk levels for the EARLY-WARNING layer. This is not a verdict and never
# overrides one: an account is سالم or گوست‌بن, and independently of that it may
# be trending the wrong way. RISK_WARN is what surfaces as «⚠️ هشدار».
RISK_NONE = "none"
RISK_WATCH = "watch"
RISK_WARN = "warning"
ALL_RISK_LEVELS = (RISK_NONE, RISK_WATCH, RISK_WARN)

# Signal ids, so a stored reason can be re-rendered or re-weighted later.
K_DEBOOST = "deboost"
K_ABSENCE = "absence_trend"
K_MISSING = "missing_ratio"
K_VIEWS = "views_drop"
K_ENGAGEMENT = "engagement_drop"

# How much each signal contributes to the risk score, against warn_score=2.0.
#
# Deboosting and a rising absence probability each directly precede the ban
# verdict, so either alone warns. A single reach signal has innocent
# explanations (a quiet day, time decay, one dull reply), so alone it is only a
# watch — but views AND engagement collapsing together reach the threshold,
# because "ویوی کامنت داره کم می‌شه" was named as a must-warn condition and
# both dropping at once is no longer a coincidence.
RISK_WEIGHTS = {
    K_DEBOOST: 2.0,
    K_ABSENCE: 2.0,
    K_MISSING: 1.0,
    K_VIEWS: 1.0,
    K_ENGAGEMENT: 1.0,
}

# Error categories. Anything in this tuple disqualifies a ghost-ban confirmation
# because a transport problem could explain the missing reply just as well.
E_NONE = ""
E_AUTH = "auth"
E_RATE_LIMIT = "rate_limit"
E_NETWORK = "network"
E_SCHEMA = "schema"
E_HTTP_5XX = "http_5xx"
E_DELETED = "deleted"
E_PRIVATE = "private"
E_BLOCKED = "blocked"
E_WITHHELD = "withheld"
E_OBSERVER_UNCONFIGURED = "observer_unconfigured"
E_CIRCUIT_OPEN = "circuit_open"
E_CURSOR_LIMIT = "cursor_limit"
E_UNKNOWN = "unknown"

TRANSPORT_ERRORS = (E_AUTH, E_RATE_LIMIT, E_NETWORK, E_SCHEMA, E_HTTP_5XX,
                    E_OBSERVER_UNCONFIGURED, E_CIRCUIT_OPEN, E_UNKNOWN)

# Job sources.
SRC_SCHEDULED = "scheduled"
SRC_MANUAL = "manual"
SRC_CONFIRMATION = "confirmation"
SRC_SINGLE = "single"

# Notification kinds.
N_CONFIRMED = "confirmed"
N_ONGOING = "ongoing"
N_RECOVERED = "recovered"
N_SUSPECTED = "suspected"
# An account that is still healthy but trending toward a ghost ban.
N_WARNING = "warning"
N_MONITOR_DOWN = "monitor_down"
N_MONITOR_UP = "monitor_up"
N_OBSERVER_DOWN = "observer_down"
N_PROXY_DOWN = "proxy_down"
N_PROXY_UP = "proxy_up"

DEFAULT_SETTINGS = {
    "enabled": "1",
    # Hourly, by explicit request: every healthy account is re-measured every
    # hour so a decline is caught while it is still a decline. A healthy
    # account costs ~2 requests / ~2s (the probe returns on the first sighting),
    # so ~34 accounts is well inside X's ~150 TweetDetail calls / 15 min.
    "interval_hours": "1",
    "spread_minutes": "60",
    "max_concurrency": "1",
    "min_gap_seconds": "3",
    "confirmation_delay_minutes": "20",
    "confirmation_jitter_minutes": "10",
    "max_replies": "6",
    "min_evidence": "2",
    "min_reply_age_minutes": "10",
    "max_reply_age_days": "14",
    "cursor_max_pages": "3",
    # A probe only becomes evidence when the observer could enumerate at least
    # this share of the thread. Below it, absence is X's ranking, not a ban.
    "min_coverage": "0.20",
    # Ghost ban is declared when P(all these absences | account is healthy),
    # computed from the measured coverage of each thread, drops to this.
    "ban_probability": "0.05",
    # ---- Ghost-ban EARLY WARNING ------------------------------------------
    # Thresholds for the risk layer. Every one of these is a published or
    # measured signal, not a guess about intent:
    #  * a reply that only appears behind «نمایش بیشتر» is reply DEBOOSTING,
    #    the documented step before a ghost ban;
    #  * `absence_p` heading toward `ban_probability` is literally the ban
    #    verdict getting closer;
    #  * a collapse in impressions/engagement on an account's own replies is
    #    the classic reach-restriction symptom (community-reported ~50%+).
    "warn_enabled": "1",
    # absence_p at or below this (but above ban_probability) = approaching.
    "warn_absence_p": "0.35",
    # Share of recent probes that came back missing.
    "warn_missing_ratio": "0.40",
    # Share of recent sightings that were ONLY behind «نمایش بیشتر».
    "warn_deboost_ratio": "0.50",
    # Reach counts as declining below this fraction of the account's baseline.
    "warn_reach_drop": "0.50",
    # Checks considered when trending, and the minimum needed to say anything.
    "warn_window_checks": "8",
    "warn_min_checks": "4",
    # Score at which the account is put in هشدار. Signal weights below.
    "warn_score": "2.0",
    "warn_watch_score": "1.0",
    "notify_warning": "1",
    "notify_suspected": "0",
    "notify_ongoing": "1",
    "notify_monitor_errors": "1",
    "checks_retention_days": "90",
    "evidence_retention_days": "30",
    # Unofficial-endpoint ids live in settings so schema drift can be fixed
    # without a redeploy — and are refreshed automatically from the logged-in
    # web bundle (see refresh_query_ids). These defaults were read from that
    # bundle on 2026-08-03; X rotates them, which is exactly why the resolver
    # exists rather than a hardcoded list.
    "qid_user_by_screen_name": "Gb-d6r0vxPOADdG62OEBpQ",
    "qid_tweet_result_by_rest_id": "LkId5Akr61BS6BmOIcffRg",
    "qid_tweet_detail": "559hs_YZNV4IgA3Z6zIIuw",
    # X retired UserTweetsAndReplies (404); the Replies tab is now
    # UserRepliesTimeline. Both are resolved, and the adapter falls back.
    "qid_user_replies_timeline": "dqZjShRwXmIn0CJak6zI1Q",
    "qid_user_tweets_and_replies": "wc5DRl4VaW5lSqJ8YbftZQ",
    # The Posts tab. Nothing in the ghost-ban probe uses it — it is resolved
    # here because this is the one place that reads live query ids out of the
    # web bundle, and giveaway_monitor needs the same id kept fresh.
    "qid_user_tweets": "",
    "qid_viewer": "",
    "query_id_refreshed_at": "0",
    "relation_ttl_hours": "24",
    "tuning_revision": "0",
}

# Bump when a probe constant below is re-tuned against live X behaviour.
_TUNING_REVISION = "3"
_TUNED_KEYS = ("max_replies", "cursor_max_pages", "min_evidence",
               "min_coverage", "ban_probability", "min_gap_seconds",
               "qid_user_by_screen_name", "qid_tweet_result_by_rest_id",
               "qid_tweet_detail", "qid_user_replies_timeline",
               "qid_user_tweets_and_replies")

# The public web bearer every logged-out x.com page ships with. Not a secret and
# not a credential — it only unlocks guest-token issuance.
_PUBLIC_WEB_BEARER = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# One browser identity per account, so several accounts are not obviously one
# machine wearing different cookies. Giving each its own exit IP and then
# sending byte-identical headers from all of them would have made the IPs the
# only thing that differed — which is a weaker story than not bothering.
#
# Every entry is a real, current, common desktop browser string, and an account
# is pinned to ONE of them forever (chosen by a hash of its session key). A
# browser identity that changes is far more suspicious than a boring one that
# never does: to X, a stable machine that logs in from a stable address is what
# an ordinary person looks like.
_UA_POOL = (
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
     '"Not/A)Brand";v="8", "Chromium";v="126", "Google Chrome";v="126"',
     '"Windows"'),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
     '"Not/A)Brand";v="8", "Chromium";v="126", "Google Chrome";v="126"',
     '"macOS"'),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
     '"Not.A/Brand";v="8", "Chromium";v="125", "Google Chrome";v="125"',
     '"Windows"'),
    ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
     '"Not/A)Brand";v="8", "Chromium";v="126", "Google Chrome";v="126"',
     '"Linux"'),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
     '"Not.A/Brand";v="8", "Chromium";v="125", "Google Chrome";v="125"',
     '"macOS"'),
)


def browser_identity(seed):
    """The one browser this account is always seen as. Stable forever, because
    it is derived from the account rather than stored — nothing to migrate, and
    it cannot drift if the settings row is ever rebuilt."""
    if not seed:
        return _UA_POOL[0]
    digest = hashlib.sha1(str(seed).encode("utf-8")).digest()
    return _UA_POOL[digest[0] % len(_UA_POOL)]

_HTTP_TIMEOUT = 20          # per request
_MAX_EVIDENCE_CHARS = 400   # bounded sanitized reason
_MAX_LOG_CHARS = 300
_LEASE_SECONDS = 900        # a 'running' job older than this is crash debris
# Consecutive continuation pages returning no new tweets before the thread is
# considered exhausted for this observer.
_EMPTY_PAGE_STREAK = 3
# Ceiling on how much a single thread may contribute to a ghost-ban verdict.
_MAX_SINGLE_COVERAGE = 0.95

CTX = {
    "db_path": None,
    "read_work_state": None,
    "notify": None,          # callable(kind, payload) -> message id or None
    "log": None,             # callable(str)
    "now": time.time,
}

_STATE_LOCK = threading.RLock()
_worker_thread = None
_proxy_thread = None
_worker_stop = threading.Event()


def configure(**kw):
    """Dependency injection from app/bot; keeps this module import-light."""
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
            fn(redact(str(msg))[:_MAX_LOG_CHARS])
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Redaction — the single choke point for anything that gets stored or shown
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = [
    re.compile(r"(auth_token)\s*=\s*[^;,\s\"']+", re.I),
    re.compile(r"(ct0)\s*=\s*[^;,\s\"']+", re.I),
    re.compile(r"(x-csrf-token)\s*[:=]\s*[^;,\s\"']+", re.I),
    re.compile(r"(cookie)\s*[:=]\s*[^\n]+", re.I),
    re.compile(r"(authorization)\s*[:=]\s*[^\n]+", re.I),
    re.compile(r"(bearer)\s+[A-Za-z0-9%_\-\.]+", re.I),
    re.compile(r"(guest[_-]?token)\s*[\"':=]+\s*[\"']?[0-9]{8,}", re.I),
    re.compile(r"\"(auth_token|ct0)\"\s*:\s*\"[^\"]*\"", re.I),
]


def redact(text):
    """Strip anything that could be a credential. Cheap, total, and applied to
    every string that leaves this module toward a DB, a log or Telegram."""
    if text is None:
        return ""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: "%s=<redacted>" % m.group(1), out)
    # Long opaque hex/base64 runs are the shape of a session token; blunt but
    # safe, and evidence strings never legitimately contain one.
    out = re.sub(r"\b[0-9a-f]{32,}\b", "<redacted>", out, flags=re.I)
    return out


# ---------------------------------------------------------------------------
# Schema — idempotent, additive, safe to re-run on production data
# ---------------------------------------------------------------------------

def db(timeout=15):
    conn = sqlite3.connect(CTX["db_path"], timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
    return conn


def ensure_schema(conn=None):
    """Create/upgrade every monitor-owned table. Safe to call repeatedly."""
    own = conn is None
    conn = conn or db()
    try:
        cur = conn.cursor()

        # One row per discovered X account. Monitor-owned on purpose: the PWA
        # and the account editor both rewrite tracker_accounts.meta_json
        # wholesale, so any state parked there would be silently clobbered.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_state (
            account_key TEXT PRIMARY KEY,
            handle TEXT NOT NULL,
            display_handle TEXT,
            account_number INTEGER,
            x_user_id TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            archived INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'UNINITIALIZED',
            confidence REAL NOT NULL DEFAULT 0,
            error_category TEXT DEFAULT '',
            evidence_summary TEXT DEFAULT '',
            reply_deboost INTEGER NOT NULL DEFAULT 0,
            first_checked_at REAL,
            first_suspected_at REAL,
            confirmed_at REAL,
            incident_started_at REAL,
            last_reconfirmed_at REAL,
            recovery_pending_at REAL,
            recovered_at REAL,
            consecutive_bad INTEGER NOT NULL DEFAULT 0,
            consecutive_clean INTEGER NOT NULL DEFAULT 0,
            consecutive_tech_fail INTEGER NOT NULL DEFAULT 0,
            current_incident_id INTEGER,
            last_check_id INTEGER,
            last_cycle_id TEXT,
            last_job_id INTEGER,
            last_checked_at REAL,
            next_due_at REAL NOT NULL DEFAULT 0,
            last_notification_kind TEXT,
            last_notification_at REAL,
            version INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_state_due "
                    "ON twitter_ghost_monitor_state(archived, enabled, next_due_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_state_xuid "
                    "ON twitter_ghost_monitor_state(x_user_id)")

        # Every account-level check, valid or failed. Never trimmed below the
        # retention window, and incidents keep their own permanent summary.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_key TEXT NOT NULL,
            handle TEXT,
            cycle_id TEXT,
            job_id INTEGER,
            source TEXT NOT NULL,
            started_at REAL NOT NULL,
            finished_at REAL,
            observer_id TEXT,
            parser_version TEXT,
            classifier_version TEXT,
            result_state TEXT,
            confidence REAL DEFAULT 0,
            eligible_replies INTEGER DEFAULT 0,
            visible_main INTEGER DEFAULT 0,
            visible_show_more INTEGER DEFAULT 0,
            missing INTEGER DEFAULT 0,
            direct_not_visible INTEGER DEFAULT 0,
            probe_errors INTEGER DEFAULT 0,
            error_category TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            details_json TEXT,
            created_at TEXT NOT NULL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_checks_acct "
                    "ON twitter_ghost_monitor_checks(account_key, id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_checks_cycle "
                    "ON twitter_ghost_monitor_checks(cycle_id)")

        # Per-reply evidence, normalized. Only sanitized identifiers/booleans —
        # never a raw payload, never a header.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_reply_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            check_id INTEGER NOT NULL,
            account_key TEXT NOT NULL,
            reply_id TEXT,
            parent_id TEXT,
            conversation_id TEXT,
            reply_created_at REAL,
            verdict TEXT,
            direct_visible INTEGER,
            parent_visible INTEGER,
            main_thread_visible INTEGER,
            show_more_visible INTEGER,
            structurally_valid INTEGER,
            cursor_pages INTEGER DEFAULT 0,
            observer_id TEXT,
            parser_version TEXT,
            error_category TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_evidence_check "
                    "ON twitter_ghost_monitor_reply_evidence(check_id)")

        # Incidents are the permanent record. An account removed from the
        # Accounts System keeps its incidents; only scheduling stops.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_key TEXT NOT NULL,
            handle TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            started_at REAL NOT NULL,
            confirmed_at REAL,
            last_confirmed_at REAL,
            recovery_pending_at REAL,
            recovered_at REAL,
            confirmations INTEGER NOT NULL DEFAULT 0,
            confirm_check_id INTEGER,
            recovery_check_id INTEGER,
            evidence_summary TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_incidents_acct "
                    "ON twitter_ghost_monitor_incidents(account_key, id DESC)")

        # Durable queue. The unique partial index is the dedup guarantee: an
        # account can never have two live jobs, so manual and scheduled scans
        # cannot double-probe it.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_key TEXT NOT NULL,
            handle TEXT,
            source TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0,
            due_at REAL NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending',
            batch_id TEXT,
            cycle_id TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            claimed_at REAL,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tgm_queue_live "
            "ON twitter_ghost_monitor_queue(account_key) "
            "WHERE state IN ('pending','running')")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_queue_pick "
                    "ON twitter_ghost_monitor_queue(state, priority DESC, due_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tgm_queue_batch "
                    "ON twitter_ghost_monitor_queue(batch_id, state)")

        # Notification ledger = idempotency. A row is inserted BEFORE the send;
        # if the insert loses the race the send is skipped, so retries, restarts
        # and duplicate callbacks cannot produce a second alert.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedup_key TEXT NOT NULL UNIQUE,
            account_key TEXT,
            kind TEXT NOT NULL,
            incident_id INTEGER,
            cycle_id TEXT,
            sent_at REAL,
            message_id INTEGER,
            created_at TEXT NOT NULL
        )""")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_cycles (
            cycle_id TEXT PRIMARY KEY,
            started_at REAL NOT NULL,
            finished_at REAL,
            planned INTEGER NOT NULL DEFAULT 0,
            completed INTEGER NOT NULL DEFAULT 0,
            spread_seconds INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'scheduled',
            created_at TEXT NOT NULL
        )""")

        # Observer HEALTH only. Credentials stay in the environment; this table
        # holds a non-secret id, a state and a cooldown.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_observers (
            observer_id TEXT PRIMARY KEY,
            state TEXT NOT NULL DEFAULT 'unknown',
            screen_name TEXT,
            last_ok_at REAL,
            last_error_at REAL,
            last_error TEXT,
            fail_streak INTEGER NOT NULL DEFAULT 0,
            cooldown_until REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )""")

        # How each observer stands toward each monitored account. Both
        # directions matter and they bias the verdict OPPOSITE ways, so the
        # relationship has to be measured rather than assumed:
        #   blocked  -> the observer sees nothing, which would fake a ghost ban
        #   following-> the observer sees more than a stranger, which would fake health
        # Cached with a TTL because it costs one authenticated call per pair.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_relations (
            observer_id TEXT NOT NULL,
            account_key TEXT NOT NULL,
            following INTEGER NOT NULL DEFAULT 0,
            followed_by INTEGER NOT NULL DEFAULT 0,
            blocking INTEGER NOT NULL DEFAULT 0,
            blocked_by INTEGER NOT NULL DEFAULT 0,
            checked_at REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (observer_id, account_key)
        )""")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS twitter_ghost_monitor_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        # Lazy ALTERs for databases created before observer-relationship
        # awareness existed. Same additive convention the rest of the repo uses.
        for table, column, definition in (
                ("twitter_ghost_monitor_state", "biased_evidence",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("twitter_ghost_monitor_checks", "biased_evidence",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("twitter_ghost_monitor_reply_evidence", "observer_follows_target",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("twitter_ghost_monitor_reply_evidence", "thread_size",
                 "INTEGER"),
                ("twitter_ghost_monitor_reply_evidence", "coverage",
                 "REAL NOT NULL DEFAULT 0"),
                # Running P(all absences so far | healthy). Carried across
                # cycles so an account that is never once seen still converges
                # to a verdict, while crowded-thread absences barely move it.
                ("twitter_ghost_monitor_state", "absence_p",
                 "REAL NOT NULL DEFAULT 1.0"),
                ("twitter_ghost_monitor_checks", "coverage",
                 "REAL NOT NULL DEFAULT 0"),
                # ---- ghost-ban EARLY WARNING (risk layer) ----------------
                # Deliberately separate from `state`: the verdict stays
                # سالم/گوست‌بن, and this says "healthy, but heading the wrong
                # way". Mixing the two is what produced the rejected
                # SUSPECTED state.
                ("twitter_ghost_monitor_state", "risk_level",
                 "TEXT NOT NULL DEFAULT 'none'"),
                ("twitter_ghost_monitor_state", "risk_score",
                 "REAL NOT NULL DEFAULT 0"),
                ("twitter_ghost_monitor_state", "risk_reasons_json",
                 "TEXT DEFAULT ''"),
                ("twitter_ghost_monitor_state", "risk_updated_at", "REAL"),
                ("twitter_ghost_monitor_state", "risk_since_at", "REAL"),
                # Reach baseline for this account's own replies, so a decline
                # is measured against ITSELF and not against other accounts.
                ("twitter_ghost_monitor_state", "views_baseline", "REAL"),
                ("twitter_ghost_monitor_state", "engagement_baseline", "REAL"),
                ("twitter_ghost_monitor_checks", "reply_views_median", "REAL"),
                ("twitter_ghost_monitor_checks", "reply_engagement_median",
                 "REAL"),
                ("twitter_ghost_monitor_checks", "risk_level",
                 "TEXT NOT NULL DEFAULT 'none'"),
                ("twitter_ghost_monitor_checks", "risk_score",
                 "REAL NOT NULL DEFAULT 0"),
                ("twitter_ghost_monitor_reply_evidence", "reply_views",
                 "INTEGER NOT NULL DEFAULT -1"),
                ("twitter_ghost_monitor_reply_evidence", "reply_likes",
                 "INTEGER NOT NULL DEFAULT 0"),
                ("twitter_ghost_monitor_reply_evidence", "reply_engagements",
                 "INTEGER NOT NULL DEFAULT 0"),
                # Which REPLIES are currently counted as absent, and how
                # completely the thread was enumerated when they were. One
                # entry per reply — see absence_ledger_update() for why the
                # running product this replaces convicted healthy accounts.
                ("twitter_ghost_monitor_state", "absence_ledger",
                 "TEXT NOT NULL DEFAULT ''"),
                # ---- which of X's own rules best explains the evidence ----
                # The verdict answers «is it hidden»; this answers «by what».
                # `x_algorithm.diagnose` produces it and the JSON is stored
                # whole so a future rule-table change can be re-read against
                # an old check instead of losing it.
                ("twitter_ghost_monitor_state", "vf_json", "TEXT DEFAULT ''"),
                ("twitter_ghost_monitor_checks", "vf_json", "TEXT DEFAULT ''"),
                ("twitter_ghost_monitor_reply_evidence", "logged_out_visible",
                 "INTEGER")):
            existing = {row[1] for row in cur.execute(
                "PRAGMA table_info(%s)" % table).fetchall()}
            if column not in existing:
                cur.execute("ALTER TABLE %s ADD COLUMN %s %s"
                            % (table, column, definition))

        now = _now_iso()
        for key, value in DEFAULT_SETTINGS.items():
            cur.execute(
                "INSERT OR IGNORE INTO twitter_ghost_monitor_settings "
                "(key, value, updated_at) VALUES (?,?,?)", (key, value, now))

        # `interval_hours` IS a preference, so the tuning-revision sweep below
        # must not own it — but the existing database was seeded at 3 hours and
        # the early-warning layer only works if a decline is sampled while it is
        # still happening. Apply the hourly default exactly once, so a later
        # deliberate change from the settings screen sticks.
        row = cur.execute(
            "SELECT value FROM twitter_ghost_monitor_settings WHERE key=?",
            ("hourly_recheck_applied",)).fetchone()
        if not row:
            cur.execute(
                "UPDATE twitter_ghost_monitor_settings SET value=?, updated_at=? "
                "WHERE key=?",
                (DEFAULT_SETTINGS["interval_hours"], now, "interval_hours"))
            cur.execute(
                "INSERT OR REPLACE INTO twitter_ghost_monitor_settings "
                "(key, value, updated_at) VALUES (?,?,?)",
                ("hourly_recheck_applied", "1", now))

        # Probe-tuning keys are engineering constants, not preferences, and
        # INSERT OR IGNORE would freeze the first deploy's guesses forever. When
        # measurement against real X traffic changes them, bump the revision and
        # they are re-applied. User-facing toggles are never touched here.
        row = cur.execute(
            "SELECT value FROM twitter_ghost_monitor_settings WHERE key=?",
            ("tuning_revision",)).fetchone()
        if (row["value"] if row else "0") != _TUNING_REVISION:
            for key in _TUNED_KEYS:
                cur.execute(
                    "UPDATE twitter_ghost_monitor_settings SET value=?, updated_at=? "
                    "WHERE key=?", (DEFAULT_SETTINGS[key], now, key))
            cur.execute(
                "INSERT INTO twitter_ghost_monitor_settings (key, value, updated_at) "
                "VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                ("tuning_revision", _TUNING_REVISION, now))
        conn.commit()
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_setting(key, default=None, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute(
            "SELECT value FROM twitter_ghost_monitor_settings WHERE key=?",
            (key,)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        if own:
            conn.close()
    if row is not None:
        return row["value"]
    if default is not None:
        return default
    return DEFAULT_SETTINGS.get(key)


def set_setting(key, value, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        conn.execute(
            "INSERT INTO twitter_ghost_monitor_settings (key, value, updated_at) "
            "VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, str(value), _now_iso()))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def get_int(key, conn=None):
    try:
        return int(float(get_setting(key, conn=conn)))
    except (TypeError, ValueError):
        return int(float(DEFAULT_SETTINGS.get(key, 0)))


def get_bool(key, conn=None):
    return get_int(key, conn=conn) == 1


def settings_snapshot(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        out = dict(DEFAULT_SETTINGS)
        for row in conn.execute(
                "SELECT key, value FROM twitter_ghost_monitor_settings"):
            out[row["key"]] = row["value"]
        return out
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Account discovery — the Accounts System is the source of truth
# ---------------------------------------------------------------------------

def normalize_handle(handle):
    """'@ BlankYCrypto' -> 'blankycrypto'. Whitespace inside a handle is a real
    artefact of the accounts list, so it is stripped rather than preserved."""
    if not handle:
        return ""
    text = str(handle).strip()
    text = text.lstrip("@").strip()
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[^A-Za-z0-9_]", "", text)
    return text.casefold()


def display_handle(handle):
    text = re.sub(r"\s+", "", str(handle or "").strip().lstrip("@"))
    return "@" + text if text else ""


def discover_accounts():
    """Live X accounts, in Accounts-System order.

    Returns [{'number','handle','key','raw'}]. The number is the position in the
    Accounts System list, so it matches what the PWA and the bot already show.
    Duplicates that normalize to the same key keep the lowest number.
    """
    reader = CTX.get("read_work_state")
    raw = []
    if callable(reader):
        try:
            state = reader() or {}
            if isinstance(state, dict):
                raw = list(state.get("accounts") or [])
        except Exception as exc:
            _log("ghost monitor: work-state read failed: %s" % type(exc).__name__)
            raw = []
    if not raw:
        # Fallback only — tracker_accounts never shrinks, so it is a superset
        # and cannot answer "was this account deleted?". Used when the JSON
        # state is unreadable so the dashboard still shows something real.
        try:
            conn = db()
            try:
                raw = [r["handle"] for r in conn.execute(
                    "SELECT handle FROM tracker_accounts "
                    "ORDER BY handle COLLATE NOCASE")]
            finally:
                conn.close()
        except sqlite3.Error:
            raw = []
    out, seen = [], set()
    for index, handle in enumerate(raw):
        key = normalize_handle(handle)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"number": index + 1, "handle": display_handle(handle),
                    "key": key, "raw": str(handle)})
    return out


def sync_accounts(conn=None):
    """Reconcile discovered accounts into monitor state.

    New accounts enter monitoring with no manual registration; accounts that
    disappeared from the Accounts System are archived (scheduling stops) while
    every check, incident and evidence row they own stays queryable.
    """
    own = conn is None
    conn = conn or db()
    try:
        accounts = discover_accounts()
        now, now_iso = _now(), _now_iso()
        live_keys = set()
        added = 0
        for acct in accounts:
            live_keys.add(acct["key"])
            row = conn.execute(
                "SELECT account_key, archived FROM twitter_ghost_monitor_state "
                "WHERE account_key=?", (acct["key"],)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO twitter_ghost_monitor_state "
                    "(account_key, handle, display_handle, account_number, state, "
                    " next_due_at, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (acct["key"], acct["handle"], acct["handle"], acct["number"],
                     S_UNINITIALIZED, now, now_iso, now_iso))
                added += 1
            else:
                conn.execute(
                    "UPDATE twitter_ghost_monitor_state "
                    "SET handle=?, display_handle=?, account_number=?, archived=0, "
                    "    updated_at=? WHERE account_key=?",
                    (acct["handle"], acct["handle"], acct["number"], now_iso,
                     acct["key"]))
        archived = 0
        for row in conn.execute(
                "SELECT account_key FROM twitter_ghost_monitor_state "
                "WHERE archived=0").fetchall():
            if row["account_key"] not in live_keys:
                conn.execute(
                    "UPDATE twitter_ghost_monitor_state SET archived=1, updated_at=? "
                    "WHERE account_key=?", (now_iso, row["account_key"]))
                # An archived account must not keep a live job sitting in the
                # queue, or the worker would keep probing a deleted handle.
                conn.execute(
                    "UPDATE twitter_ghost_monitor_queue SET state='cancelled', "
                    "updated_at=? WHERE account_key=? AND state='pending'",
                    (now_iso, row["account_key"]))
                archived += 1
        if own:
            conn.commit()
        return {"total": len(accounts), "added": added, "archived": archived}
    finally:
        if own:
            conn.close()


def active_accounts(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        return conn.execute(
            "SELECT * FROM twitter_ghost_monitor_state "
            "WHERE archived=0 AND enabled=1 "
            "ORDER BY COALESCE(account_number, 999999), account_key").fetchall()
    finally:
        if own:
            conn.close()


def reconcile_identity(conn, account_key, x_user_id, handle):
    """Fold a renamed handle back into its original row.

    The Accounts System is keyed by handle, so a rename looks like a brand-new
    account. Once a probe resolves the X numeric user id we can tell the two
    apart: the older row keeps its history and simply adopts the new handle, and
    the freshly created duplicate is dropped. Returns the surviving key.
    """
    if not x_user_id:
        return account_key
    twin = conn.execute(
        "SELECT * FROM twitter_ghost_monitor_state "
        "WHERE x_user_id=? AND account_key<>? ORDER BY created_at LIMIT 1",
        (str(x_user_id), account_key)).fetchone()
    if twin is None:
        conn.execute(
            "UPDATE twitter_ghost_monitor_state SET x_user_id=?, updated_at=? "
            "WHERE account_key=?", (str(x_user_id), _now_iso(), account_key))
        return account_key
    survivor = twin["account_key"]
    current = conn.execute(
        "SELECT account_number FROM twitter_ghost_monitor_state WHERE account_key=?",
        (account_key,)).fetchone()
    number = current["account_number"] if current else twin["account_number"]
    conn.execute(
        "UPDATE twitter_ghost_monitor_state "
        "SET handle=?, display_handle=?, account_number=?, archived=0, "
        "    x_user_id=?, updated_at=? WHERE account_key=?",
        (handle, handle, number, str(x_user_id), _now_iso(), survivor))
    # History follows the surviving identity so the incident timeline stays whole.
    for table in ("twitter_ghost_monitor_checks",
                  "twitter_ghost_monitor_reply_evidence",
                  "twitter_ghost_monitor_incidents",
                  "twitter_ghost_monitor_queue"):
        conn.execute("UPDATE %s SET account_key=? WHERE account_key=?" % table,
                     (survivor, account_key))
    conn.execute("DELETE FROM twitter_ghost_monitor_state WHERE account_key=?",
                 (account_key,))
    return survivor


# ---------------------------------------------------------------------------
# Observers — read-only neutral viewers
# ---------------------------------------------------------------------------

class ObserverError(Exception):
    """Transport/session failure. `category` decides whether the account result
    may be interpreted at all — it never becomes account evidence."""

    def __init__(self, category, message=""):
        super().__init__(redact(message)[:_MAX_EVIDENCE_CHARS])
        self.category = category
        self.message = redact(message)[:_MAX_EVIDENCE_CHARS]


_PROXY_SCHEMES = ("http", "https")


def parse_proxy(text):
    """Turn what the owner typed into a proxy URL, or say why it is not one.

    The format he actually has, and the one this is built around, is the plain
    colon-separated line his provider gives him — **address first**:

        host:port:username:password

    That order is deliberate and was his correction: he reads these off a
    dashboard left to right, and being asked for the credentials first meant
    re-ordering every line by hand. `host:port` alone is accepted for an open
    proxy. A `user:pass@host:port` URL is still understood so anything already
    stored keeps working, but it is not what the panel asks for.

    SOCKS is REFUSED rather than half-supported: urllib cannot speak it without
    PySocks, which is not installed here, and a socks5:// URL that silently
    fell back to a direct connection would defeat the entire point of this
    feature — he would think an account was on its own IP when it was not.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        scheme = scheme.lower()
    else:
        scheme, rest = "http", raw
    if scheme.startswith("socks"):
        raise ValueError("پروکسی SOCKS پشتیبانی نمی‌شود — از پروکسی HTTP استفاده کن")
    if scheme not in _PROXY_SCHEMES:
        raise ValueError("آدرس پروکسی باید با http:// شروع شود")

    # Which of the two shapes is this? Decided by COLON COUNT, not by whether
    # an «@» is present: a provider password may contain an @, and treating
    # `1.2.3.4:8000:bob:p@ss` as `user:pass@host:port` parsed the port out of
    # the password. Three or more colons can only be the address-first form,
    # because the legacy form has exactly two.
    if rest.count(":") < 3 and "@" in rest:
        creds, _, hostport = rest.rpartition("@")
        host, _, port = hostport.partition(":")
    else:
        # maxsplit=3, so everything after the third colon is the PASSWORD.
        # Provider passwords contain colons often enough that splitting on all
        # of them would silently truncate the credential and leave him with a
        # proxy that authenticates nowhere.
        bits = rest.split(":", 3)
        if len(bits) == 2:
            host, port, creds = bits[0].strip(), bits[1].strip(), ""
        elif len(bits) == 4:
            host, port = bits[0].strip(), bits[1].strip()
            if not bits[2].strip():
                raise ValueError("نام کاربری پروکسی خالی است")
            creds = "%s:%s" % (bits[2].strip(), bits[3])
        else:
            raise ValueError(
                "فرمت درست: آدرس:پورت:نام‌کاربری:رمز — مثل "
                "‎1.2.3.4:8000:user:pass")
    host = (host or "").strip()
    if not host or "/" in host:
        raise ValueError("آدرس پروکسی نامعتبر است")
    if not port.isdigit() or not (0 < int(port) < 65536):
        raise ValueError("پورت پروکسی نامعتبر است — مثل ‎1.2.3.4:8000:user:pass")
    if creds:
        # A password may legitimately contain anything; the username may not
        # contain the separator or the URL stops meaning what it says.
        user, _, password = creds.partition(":")
        creds = "%s:%s" % (urllib.parse.quote(user, safe=""),
                           urllib.parse.quote(password, safe=""))
    return "%s://%s%s%s:%s" % (scheme, creds, "@" if creds else "", host, port)


def proxy_identity(url):
    """host:port — what makes two proxy lines the SAME exit, ignoring the
    credentials. Two accounts sharing one exit defeats the whole arrangement,
    so this is what uniqueness is checked on."""
    if not url:
        return ""
    try:
        rest = url.split("://", 1)[1]
        return rest.rpartition("@")[2].lower()
    except Exception:
        return url.lower()


# Endpoints that answer with the caller's own public address, in plain text.
# Two of them, from different operators, so one being down is not "the proxy is
# broken" — a false negative here takes a working account out of service.
_EGRESS_PROBES = ("https://api.ipify.org", "https://checkip.amazonaws.com",
                  "https://ifconfig.me/ip")
_EGRESS_TIMEOUT = 12


def proxy_egress_ip(url, timeout=_EGRESS_TIMEOUT):
    """The public IP the world sees when this proxy is used.

    Raises ObserverError if the proxy cannot be reached at all. This is the
    only honest test of a proxy: "it connected" is not enough, because a
    misconfigured one can connect and still egress from the server's own
    address, which is the exact failure the proxies exist to prevent.
    """
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": url, "https": url}))
    last = ""
    for probe in _EGRESS_PROBES:
        req = urllib.request.Request(probe, headers={"User-Agent": _UA})
        try:
            with opener.open(req, timeout=timeout) as resp:
                ip = resp.read().decode("utf-8", "replace").strip()
            if ip:
                return ip.split()[0]
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, str(exc)[:80])
    raise ObserverError(E_NETWORK, redact("proxy unreachable (%s)" % last))


def redact_proxy(url):
    """A proxy line safe to print. The password is the whole secret here, and
    these strings end up in Telegram messages and the log."""
    if not url:
        return ""
    try:
        scheme, rest = url.split("://", 1)
        creds, _, hostport = rest.rpartition("@")
        if not creds:
            return "%s://%s" % (scheme, hostport)
        user = creds.split(":", 1)[0]
        return "%s://%s:***@%s" % (scheme, user, hostport)
    except Exception:
        return "***"


# ---------------------------------------------------------------------------
# The observer's own exit
# ---------------------------------------------------------------------------
# The ghost-ban observer is an X account like any other, and it is the one that
# touches X hardest: every cycle it resolves profiles, walks conversations and
# reloads x.com's own bundles, all from one datacenter address that also hosts
# the «کار» accounts and the bot. So it gets the same rule «کار» got, stated the
# same way — as a refusal, not a preference:
#
#     No proxy, no reads. Not one.
#
# There is no "temporarily direct" path. A single request from the server's own
# address is enough for X to record that this account lives here, and once
# recorded it cannot be taken back — which is why the gate is at the transport
# (`Observer.open`) and not merely at the places that remember to check.
_PROXY_SETTING = "observer_proxy"
_PROXY_HEALTH_SETTING = "observer_proxy_health"
_PROXY_RECHECK = 1800          # how old a verdict may be before it is re-tested


def observer_proxy(conn=None):
    """The proxy every ghost-ban session must leave through, or ''."""
    return (get_setting(_PROXY_SETTING, "", conn=conn) or "").strip()


def observer_proxy_health(conn=None):
    """{"ok","ip","error","at"} — the last real verdict, or {} if never tested."""
    raw = get_setting(_PROXY_HEALTH_SETTING, "", conn=conn) or ""
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_proxy_health(ok, ip="", error="", conn=None):
    set_setting(_PROXY_HEALTH_SETTING,
                json.dumps({"ok": bool(ok), "ip": ip, "error": error,
                            "at": _now()}, ensure_ascii=False), conn=conn)


def _work_proxy_conflict(clean, ip=""):
    """Is this exit already carrying a «کار» account?

    The ghost observer and the «کار» accounts are different people as far as X
    is concerned, and putting two of them behind one address re-creates exactly
    the link every proxy here exists to break. Imported lazily because
    giveaway_monitor imports THIS module — a top-level import would be a cycle.
    """
    try:
        import giveaway_monitor as _gvw
    except Exception:
        return ""
    try:
        mine = proxy_identity(clean)
        for label, url in (_gvw.proxy_map() or {}).items():
            if mine and proxy_identity(url) == mine:
                return ("این پروکسی روی اکانت «%s» در بخش «کار» است. ناظر باید "
                        "پروکسی جدا داشته باشد." % label)
        if ip:
            for label, info in (_gvw.proxy_health() or {}).items():
                if (info or {}).get("ip") and info["ip"] == ip:
                    return ("این پروکسی از همان آی‌پی اکانت «%s» در بخش «کار» "
                            "بیرون می‌رود (%s)." % (label, ip))
    except Exception:
        return ""
    return ""


def set_observer_proxy(url, conn=None, verify=True):
    """Point the observer at one exit. Empty `url` clears it — and stops it.

    Returns {"proxy": url, "ip": egress ip}. Raises ValueError with a Persian
    reason when what he typed is unusable, belongs to a «کار» account, or does
    not actually carry traffic. All three are refused at the door rather than
    discovered mid-cycle, because an observer whose proxy does not work is an
    observer that must not read at all.
    """
    own = conn is None
    conn = conn or db()
    try:
        clean = parse_proxy(url)
        if not clean:
            set_setting(_PROXY_SETTING, "", conn=conn)
            set_setting(_PROXY_HEALTH_SETTING, "", conn=conn)
            conn.commit()
            return {"proxy": "", "ip": ""}
        clash = _work_proxy_conflict(clean)
        if clash:
            raise ValueError(clash)
        ip = ""
        if verify:
            # No database connection is held across this: it is up to three
            # HTTP requests with a 12s timeout each, and sitting on SQLite's
            # single writer for that long takes the whole system read-only.
            if own:
                conn.close()
                conn = None
            try:
                ip = proxy_egress_ip(clean)
            except Exception as exc:
                raise ValueError("پروکسی جواب نداد: %s" % redact(str(exc))[:110])
            finally:
                if own:
                    conn = db()
            clash = _work_proxy_conflict(clean, ip)
            if clash:
                raise ValueError(clash)
        set_setting(_PROXY_SETTING, clean, conn=conn)
        if verify:
            _record_proxy_health(ok=True, ip=ip, error="", conn=conn)
        else:
            # UNTESTED, which is not the same as BROKEN. Recording ok=False
            # here would have taken the monitor down the moment a proxy was
            # saved without a probe, and left it down until the watchdog's next
            # half-hourly pass contradicted it.
            set_setting(_PROXY_HEALTH_SETTING, "", conn=conn)
        conn.commit()
        return {"proxy": clean, "ip": ip}
    finally:
        if own and conn is not None:
            conn.close()


def check_observer_proxy(conn=None):
    """Test the observer's exit for real and record the verdict.

    Does its network work with NO connection held, for the same reason as
    above. Returns {"ok","ip","error"}; a missing proxy is `ok=False` with an
    empty error, because "not configured" is not "broken".
    """
    own = conn is None
    conn = conn or db()
    try:
        url = observer_proxy(conn=conn)
    finally:
        if own:
            conn.close()
    if not url:
        return {"ok": False, "ip": "", "error": ""}
    try:
        ip = proxy_egress_ip(url)
        result = {"ok": True, "ip": ip, "error": ""}
    except Exception as exc:
        result = {"ok": False, "ip": "", "error": redact(str(exc))[:110]}
    write = db()
    try:
        _record_proxy_health(ok=result["ok"], ip=result["ip"],
                             error=result["error"], conn=write)
        write.commit()
    finally:
        write.close()
    return result


def proxy_gate(conn=None):
    """May the observer talk to X at all right now?

    Returns (proxy_url, reason). A non-empty reason means NO — and every caller
    treats that as "read nothing", never as "read directly".
    """
    url = observer_proxy(conn=conn)
    if not url:
        return "", ("ناظر پروکسی ندارد — تا وقتی پروکسی اختصاصی نگیرد هیچ "
                    "اکانتی بررسی نمی‌شود (از آی‌پی خود سرور سراغ توییتر "
                    "نمی‌رویم)")
    health = observer_proxy_health(conn=conn)
    # An untested proxy is allowed through: the watchdog tests it within a
    # minute of boot, and refusing until then would mean a restart always cost
    # a cycle. A proxy KNOWN to be dead is not allowed through.
    if health and not health.get("ok"):
        return "", ("پروکسی ناظر کار نمی‌کند (%s) — مانیتورینگ تا برگشتنش "
                    "متوقف است" % (health.get("error") or "بی‌جواب"))
    return url, ""


class Observer:
    """One neutral-observer session.

    `guest` observers are logged-out: they can resolve a profile and fetch a
    single post, which is enough for the direct-visibility layer but NOT for
    conversation traversal (verified 404 on this VPS). `authed` observers carry
    an auth_token/ct0 cookie pair and unlock the thread layers.

    An observer may also carry its own PROXY, and that is deliberately a
    property of the observer rather than of the process: the whole reason the
    setting exists is that several of his accounts talk to X from this one
    server, and giving them one egress IP each is only meaningful if the
    binding is per session. Everything an observer sends — the guest-token
    activation, the GraphQL reads, the query-id crawl — goes through its own
    opener, so an account cannot leak onto the server's bare IP through some
    side path.
    """

    def __init__(self, observer_id, auth_token=None, ct0=None, kind="authed",
                 proxy=""):
        self.id = observer_id
        self.kind = kind
        self._auth_token = auth_token
        self._ct0 = ct0
        self.proxy = ""
        self._opener = None
        # Set on «کار» sessions. See `open()`: it turns "no proxy" from a
        # silent fallback into a refusal.
        self.requires_proxy = False
        # Set by `adopt_identity`; until then this session looks like the
        # single shared browser, which is correct for the ghost monitor's lone
        # observer and for guests.
        self.user_agent, self._ua_brands, self._ua_platform = _UA, "", ""
        if proxy:
            self.set_proxy(proxy)
        self.screen_name = None
        self.x_user_id = ""            # from the twid cookie; enables self-exclusion
        self.source_fingerprint = ""   # which uploaded jar this session came from
        self._guest_token = None
        self._guest_token_at = 0.0
        # X states the budget it is holding us to on EVERY answer, not just on
        # the 429. Keeping the last set per endpoint is what lets a caller
        # slow down before it is pushed back instead of afterwards.
        self.rate = {}

    def __repr__(self):                       # never leak the cookie pair
        return "<Observer %s kind=%s>" % (self.id, self.kind)

    __str__ = __repr__

    @property
    def is_authed(self):
        return self.kind == "authed" and bool(self._auth_token and self._ct0)

    # -- transport ---------------------------------------------------------

    def set_proxy(self, url):
        """Bind this session to one egress IP. Empty string goes back direct."""
        self.proxy = parse_proxy(url)
        if not self.proxy:
            self._opener = None
            return
        # ProxyHandler ONLY. The default opener also installs handlers that
        # read the http_proxy/no_proxy environment, and a stray no_proxy on the
        # box would quietly send this account out on the server's own address —
        # the one failure this feature exists to prevent, and a silent one.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": self.proxy,
                                         "https": self.proxy}))

    def adopt_identity(self, seed):
        """Pin this session to one browser, derived from the account itself."""
        self.user_agent, self._ua_brands, self._ua_platform = \
            browser_identity(seed)

    def open(self, req, timeout=None):
        """Every outbound request this session makes goes through here.

        A session marked `requires_proxy` will REFUSE to send rather than fall
        back to the machine's own address. That refusal is the point: every
        other guard in this system can be got round by some path nobody thought
        about, and this is the one place all of them end up. If a «کار» request
        ever reaches here without an opener, the correct outcome is an error in
        the log — not a read that quietly carries the server's IP.
        """
        timeout = _HTTP_TIMEOUT if timeout is None else timeout
        if self._opener is not None:
            return self._opener.open(req, timeout=timeout)
        if self.requires_proxy:
            raise ObserverError(
                E_OBSERVER_UNCONFIGURED,
                "%s has no proxy; refusing to use the server's own IP" % self.id)
        return urllib.request.urlopen(req, timeout=timeout)

    def _guest(self):
        if self._guest_token and (_now() - self._guest_token_at) < 7200:
            return self._guest_token
        req = urllib.request.Request(
            "https://api.twitter.com/1.1/guest/activate.json", data=b"",
            method="POST",
            headers={"User-Agent": _UA,
                     "Authorization": "Bearer " + _PUBLIC_WEB_BEARER,
                     "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with self.open(req) as resp:
                token = (json.loads(resp.read().decode("utf-8", "replace"))
                         or {}).get("guest_token")
        except urllib.error.HTTPError as exc:
            raise ObserverError(_http_category(exc.code), "guest activate %s" % exc.code)
        except Exception as exc:
            raise ObserverError(E_NETWORK, "guest activate %s" % type(exc).__name__)
        if not token:
            raise ObserverError(E_SCHEMA, "guest activate returned no token")
        self._guest_token, self._guest_token_at = token, _now()
        return token

    def note_rate(self, url, headers):
        """Remember X's stated budget for the endpoint this URL belongs to.

        The three x-rate-limit-* headers ride along on successful answers too,
        and they are per-endpoint: UserTweets and UserByScreenName have separate
        allowances. Bucketing by the operation name keeps one busy endpoint from
        making the others look exhausted.
        """
        try:
            limit = int(headers.get("x-rate-limit-limit") or 0)
            remaining = int(headers.get("x-rate-limit-remaining") or -1)
            reset = int(headers.get("x-rate-limit-reset") or 0)
        except (TypeError, ValueError):
            return
        if limit <= 0 and remaining < 0:
            return
        bucket = (url or "").rstrip("/").rsplit("/", 1)[-1].split("?")[0] or "?"
        self.rate[bucket] = {"limit": limit, "remaining": remaining,
                             "reset": reset, "at": _now()}

    def rate_for(self, bucket):
        """The last budget seen for one endpoint, or {} if it never answered."""
        return dict(self.rate.get(bucket) or {})

    def headers(self):
        head = {"User-Agent": self.user_agent or _UA,
                "Authorization": "Bearer " + _PUBLIC_WEB_BEARER,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "x-twitter-active-user": "yes",
                "x-twitter-client-language": "en",
                "Referer": "https://x.com/",
                "Content-Type": "application/json"}
        # The client hints have to agree with the User-Agent. A Chrome UA
        # arriving with no sec-ch-ua, or with hints naming a different platform,
        # is a sharper signal than the UA itself — it says "assembled", not
        # "browser". Sent only when this session has taken on an identity.
        if self._ua_brands:
            head["sec-ch-ua"] = self._ua_brands
            head["sec-ch-ua-mobile"] = "?0"
            head["sec-ch-ua-platform"] = self._ua_platform
        if self.is_authed:
            head["Cookie"] = "auth_token=%s; ct0=%s" % (self._auth_token, self._ct0)
            head["x-csrf-token"] = self._ct0
            head["x-twitter-auth-type"] = "OAuth2Session"
        else:
            head["x-guest-token"] = self._guest()
        return head

    def get_json(self, url, _retry=True):
        """Read-only GET. Any non-2xx becomes a categorised ObserverError so a
        transport problem can never be mistaken for account evidence."""
        req = urllib.request.Request(url, headers=self.headers(), method="GET")
        try:
            with self.open(req) as resp:
                body = resp.read()
                self.note_rate(url, resp.headers)
        except urllib.error.HTTPError as exc:
            # A guest token X has stopped accepting used to poison every probe
            # for the whole two-hour cache window: each account failed, the
            # cycle was declared a total loss, and the owner got a
            # "monitoring is down" alert followed by "it works again" once the
            # token aged out on its own. Burn it and retry once instead.
            if exc.code in (401, 403) and not self.is_authed and _retry:
                self._guest_token, self._guest_token_at = None, 0.0
                return self.get_json(url, _retry=False)
            # X almost never sends Retry-After; it sends x-rate-limit-reset as
            # an absolute epoch. Ignoring it means backing off for a guessed 15
            # minutes while the real window may be much longer or shorter.
            self.note_rate(url, exc.headers)
            retry_after = 0
            try:
                retry_after = int(exc.headers.get("retry-after") or 0)
            except (TypeError, ValueError):
                retry_after = 0
            try:
                reset = int(exc.headers.get("x-rate-limit-reset") or 0)
                if reset:
                    retry_after = max(retry_after, int(reset - _now()) + 5)
            except (TypeError, ValueError):
                pass
            err = ObserverError(_http_category(exc.code), "HTTP %s" % exc.code)
            err.retry_after = max(0, retry_after)
            err.status = exc.code
            raise err
        except urllib.error.URLError as exc:
            raise ObserverError(E_NETWORK, "URLError %s" % type(exc.reason).__name__)
        except Exception as exc:
            raise ObserverError(E_NETWORK, type(exc).__name__)
        try:
            return json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            raise ObserverError(E_SCHEMA, "response was not JSON")


def _http_category(status):
    if status in (401, 403):
        return E_AUTH
    if status == 429:
        return E_RATE_LIMIT
    if status == 404:
        # A 404 from an unofficial GraphQL path means the query id is stale;
        # from a tweet lookup it means the object is gone. The caller knows
        # which, so the generic mapping stays conservative.
        return E_SCHEMA
    if 500 <= status < 600:
        return E_HTTP_5XX
    return E_UNKNOWN


def _parse_observer_env():
    """X_OBSERVER_SESSIONS=[{"id":"obs1","auth_token":"...","ct0":"..."}]"""
    raw = (os.environ.get("X_OBSERVER_SESSIONS") or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        _log("ghost monitor: X_OBSERVER_SESSIONS is not valid JSON")
        return []
    if isinstance(parsed, dict):
        parsed = [parsed]
    out = []
    for index, item in enumerate(parsed if isinstance(parsed, list) else []):
        if not isinstance(item, dict):
            continue
        token = str(item.get("auth_token") or "").strip()
        ct0 = str(item.get("ct0") or "").strip()
        if not (token and ct0):
            continue
        out.append(Observer(str(item.get("id") or "obs%d" % (index + 1)),
                            auth_token=token, ct0=ct0, kind="authed"))
    return out


# ---------------------------------------------------------------------------
# Observer credentials from an uploaded cookie file
# ---------------------------------------------------------------------------
# The owner already exports browser cookies for yt-dlp, so the monitor reuses
# exactly that muscle memory: drop the observer account's cookie export into the
# admin files app, in the folder named `cookies`, with `ghost` in the filename.
# Re-uploading a fresh export rotates the session with no restart and no shell.

COOKIE_FOLDER = "cookies"
COOKIE_NAME_KEY = "ghost"
_COOKIE_MAX_BYTES = 1 * 1024 * 1024


def parse_cookie_file(text):
    """Browser cookie export -> {name: value}. Values are NEVER logged.

    Accepts the Netscape/`cookies.txt` format every export extension emits
    (7 TAB-separated fields, `#` comments, optional `#HttpOnly_` domain prefix)
    and the JSON array that Cookie-Editor produces, so the owner cannot pick the
    "wrong" export button.
    """
    if not text:
        return {}
    body = text.strip()
    if body.startswith("[") or body.startswith("{"):
        try:
            parsed = json.loads(body)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            parsed = parsed.get("cookies") if isinstance(parsed.get("cookies"), list) else [parsed]
        out = {}
        for item in parsed if isinstance(parsed, list) else []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if name:
                out[name] = str(item.get("value") or "")
        return out
    out = {}
    for line in body.splitlines():
        raw = line.strip()
        if not raw:
            continue
        if raw.startswith("#"):
            # `#HttpOnly_.x.com` is a real record, every other comment is not.
            if not raw.startswith("#HttpOnly_"):
                continue
            raw = raw[len("#HttpOnly_"):]
        parts = raw.split("\t")
        if len(parts) < 7:
            continue
        name, value = parts[5].strip(), parts[6].strip()
        if name:
            out[name] = value
    return out


def _cookie_file_row(conn):
    """Newest non-deleted upload in the `cookies` folder whose name says ghost."""
    try:
        rows = conn.execute(
            "SELECT u.* FROM file_uploads u "
            "JOIN file_folders f ON f.id = u.folder_id "
            "WHERE u.deleted_at IS NULL AND f.deleted_at IS NULL "
            "AND LOWER(f.name) = ? "
            "ORDER BY COALESCE(u.updated_at, u.created_at) DESC",
            (COOKIE_FOLDER,)).fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        if COOKIE_NAME_KEY in (row["original_name"] or "").lower():
            if (row["size_bytes"] or 0) > _COOKIE_MAX_BYTES:
                continue
            return row
    return None


def cookie_source_fingerprint(row):
    if row is None:
        return ""
    return "%s|%s|%s" % (row["stored_name"],
                         row["updated_at"] or row["created_at"] or "",
                         row["size_bytes"] or 0)


def observer_file_status(conn=None):
    """What the dashboard needs to explain the observer's provenance."""
    own = conn is None
    conn = conn or db()
    try:
        row = _cookie_file_row(conn)
        if row is None:
            return {"present": False, "name": "", "uploaded_at": "",
                    "fingerprint": "", "reason": "no cookie file uploaded"}
        return {"present": True, "name": row["original_name"],
                "uploaded_at": row["updated_at"] or row["created_at"] or "",
                "fingerprint": cookie_source_fingerprint(row), "reason": ""}
    finally:
        if own:
            conn.close()


def _observer_from_cookie_file(conn=None):
    """Build the observer from the uploaded jar, or None with a stored reason."""
    own = conn is None
    conn = conn or db()
    try:
        return _cookie_file_observer(conn)
    finally:
        # The reason we just stored is this function's own business, and it
        # ends here. Callers go on to log (which opens a SECOND connection) or
        # to sleep; either one with our write still pending would pin SQLite's
        # single writer slot and take the whole database read-only for every
        # other thread in the process.
        try:
            conn.commit()
        except sqlite3.Error:
            pass
        if own:
            conn.close()


def _cookie_file_observer(conn):
    row = _cookie_file_row(conn)
    if row is None:
        set_setting("observer_source_error",
                    "no cookie file named *%s* in the '%s' folder"
                    % (COOKIE_NAME_KEY, COOKIE_FOLDER), conn=conn)
        return None
    reader = CTX.get("read_upload")
    if not callable(reader):
        set_setting("observer_source_error",
                    "storage reader unavailable", conn=conn)
        return None
    try:
        text = reader(row, _COOKIE_MAX_BYTES)
    except Exception as exc:
        set_setting("observer_source_error",
                    redact("cookie file unreadable: %s" % type(exc).__name__),
                    conn=conn)
        return None
    jar = parse_cookie_file(text)
    token, ct0 = jar.get("auth_token", "").strip(), jar.get("ct0", "").strip()
    if not (token and ct0):
        missing = ", ".join(n for n in ("auth_token", "ct0") if not jar.get(n))
        set_setting("observer_source_error",
                    "cookie file is missing %s — export again while logged in"
                    % missing, conn=conn)
        return None
    observer = Observer("ghostfile", auth_token=token, ct0=ct0, kind="authed")
    # `twid` is `u%3D<numeric id>`; it identifies the observer for free, so
    # self-exclusion works before any API call is spent.
    twid = urllib.parse.unquote(jar.get("twid", "") or "")
    if twid.startswith("u="):
        observer.x_user_id = twid[2:].strip('"')
    observer.source_fingerprint = cookie_source_fingerprint(row)
    set_setting("observer_source_error", "", conn=conn)
    set_setting("observer_source_fingerprint", observer.source_fingerprint,
                conn=conn)
    return observer


def load_observers(conn=None):
    """Uploaded cookie file first, env second — and none of them without a proxy.

    The env path stays because it costs nothing and keeps the module testable
    and portable; in production the file is what the owner actually touches.

    The proxy gate is applied HERE, to every session however it was built, so
    there is no second door. When it refuses, this returns an empty list and the
    monitor simply has no observer — which downstream already knows how to
    handle (it stops and says so) and which is the only acceptable outcome: the
    alternative is reading X from the server's own address.
    """
    observers = []
    if CTX.get("db_path"):
        try:
            from_file = _observer_from_cookie_file(conn=conn)
            if from_file is not None:
                observers.append(from_file)
        except Exception as exc:
            _log("ghost monitor: cookie-file observer failed: %s" % type(exc).__name__)
    existing = {o.id for o in observers}
    for observer in _parse_observer_env():
        if observer.id not in existing:
            observers.append(observer)
    if not observers or not CTX.get("db_path"):
        return observers
    proxy, reason = proxy_gate(conn=conn)
    if reason:
        try:
            set_setting("observer_source_error", reason, conn=conn)
        except Exception:
            pass
        return []
    kept = []
    for observer in observers:
        # The last line of defence. `open()` refuses to send when this is set
        # and no opener exists, so a session that somehow reached a request
        # without its proxy errors out instead of leaking the server's IP.
        observer.requires_proxy = True
        try:
            observer.set_proxy(proxy)
        except ValueError as exc:
            _log("ghost monitor: observer proxy rejected: %s" % exc)
            continue
        if not observer.proxy:
            continue
        kept.append(observer)
    if not kept:
        try:
            set_setting("observer_source_error",
                        "پروکسی ناظر اعمال نشد — هیچ نشستی روشن نمی‌شود",
                        conn=conn)
        except Exception:
            pass
    return kept


class ObserverPool:
    """Rotation + cooldown across observers. Health is tracked per observer and
    separately from account health: an observer going down must never move an
    account toward GHOST_BANNED."""

    def __init__(self, observers=None):
        self._explicit = observers is not None
        self._observers = list(observers) if observers is not None else load_observers()
        self._guest = self._build_guest()
        self._lock = threading.RLock()
        self._cooldown = {}
        self._verified = set()
        self._gate = self._observers[0].proxy if self._observers else ""

    def _build_guest(self):
        """The logged-out session — behind the SAME exit, or not at all.

        `XAdapter._call` falls back to the guest for every `guest_ok=True`
        operation, and `fetch_tweet_syndication` falls back to it too. A guest
        that went out directly would therefore be a hole straight through to the
        server's own IP: logged out, but from the same address that a moment
        earlier carried the observer's logged-in session, asking about the same
        thread. Both callers already handle `None`, and they turn it into a
        loud "no observer" error — which is the right answer when there is no
        working exit.
        """
        if not CTX.get("db_path"):
            return Observer("guest", kind="guest") if self._explicit else None
        proxy, reason = proxy_gate()
        if reason or not proxy:
            return None
        guest = Observer("guest", kind="guest")
        guest.requires_proxy = True
        try:
            guest.set_proxy(proxy)
        except ValueError:
            return None
        return guest if guest.proxy else None

    def refresh(self, conn=None):
        """Pick up a freshly uploaded cookie jar without a restart.

        The owner's fix for a dead session is to re-export and re-upload; that
        must take effect on the next cycle, not the next deploy. A changed
        fingerprint also clears the cooldown and the verified cache, so a session
        parked in a 1-hour auth backoff becomes usable again immediately.
        """
        if self._explicit:
            return False
        current = next((o for o in self._observers if o.id == "ghostfile"), None)
        try:
            fingerprint = cookie_source_fingerprint(_cookie_file_row(conn or db()))
        except Exception:
            return False
        # The exit is watched here too, not only the cookie jar: changing the
        # proxy in the panel, or the watchdog finding it dead, has to take
        # effect on the next cycle rather than the next restart. One key stands
        # for the whole gate, so both directions are covered — newly configured,
        # and newly refused.
        try:
            wanted, refused = proxy_gate(conn=conn)
        except Exception:
            wanted, refused = "", ""
        gate = "off" if refused else wanted
        if current is not None and current.source_fingerprint == fingerprint \
                and gate == self._gate:
            return False
        self._gate = gate
        self._observers = load_observers(conn=conn)
        self._guest = self._build_guest()
        with self._lock:
            self._cooldown.pop("ghostfile", None)
        self._verified.discard("ghostfile")
        _log("ghost monitor: observer session reloaded")
        return True

    @property
    def guest(self):
        return self._guest

    def has_authed(self):
        return any(o.is_authed for o in self._observers)

    def all_ids(self):
        return [o.id for o in self._observers]

    def available(self, exclude=()):
        now = _now()
        return [o for o in self._observers
                if o.is_authed and o.id not in exclude
                and self._cooldown.get(o.id, 0) <= now]

    def pick(self, exclude=()):
        candidates = self.available(exclude=exclude)
        if not candidates:
            return None
        # Least-recently-penalised first keeps a flaky session from hogging.
        return min(candidates, key=lambda o: self._cooldown.get(o.id, 0))

    def penalise(self, observer, category, retry_after=0, conn=None):
        """Back off an observer that hit a rate limit, challenge or 5xx."""
        base = {E_RATE_LIMIT: 900, E_AUTH: 3600, E_HTTP_5XX: 300,
                E_NETWORK: 120}.get(category, 60)
        wait = max(base, int(retry_after or 0))
        with self._lock:
            self._cooldown[observer.id] = _now() + wait
        _record_observer(observer.id, "cooldown", error=category,
                         cooldown_until=_now() + wait, conn=conn)

    def mark_ok(self, observer, conn=None):
        with self._lock:
            self._cooldown.pop(observer.id, None)
        _record_observer(observer.id, "ok", screen_name=observer.screen_name,
                         conn=conn)

    def verify(self, observer, monitored_keys=()):
        """Confirm the session is alive and learn who it belongs to.

        Being a monitored account is NOT disqualifying by itself — an account
        only has to be excluded from judging ITSELF, which `is_self_for` handles
        per target. That distinction is what lets working accounts double as
        observers for each other later without a rewrite.
        """
        if observer.id in self._verified:
            return True
        # The old /1.1/account/verify_credentials.json is retired (404 on
        # current X). GraphQL `Viewer` is the live equivalent: it answers only
        # for a real session, so a successful call IS the proof of auth.
        adapter = XAdapter(self)
        if not adapter._qid("qid_viewer"):
            refresh_query_ids(observer, force=True)
            adapter = XAdapter(self)
        if not adapter._qid("qid_viewer"):
            _record_observer(observer.id, "unknown",
                             error="viewer query id unavailable")
            return False
        try:
            data = adapter._call("Viewer", {"withCommunitiesMemberships": False},
                                 _USER_FEATURES, observer)
        except ObserverError as exc:
            self.penalise(observer, exc.category)
            if exc.category == E_AUTH:
                # A dead cookie is unambiguous and, with a single observer, it
                # blinds the whole monitor — say so immediately.
                _record_observer(observer.id, "disabled", error="auth",
                                 screen_name=observer.screen_name)
                notify_observer_down(observer.id, exc.message)
            return False
        result = ((((data or {}).get("data") or {}).get("viewer") or {})
                  .get("user_results") or {}).get("result") or {}
        rest_id = str(result.get("rest_id") or "")
        if not rest_id:
            # A logged-out session still returns 200 with an empty viewer.
            self.penalise(observer, E_AUTH)
            _record_observer(observer.id, "disabled", error="auth",
                             screen_name=observer.screen_name)
            notify_observer_down(observer.id, "session is not logged in")
            return False
        name = str((result.get("legacy") or {}).get("screen_name") or "")
        observer.screen_name = name or observer.screen_name
        observer.x_user_id = rest_id
        self._verified.add(observer.id)
        _record_observer(observer.id, "ok", screen_name=observer.screen_name)
        return True

    @staticmethod
    def is_self_for(observer, account):
        """An account can never be its own neutral observer.

        Matched on the numeric X user id when known (survives a rename), with
        the handle as a fallback for a session whose id we could not resolve.
        """
        target_id = str((account or {}).get("x_user_id") or "")
        if observer.x_user_id and target_id:
            return observer.x_user_id == target_id
        if observer.screen_name:
            return normalize_handle(observer.screen_name) == \
                (account or {}).get("account_key")
        return False


def _record_observer(observer_id, state, screen_name=None, error=None,
                     cooldown_until=None, conn=None):
    """Book-keeping only. NEVER let it block the probe that called it.

    This used to open its own connection unconditionally. When the caller
    already held an open write transaction — which `observer_relation` leaves
    behind on every check — the second connection sat on SQLite's 15-second
    busy timeout and then gave up. That single line was costing ~15s per
    account, roughly 8 minutes of every cycle, and it looked exactly like "X is
    slow".
    """
    own = conn is None
    if own:
        try:
            conn = db(timeout=2)
        except Exception:
            return
    try:
        now, now_iso = _now(), _now_iso()
        conn.execute(
            "INSERT INTO twitter_ghost_monitor_observers "
            "(observer_id, state, screen_name, last_ok_at, last_error_at, "
            " last_error, fail_streak, cooldown_until, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(observer_id) DO UPDATE SET "
            "  state=excluded.state, "
            "  screen_name=COALESCE(excluded.screen_name, screen_name), "
            "  last_ok_at=CASE WHEN excluded.state='ok' THEN excluded.last_ok_at "
            "                  ELSE last_ok_at END, "
            "  last_error_at=CASE WHEN excluded.state='ok' THEN last_error_at "
            "                     ELSE excluded.last_error_at END, "
            "  last_error=CASE WHEN excluded.state='ok' THEN '' "
            "                  ELSE excluded.last_error END, "
            "  fail_streak=CASE WHEN excluded.state='ok' THEN 0 "
            "                   ELSE fail_streak + 1 END, "
            "  cooldown_until=excluded.cooldown_until, "
            "  updated_at=excluded.updated_at",
            (observer_id, state, screen_name,
             now if state == "ok" else None,
             None if state == "ok" else now,
             redact(error or "")[:120], 0 if state == "ok" else 1,
             float(cooldown_until or 0), now_iso))
        if own:
            conn.commit()
    except sqlite3.Error:
        pass
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# X adapters — every unofficial-endpoint detail is confined below this line
# ---------------------------------------------------------------------------

_GQL_BASE = "https://api.x.com/graphql"

_TWEET_FEATURES = {
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "tweetypie_unmention_optimization_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": False,
    "tweet_awards_web_tipping_enabled": False,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "responsive_web_media_download_video_enabled": False,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}

_USER_FEATURES = {
    "hidden_profile_likes_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "subscriptions_verification_info_verified_since_enabled": True,
    "highlights_tweets_tab_ui_enabled": True,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
}


def _gql_url(query_id, name, variables, features=None):
    parts = ["variables=" + urllib.parse.quote(json.dumps(variables,
                                                          separators=(",", ":")))]
    if features is not None:
        parts.append("features=" + urllib.parse.quote(
            json.dumps(features, separators=(",", ":"))))
    return "%s/%s/%s?%s" % (_GQL_BASE, query_id, name, "&".join(parts))


# Operation name -> the settings key that stores its query id.
_QID_KEYS = {
    "UserByScreenName": "qid_user_by_screen_name",
    "TweetResultByRestId": "qid_tweet_result_by_rest_id",
    "TweetDetail": "qid_tweet_detail",
    "UserRepliesTimeline": "qid_user_replies_timeline",
    "UserTweetsAndReplies": "qid_user_tweets_and_replies",
    "UserTweets": "qid_user_tweets",
    "Viewer": "qid_viewer",
}
_QID_REFRESH_MIN_INTERVAL = 3600
_QID_BUNDLE_LIMIT = 8

_QID_PATTERNS = (
    re.compile(rb'queryId:"([A-Za-z0-9_\-]{16,26})",operationName:"([A-Za-z0-9]+)"'),
    re.compile(rb'operationName:"([A-Za-z0-9]+)",queryId:"([A-Za-z0-9_\-]{16,26})"'),
)


def refresh_query_ids(observer, conn=None, force=False):
    """Re-read the current GraphQL query ids from the logged-in web bundle.

    Stale query ids are THE failure mode of every unofficial X client: X rotates
    them and each endpoint starts answering 404, which looks exactly like
    "everything is broken". Rather than hardcode a list that rots, the monitor
    reads what the real web app is using right now and caches it.

    The HTML shell must be fetched as a browser would — cookies only. Sending
    the API bearer/csrf headers to x.com/home returns 401.
    """
    if observer is None or not observer.is_authed:
        return {}
    own = conn is None
    conn = conn or db()
    try:
        if not force:
            try:
                last = float(get_setting("query_id_refreshed_at", "0", conn=conn) or 0)
            except (TypeError, ValueError):
                last = 0.0
            if _now() - last < _QID_REFRESH_MIN_INTERVAL:
                return {}
        set_setting("query_id_refreshed_at", str(_now()), conn=conn)
        # Commit the stamp BEFORE the crawl, not with the results after it.
        # Everything below is network work that routinely takes ten to fifteen
        # seconds, and SQLite has exactly one writer slot for the whole file:
        # holding this write open across it takes the database read-only for
        # the bot, both monitors and the files app for the entire crawl. The
        # stamp is also a rate limiter, so writing it early is what actually
        # stops a second thread starting the same crawl alongside this one.
        if own:
            conn.commit()
        api = observer.headers()
        head = {"User-Agent": api["User-Agent"], "Cookie": api["Cookie"],
                "Accept": "text/html,application/xhtml+xml,*/*",
                "Accept-Language": "en-US,en;q=0.9"}

        def fetch(url):
            # Through the observer, not the process: the query-id crawl loads
            # x.com's own shell and bundles WITH this account's cookie on it,
            # so it has to leave from the same address as its reads do.
            req = urllib.request.Request(url, headers=head)
            with observer.open(req) as resp:
                return resp.read()

        try:
            shell = fetch("https://x.com/home")
        except Exception as exc:
            _log("ghost monitor: query-id refresh could not load the shell: %s"
                 % type(exc).__name__)
            return {}
        bundles = set(re.findall(
            rb'https://abs\.twimg\.com/responsive-web/client-web[a-z\-]*/[A-Za-z0-9_\.\-]+\.js',
            shell))
        bundles |= set(re.findall(
            rb'https://abs\.twimg\.com/x-web/[A-Za-z0-9_\.\-/]+\.js', shell))
        found, seen, queue = {}, set(), [b.decode() for b in bundles]
        while queue and len(seen) < _QID_BUNDLE_LIMIT:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            try:
                body = fetch(url)
            except Exception:
                continue
            for index, pattern in enumerate(_QID_PATTERNS):
                for match in pattern.finditer(body):
                    name = match.group(2 if index == 0 else 1).decode()
                    qid = match.group(1 if index == 0 else 2).decode()
                    if name in _QID_KEYS:
                        found[name] = qid
        changed = {}
        for name, qid in found.items():
            key = _QID_KEYS[name]
            if get_setting(key, "", conn=conn) != qid:
                set_setting(key, qid, conn=conn)
                changed[name] = qid
        if own:
            conn.commit()
        if changed:
            _log("ghost monitor: refreshed %d GraphQL query ids" % len(changed))
        return changed
    finally:
        if own:
            conn.close()


class XAdapter:
    """Everything that knows the shape of an unofficial X response.

    Scheduler, classifier, state machine, UI and DB never touch a raw payload —
    when X changes a schema only this class needs a fix.
    """

    def __init__(self, pool, settings=None):
        self.pool = pool
        self.settings = settings or settings_snapshot()
        self._refreshed = False

    def _qid(self, key):
        return self.settings.get(key) or DEFAULT_SETTINGS[key]

    def _call(self, operation, variables, features, observer, guest_ok=False):
        """One GraphQL call with automatic recovery from a rotated query id.

        A 404 on a GraphQL path means the id moved, not that the object is gone,
        so the adapter re-reads the ids once per instance and retries. Without
        this, an X release silently turns every account into MONITOR_ERROR.
        """
        key = _QID_KEYS[operation]
        caller = observer or (self.pool.guest if guest_ok else None)
        if caller is None:
            raise ObserverError(E_OBSERVER_UNCONFIGURED, "no observer for %s" % operation)
        url = _gql_url(self._qid(key), operation, variables, features)
        try:
            return caller.get_json(url)
        except ObserverError as exc:
            if exc.category != E_SCHEMA or self._refreshed:
                raise
            self._refreshed = True
            authed = observer if (observer and observer.is_authed) else self.pool.pick()
            changed = refresh_query_ids(authed)
            if not changed:
                raise
            self.settings.update({_QID_KEYS[n]: q for n, q in changed.items()})
            return caller.get_json(
                _gql_url(self._qid(key), operation, variables, features))

    # -- profile -----------------------------------------------------------

    def lookup_user(self, handle, observer=None):
        """Guest-capable. Returns {'id','screen_name','protected','ok','reason'}."""
        data = self._call("UserByScreenName",
                          {"screen_name": handle.lstrip("@"),
                           "withSafetyModeUserFields": True},
                          _USER_FEATURES, observer, guest_ok=True)
        node = ((data or {}).get("data") or {}).get("user") or {}
        result = node.get("result") or {}
        typename = result.get("__typename") or ""
        if typename == "UserUnavailable" or not result:
            reason = str(result.get("reason") or "unavailable").lower()
            return {"ok": False, "reason": reason, "id": None,
                    "screen_name": handle, "protected": False}
        legacy = result.get("legacy") or {}
        # The relationship fields are only meaningful when an AUTHENTICATED
        # observer asked — a guest is nobody, so they come back false.
        # Everything below `legacy` arrives in the SAME response, so the
        # profile numbers cost nothing extra. They are what «پیشنهاد ارتقا»
        # reads through the account's OWN session: followers against the
        # cold-start cap, a pinned post to check for a bad link, whether the
        # avatar and banner exist at all.
        def _count(key):
            try:
                return int(legacy.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        pinned = legacy.get("pinned_tweet_ids_str") or []
        return {"ok": True, "reason": "",
                "id": str(result.get("rest_id") or ""),
                "screen_name": str(legacy.get("screen_name") or handle),
                "protected": bool(legacy.get("protected")),
                "statuses": _count("statuses_count"),
                "followers": _count("followers_count"),
                "friends": _count("friends_count"),
                "favourites": _count("favourites_count"),
                "media": _count("media_count"),
                "listed": _count("listed_count"),
                "created_at": _parse_x_time(legacy.get("created_at")),
                "description": str(legacy.get("description") or "")[:600],
                "has_avatar": "default_profile_image" not in str(
                    legacy.get("profile_image_url_https") or "x"),
                "has_banner": bool(legacy.get("profile_banner_url")),
                "pinned_tweet_id": str(pinned[0]) if pinned else "",
                "following": bool(legacy.get("following")),
                "followed_by": bool(legacy.get("followed_by")),
                "blocking": bool(legacy.get("blocking")),
                "blocked_by": bool(legacy.get("blocked_by"))}

    # -- direct post visibility -------------------------------------------

    def fetch_tweet(self, tweet_id, observer=None):
        """Guest-capable direct fetch. Returns None when the neutral observer
        genuinely cannot see the post (deleted/protected/withheld)."""
        data = self._call("TweetResultByRestId",
                          {"tweetId": str(tweet_id), "withCommunity": False,
                           "includePromotedContent": False, "withVoice": False},
                          _TWEET_FEATURES, observer, guest_ok=True)
        result = (((data or {}).get("data") or {}).get("tweetResult")
                  or {}).get("result")
        return _normalize_tweet(result)

    def fetch_tweet_syndication(self, tweet_id):
        """Independent second transport for direct visibility. Used to break a
        tie when the GraphQL path errors, so one flaky endpoint cannot invent a
        DIRECT_NOT_VISIBLE."""
        url = ("https://cdn.syndication.twimg.com/tweet-result"
               "?id=%s&lang=en&token=a" % urllib.parse.quote(str(tweet_id)))
        # Routed through a session, not sent from the box. This used to go
        # direct on the argument that it carries no cookie and names no
        # account — but it does name a POST, and asking about that post from
        # the server's address, seconds after a proxied session read the same
        # thread, ties the two together. "Everywhere means everywhere": if no
        # session will carry it, it does not go.
        carrier = self.pool.pick() if self.pool else None
        if carrier is None and self.pool is not None:
            carrier = self.pool.guest
        if carrier is None:
            raise ObserverError(E_OBSERVER_UNCONFIGURED,
                                "no observer to carry the syndication read")
        req = urllib.request.Request(url,
                                     headers={"User-Agent": carrier.user_agent})
        try:
            with carrier.open(req, timeout=_HTTP_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise ObserverError(_http_category(exc.code), "syndication %s" % exc.code)
        except Exception as exc:
            raise ObserverError(E_NETWORK, "syndication %s" % type(exc).__name__)
        if not isinstance(payload, dict) or not payload.get("id_str"):
            return None
        return {"id": str(payload.get("id_str")),
                "author_id": str(((payload.get("user") or {}).get("id_str")) or ""),
                "author": str(((payload.get("user") or {}).get("screen_name")) or ""),
                "conversation_id": str(payload.get("conversation_id_str")
                                       or payload.get("id_str")),
                "parent_id": str(payload.get("in_reply_to_status_id_str") or ""),
                "created_at": _parse_x_time(payload.get("created_at")),
                "text_len": len(str(payload.get("text") or "")),
                "reply_count": int(payload.get("conversation_count") or 0)}

    # -- reply discovery (authenticated observer required) -----------------

    def recent_replies(self, user_id, observer, limit=40):
        variables = {"userId": str(user_id), "count": int(limit),
                     "includePromotedContent": False, "withCommunity": True,
                     "withVoice": True, "withV2Timeline": True}
        try:
            data = self._call("UserRepliesTimeline", variables,
                              _TWEET_FEATURES, observer)
        except ObserverError as exc:
            if exc.category != E_SCHEMA:
                raise
            # Older deployments (and any future rename) fall back to the
            # historical operation rather than reporting the account untestable.
            data = self._call("UserTweetsAndReplies", variables,
                              _TWEET_FEATURES, observer)
        instructions = _timeline_instructions(
            data, ("user", "result", "timeline_v2", "timeline", "instructions"))
        if instructions is None:
            instructions = _timeline_instructions(
                data, ("user", "result", "timeline", "timeline", "instructions"))
        if instructions is None:
            raise ObserverError(E_SCHEMA, "timeline instructions missing")
        tweets, seen = [], set()
        for entry in _iter_entries(instructions):
            # A Replies-tab module carries the parent post next to the account's
            # own reply. The parent's reply_count is the cheapest possible
            # estimate of how crowded that thread is, so grab it here rather
            # than spending an extra request per candidate later.
            nodes = [_normalize_tweet(n) for n in _entry_tweets(entry)]
            nodes = [n for n in nodes if n]
            sizes = {n["id"]: n.get("reply_count") for n in nodes}
            for tweet in nodes:
                # Only the account's OWN replies are evidence.
                if not tweet.get("parent_id"):
                    continue
                if str(tweet.get("author_id")) != str(user_id):
                    continue
                if tweet["id"] in seen:
                    continue
                seen.add(tweet["id"])
                tweet["parent_reply_count"] = sizes.get(tweet["parent_id"])
                tweets.append(tweet)
        return tweets

    # -- conversation thread (authenticated observer required) -------------

    def conversation(self, focal_tweet_id, observer, cursor=None):
        variables = {"focalTweetId": str(focal_tweet_id),
                     "with_rux_injections": False,
                     "includePromotedContent": False, "withCommunity": True,
                     "withQuickPromoteEligibilityTweetFields": True,
                     "withBirdwatchNotes": False, "withVoice": False,
                     "withV2Timeline": True}
        if cursor:
            variables["cursor"] = cursor
            variables["referrer"] = "tweet"
        data = self._call("TweetDetail", variables, _TWEET_FEATURES, observer)
        instructions = _timeline_instructions(
            data, ("threaded_conversation_with_injections_v2", "instructions"))
        if instructions is None:
            raise ObserverError(E_SCHEMA, "conversation instructions missing")
        focal = str(focal_tweet_id)
        ids, reply_ids, cursors, bottom, total = set(), set(), [], None, None
        for entry in _iter_entries(instructions):
            content = entry.get("content") or {}
            item = content.get("itemContent") or {}
            # The Bottom cursor is the only one that walks the conversation
            # forward. X puts it on `content` for standalone cursor entries and
            # on `content.itemContent` inside modules; sibling ShowMoreThreads
            # cursors expand one sub-thread and were previously mixed into the
            # same queue, which produced page after page of nothing.
            kind = str(content.get("cursorType")
                       or item.get("cursorType") or "").lower()
            value = content.get("value") or item.get("value")
            if value:
                if kind == "bottom":
                    bottom = str(value)
                elif kind:
                    cursors.append(str(value))
            for node in _entry_tweets(entry):
                tweet = _normalize_tweet(node)
                if not tweet:
                    continue
                ids.add(tweet["id"])
                if tweet["id"] == focal:
                    total = tweet.get("reply_count")
                elif tweet.get("parent_id"):
                    # Only actual replies count toward coverage; the focal post
                    # and any ancestor chain would inflate it past 100%.
                    reply_ids.add(tweet["id"])
        return {"tweet_ids": ids, "reply_ids": reply_ids, "cursors": cursors,
                "bottom": bottom, "thread_size": total}


def _timeline_instructions(data, path):
    node = ((data or {}).get("data") or {})
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
        if node is None:
            return None
    return node if isinstance(node, list) else None


def _iter_entries(instructions):
    for instruction in instructions or []:
        if not isinstance(instruction, dict):
            continue
        for entry in (instruction.get("entries") or []):
            if isinstance(entry, dict):
                yield entry
        entry = instruction.get("entry")
        if isinstance(entry, dict):
            yield entry


def _entry_tweet(entry):
    content = (entry or {}).get("content") or {}
    return _deep_tweet(content.get("itemContent") or {})


def _entry_tweets(entry):
    """Every tweet an entry carries, including module items.

    The Replies tab does not return flat entries: each one is a
    TimelineTimelineModule holding the parent post and the account's reply as
    `content.items[]`. Reading only `content.itemContent` finds nothing at all,
    which looks exactly like "this account has no replies".
    """
    content = (entry or {}).get("content") or {}
    tweet = _deep_tweet(content.get("itemContent") or {})
    if tweet:
        yield tweet
    for item in (content.get("items") or []):
        sub = ((item or {}).get("item") or {}).get("itemContent") or {}
        sub_tweet = _deep_tweet(sub)
        if sub_tweet:
            yield sub_tweet


def _deep_tweet(item_content):
    result = ((item_content or {}).get("tweet_results") or {}).get("result")
    if isinstance(result, dict) and result.get("__typename") == "TweetWithVisibilityResults":
        result = result.get("tweet") or result
    return result


def _normalize_tweet(result):
    """GraphQL tweet node -> flat dict, or None when it is not a usable tweet."""
    if not isinstance(result, dict):
        return None
    if result.get("__typename") == "TweetWithVisibilityResults":
        result = result.get("tweet") or {}
    if result.get("__typename") == "TweetTombstone":
        return None
    legacy = result.get("legacy") or {}
    tweet_id = str(result.get("rest_id") or legacy.get("id_str") or "")
    if not tweet_id:
        return None
    user = ((result.get("core") or {}).get("user_results") or {}).get("result") or {}
    user_legacy = user.get("legacy") or {}
    # `views` is a SIBLING of `legacy` and its count arrives as a string; it is
    # the impressions number X shows under a post. Reach collapse on an
    # account's own replies is the earliest thing an outside observer can see
    # of a deboost, so it is captured here and trended in assess_risk().
    views = _views_or_unknown((result.get("views") or {}).get("count"))
    return {"id": tweet_id,
            "author_id": str(legacy.get("user_id_str") or user.get("rest_id") or ""),
            "author": str(user_legacy.get("screen_name") or ""),
            "conversation_id": str(legacy.get("conversation_id_str") or tweet_id),
            "parent_id": str(legacy.get("in_reply_to_status_id_str") or ""),
            "parent_author": str(legacy.get("in_reply_to_screen_name") or ""),
            "created_at": _parse_x_time(legacy.get("created_at")),
            "text_len": len(str(legacy.get("full_text") or "")),
            "reply_count": int(legacy.get("reply_count") or 0),
            # -1 means "X did not tell us", which must never be read as zero.
            "views": views,
            "likes": int(legacy.get("favorite_count") or 0),
            "retweets": int(legacy.get("retweet_count") or 0),
            "quotes": int(legacy.get("quote_count") or 0),
            "own_reply_count": int(legacy.get("reply_count") or 0),
            "protected": bool(user_legacy.get("protected"))}


def _parse_x_time(value):
    """'Tue Mar 21 20:50:14 +0000 2006' -> epoch seconds."""
    if not value:
        return 0.0
    try:
        return datetime.strptime(str(value), "%a %b %d %H:%M:%S %z %Y").timestamp()
    except (ValueError, TypeError):
        pass
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


# ---------------------------------------------------------------------------
# Observer <-> account relationship
# ---------------------------------------------------------------------------

NEUTRAL_RELATION = {"following": 0, "followed_by": 0, "blocking": 0,
                    "blocked_by": 0, "known": 0}


def observer_relation(conn, adapter, observer, account_key, handle, force=False):
    """How this observer stands toward this account, cached with a TTL.

    Costs one authenticated call per pair per day, which is noise next to the
    per-cycle probe traffic, and it is the only thing standing between a block
    relationship and a fabricated ghost ban.
    """
    ttl = get_int("relation_ttl_hours", conn=conn) * 3600
    if not force:
        row = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_relations "
            "WHERE observer_id=? AND account_key=?",
            (observer.id, account_key)).fetchone()
        if row is not None and (_now() - float(row["checked_at"] or 0)) < ttl:
            return {"following": int(row["following"]),
                    "followed_by": int(row["followed_by"]),
                    "blocking": int(row["blocking"]),
                    "blocked_by": int(row["blocked_by"]), "known": 1}
    try:
        profile = adapter.lookup_user(handle, observer=observer)
    except ObserverError:
        # Unknown relationship is not an error in itself; the caller still gets
        # a usable (neutral, unknown) answer and the probe continues.
        return dict(NEUTRAL_RELATION)
    if not profile.get("ok"):
        return dict(NEUTRAL_RELATION)
    relation = {"following": int(bool(profile.get("following"))),
                "followed_by": int(bool(profile.get("followed_by"))),
                "blocking": int(bool(profile.get("blocking"))),
                "blocked_by": int(bool(profile.get("blocked_by"))), "known": 1}
    try:
        conn.execute(
            "INSERT INTO twitter_ghost_monitor_relations "
            "(observer_id, account_key, following, followed_by, blocking, "
            " blocked_by, checked_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(observer_id, account_key) DO UPDATE SET "
            "  following=excluded.following, followed_by=excluded.followed_by, "
            "  blocking=excluded.blocking, blocked_by=excluded.blocked_by, "
            "  checked_at=excluded.checked_at",
            (observer.id, account_key, relation["following"],
             relation["followed_by"], relation["blocking"],
             relation["blocked_by"], _now()))
        # Commit immediately: leaving this write open held a RESERVED lock for
        # the rest of the probe and blocked every other writer behind it.
        conn.commit()
    except sqlite3.Error:
        pass
    return relation


def relation_blocks_view(relation):
    return bool((relation or {}).get("blocking") or (relation or {}).get("blocked_by"))


def biased_accounts(conn=None):
    """Accounts whose only observer follows them — the follows worth removing."""
    own = conn is None
    conn = conn or db()
    try:
        return conn.execute(
            "SELECT s.account_number, s.handle, s.state, s.confidence, r.observer_id "
            "FROM twitter_ghost_monitor_state s "
            "JOIN twitter_ghost_monitor_relations r ON r.account_key = s.account_key "
            "WHERE s.archived=0 AND r.following=1 "
            "ORDER BY COALESCE(s.account_number, 999999)").fetchall()
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Reply selection
# ---------------------------------------------------------------------------

def select_replies(tweets, account_key, settings=None, now=None):
    """Pick the small set of recent public replies worth probing.

    Preference order encodes what makes a reply *useful evidence*: it must be
    old enough for X to have indexed it, young enough to still be in the
    conversation, and ideally spread across different parent authors so one
    hostile or deleted thread cannot dominate the verdict.
    """
    settings = settings or settings_snapshot()
    now = _now() if now is None else now
    min_age = int(float(settings.get("min_reply_age_minutes",
                                     DEFAULT_SETTINGS["min_reply_age_minutes"]))) * 60
    max_age = int(float(settings.get("max_reply_age_days",
                                     DEFAULT_SETTINGS["max_reply_age_days"]))) * 86400
    limit = int(float(settings.get("max_replies", DEFAULT_SETTINGS["max_replies"])))

    eligible = []
    for tweet in tweets or []:
        if not isinstance(tweet, dict) or not tweet.get("id"):
            continue
        if not tweet.get("parent_id"):
            continue                      # a root post proves nothing about threads
        created = float(tweet.get("created_at") or 0)
        age = now - created if created else None
        if age is None or age < min_age or age > max_age:
            continue
        self_reply = normalize_handle(tweet.get("parent_author")) == account_key
        try:
            crowd = int(tweet.get("parent_reply_count") or 0)
        except (TypeError, ValueError):
            crowd = 0
        eligible.append({"tweet": tweet, "self_reply": self_reply,
                         "parent_author": normalize_handle(tweet.get("parent_author")),
                         "conversation": tweet.get("conversation_id") or tweet["id"],
                         "created": created,
                         "crowd": crowd or 10 ** 9})

    # Quietest threads first, newest first within each size band. A reply in a
    # 20-reply conversation gives a conclusive answer in one request; the same
    # reply in a 2,685-reply giveaway gives nothing however long we look,
    # because X shows nobody the whole thread. Banding by order of magnitude
    # rather than exact count keeps recency mattering between comparable
    # threads instead of always dragging up the single quietest old reply.
    def band(crowd):
        return len(str(max(1, int(crowd))))

    eligible.sort(key=lambda item: (item["self_reply"], band(item["crowd"]),
                                    -item["created"]))
    picked, seen_conv, seen_parent = [], set(), set()
    for item in eligible:
        if item["conversation"] in seen_conv:
            continue
        if item["parent_author"] and item["parent_author"] in seen_parent:
            continue
        seen_conv.add(item["conversation"])
        if item["parent_author"]:
            seen_parent.add(item["parent_author"])
        picked.append(item["tweet"])
        if len(picked) >= limit:
            break
    if len(picked) < limit:
        # Second pass: relax the distinct-parent rule rather than return too
        # little evidence — duplicates are still better than a blind guess.
        chosen = {t["id"] for t in picked}
        for item in eligible:
            if item["tweet"]["id"] in chosen:
                continue
            picked.append(item["tweet"])
            chosen.add(item["tweet"]["id"])
            if len(picked) >= limit:
                break
    return picked


def reply_pool_diagnosis(tweets, account_key, settings=None, now=None):
    """Why select_replies() came back empty, in words the owner can act on.

    "Not enough data yet" is the most confusing thing this monitor can say, and
    the commonest cause is simply that the replies are newer than
    min_reply_age_minutes — X has not indexed them into the conversation yet,
    so probing now would measure nothing (or worse, read as an absence). The
    owner posts fresh replies, re-checks immediately, is told "not enough data"
    again, and only hours later does it resolve on its own. Saying which case
    it is, and when to come back, turns that into a wait instead of a mystery.
    """
    settings = settings or settings_snapshot()
    now = _now() if now is None else now
    min_age = int(float(settings.get("min_reply_age_minutes",
                                     DEFAULT_SETTINGS["min_reply_age_minutes"]))) * 60
    max_age = int(float(settings.get("max_reply_age_days",
                                     DEFAULT_SETTINGS["max_reply_age_days"]))) * 86400

    replies, ages = [], []
    for tweet in tweets or []:
        if not isinstance(tweet, dict) or not tweet.get("id"):
            continue
        if not tweet.get("parent_id"):
            continue
        replies.append(tweet)
        created = float(tweet.get("created_at") or 0)
        if created:
            ages.append(now - created)

    if not tweets:
        return ("هیچ توییتی از این اکانت برای ناظر بی‌طرف پیدا نشد — "
                "اگر تازه ریپلای زده‌ای چند دقیقه صبر کن و دوباره بزن")
    if not replies:
        return ("از این اکانت فقط پست دیده شد، ریپلای نه. گوست‌بن با دیده‌شدن "
                "«ریپلای‌ها» سنجیده می‌شود — زیر چند توییت دیگران ریپلای بزن")
    if not ages:
        return "زمان ریپلای‌ها خوانده نشد — کمی بعد دوباره امتحان کن"

    youngest = min(ages)          # the most recent reply is the freshest evidence
    if youngest < min_age:
        wait_min = max(1, int((min_age - youngest) // 60) + 1)
        return ("ریپلای‌هایت خیلی تازه‌اند (تازه‌ترین: %d دقیقه). X هنوز آن‌ها را "
                "در مکالمه ایندکس نکرده، پس سنجیدنشان الآن نتیجهٔ غلط می‌دهد — "
                "حدود %d دقیقهٔ دیگر دوباره «بررسی همین حالا» را بزن"
                % (int(youngest // 60), wait_min))
    if youngest > max_age:
        return ("تازه‌ترین ریپلای این اکانت %d روز پیش بوده و از بازهٔ بررسی "
                "(%d روز) گذشته — یک ریپلای تازه بزن تا قابل سنجش شود"
                % (int(youngest // 86400), int(max_age // 86400)))
    return ("ریپلای مناسبی برای سنجش پیدا نشد — ریپلای‌های موجود یا تکراری‌اند "
            "یا زیر توییت خودت هستند؛ زیر توییت دیگران ریپلای بزن")


# ---------------------------------------------------------------------------
# Probe layers
# ---------------------------------------------------------------------------

def _blank_evidence(reply_id="", parent_id="", conversation_id=""):
    return {"reply_id": str(reply_id), "parent_id": str(parent_id),
            "conversation_id": str(conversation_id), "reply_created_at": 0.0,
            "verdict": R_UNKNOWN_ERROR, "direct_visible": None,
            "parent_visible": None, "main_thread_visible": None,
            "show_more_visible": None, "structurally_valid": None,
            "cursor_pages": 0, "observer_id": "", "error_category": E_UNKNOWN,
            "reason": "", "observer_follows_target": 0,
            "thread_size": None, "coverage": 0.0,
            # Reach/engagement on the account's OWN reply. -1 = not reported.
            "reply_views": -1, "reply_likes": 0, "reply_engagements": 0,
            # The logged-out channel. Only ever filled on the absence path,
            # where a syndication read is already being paid for. It is the
            # one observation that separates a content-warning label from a
            # ghost ban: `SensitiveViewerLoggedOutDropRule` drops a post for
            # logged-out viewers only, so "a stranger who is signed in can see
            # it and a signed-out one cannot" is NSFW gating, not suppression.
            "logged_out_visible": None}


def probe_reply(adapter, reply, account, observer, settings=None, relation=None):
    """Run the four visibility layers for one reply and classify it.

    Every layer is recorded even when a later layer short-circuits, because the
    stored evidence is what makes an old verdict auditable.
    """
    settings = settings or settings_snapshot()
    max_pages = int(float(settings.get("cursor_max_pages",
                                       DEFAULT_SETTINGS["cursor_max_pages"])))
    ev = _blank_evidence(reply.get("id"), reply.get("parent_id"),
                         reply.get("conversation_id"))
    ev["reply_created_at"] = float(reply.get("created_at") or 0)
    ev["observer_id"] = observer.id
    ev["error_category"] = E_NONE
    ev["observer_follows_target"] = int(bool((relation or {}).get("following")))
    # 0 views is the MOST extreme reach collapse, so it must survive as 0.
    # `x or -1` would fold it into the "X did not report it" sentinel and drop
    # it from the trend entirely — silencing the signal in the worst case.
    ev["reply_views"] = _views_or_unknown(reply.get("views"))
    ev["reply_likes"] = int(reply.get("likes") or 0)
    ev["reply_engagements"] = (int(reply.get("likes") or 0)
                               + int(reply.get("retweets") or 0)
                               + int(reply.get("quotes") or 0)
                               + int(reply.get("own_reply_count") or 0))

    # A block in either direction makes the observer structurally unable to see
    # this account. Absence would then be an artefact of the relationship, not
    # of a ghost ban, so the reply is disqualified before any probe runs.
    if relation_blocks_view(relation):
        ev.update({"verdict": R_INELIGIBLE, "error_category": E_BLOCKED,
                   "reason": "ناظر و این اکانت همدیگر را بلاک کرده‌اند — پس ناظر اصلاً نمی‌تواند این اکانت را ببیند"})
        return ev

    # The conversation probe comes FIRST and everything else is contingent on
    # it. If a neutral observer can see the reply in the thread, the reply
    # obviously exists and its parent obviously resolves — spending two extra
    # round trips to re-establish that made a healthy account cost five
    # requests instead of two. The delete/parent checks below only exist to
    # explain an ABSENCE, so they are only paid for when there is one.
    conversation_id = str(reply.get("conversation_id") or "")
    parent_id = str(reply.get("parent_id") or "")
    ev["conversation_id"] = conversation_id
    ev["parent_id"] = parent_id
    if not parent_id:
        ev.update({"verdict": R_INELIGIBLE, "error_category": E_NONE,
                   "structurally_valid": 0,
                   "reason": "این پست ریپلای نیست — پست والدی ندارد"})
        return ev
    if not observer.is_authed:
        ev.update({"verdict": R_UNKNOWN_ERROR,
                   "error_category": E_OBSERVER_UNCONFIGURED,
                   "reason": "برای خواندن مکالمه به یک اکانت ناظر لاگین‌شده نیاز است"})
        return ev
    try:
        thread = adapter.conversation(conversation_id or parent_id, observer)
    except ObserverError as exc:
        ev.update({"verdict": R_UNKNOWN_ERROR, "error_category": exc.category,
                   "reason": "خواندن مکالمه ناموفق بود: %s" % exc.message})
        return ev

    def _explain_absence():
        """Rule out the boring explanations before blaming visibility.

        Only reached when the reply was not in the conversation, so the cost is
        carried by the rare case instead of every healthy account.
        """
        direct, direct_err = None, None
        try:
            direct = adapter.fetch_tweet(reply["id"])
        except ObserverError as exc:
            direct_err = exc
        # The syndication endpoint carries no session, so whatever it answers
        # is what a LOGGED-OUT viewer sees. Asked here and only here: this
        # branch already runs solely when a reply went missing, so a healthy
        # account never pays for it.
        try:
            logged_out = adapter.fetch_tweet_syndication(reply["id"])
            ev["logged_out_visible"] = 1 if logged_out else 0
        except ObserverError as exc:
            logged_out, logged_out_err = None, exc
        else:
            logged_out_err = None
        if direct is None:
            # Cross-check with the independent syndication transport before
            # calling a reply invisible — one flaky endpoint must not create
            # evidence.
            if logged_out is not None:
                direct, direct_err = logged_out, None
            elif logged_out_err is not None:
                direct_err = direct_err or logged_out_err
        if direct is None and direct_err is not None:
            ev.update({"verdict": R_UNKNOWN_ERROR, "direct_visible": None,
                       "error_category": direct_err.category,
                       "reason": "بررسی مستقیم ریپلای ناموفق بود: %s" % direct_err.message})
            return False
        if direct is None:
            ev.update({"verdict": R_DIRECT_NOT_VISIBLE, "direct_visible": 0,
                       "error_category": E_DELETED,
                       "reason": "این ریپلای برای یک ناظر بی‌طرف اصلاً دیده نمی‌شود (پاک شده، خصوصی است یا محدود شده)"})
            return False
        ev["direct_visible"] = 1
        expected_author = str(account.get("x_user_id") or "")
        author_ok = ((not expected_author)
                     or str(direct.get("author_id")) == expected_author)
        ev["structurally_valid"] = 1 if (author_ok and parent_id) else 0
        if not author_ok:
            ev.update({"verdict": R_INELIGIBLE, "error_category": E_SCHEMA,
                       "reason": "نویسندهٔ این ریپلای با این اکانت یکی نیست"})
            return False
        try:
            parent = adapter.fetch_tweet(parent_id)
        except ObserverError as exc:
            ev.update({"verdict": R_UNKNOWN_ERROR, "error_category": exc.category,
                       "reason": "بررسی پست والد ناموفق بود: %s" % exc.message})
            return False
        if parent is None:
            ev.update({"verdict": R_INELIGIBLE, "parent_visible": 0,
                       "error_category": E_DELETED,
                       "reason": "پست والد برای عموم قابل دیدن نیست"})
            return False
        ev["parent_visible"] = 1
        return True

    thread_size = thread.get("thread_size")
    seen_replies = set(thread.get("reply_ids") or ())
    if reply["id"] in thread.get("tweet_ids", set()):
        # Seeing it in the thread settles every earlier layer at once.
        ev.update({"verdict": R_VISIBLE_MAIN, "main_thread_visible": 1,
                   "show_more_visible": None, "thread_size": thread_size,
                   "direct_visible": 1, "parent_visible": 1,
                   "structurally_valid": 1,
                   "coverage": _coverage(seen_replies, thread_size),
                   "reason": "در ترد اصلی دیده شد"})
        return ev
    ev["main_thread_visible"] = 0

    # Walk the Bottom cursor chain only. Every page tells us two things: whether
    # the reply showed up, and how much of the thread this observer can see at
    # all. The second number is what makes absence interpretable.
    cursor = thread.get("bottom")
    pages, found, empty_streak = 0, False, 0
    while cursor and pages < max_pages and not found:
        pages += 1
        try:
            more = adapter.conversation(conversation_id or parent_id, observer,
                                        cursor=cursor)
        except ObserverError as exc:
            ev.update({"verdict": R_UNKNOWN_ERROR, "error_category": exc.category,
                       "cursor_pages": pages, "thread_size": thread_size,
                       "coverage": _coverage(seen_replies, thread_size),
                       "reason": "خواندن صفحهٔ «نمایش بیشتر» ناموفق بود: %s" % exc.message})
            return ev
        if more.get("thread_size") and not thread_size:
            thread_size = more["thread_size"]
        fresh = set(more.get("reply_ids") or ()) - seen_replies
        seen_replies |= fresh
        empty_streak = 0 if fresh else empty_streak + 1
        if reply["id"] in more.get("tweet_ids", set()):
            found = True
            break
        if empty_streak >= _EMPTY_PAGE_STREAK:
            break                 # exhausted: nothing further is visible
        cursor = more.get("bottom")
    ev["cursor_pages"] = pages
    coverage = _coverage(seen_replies, thread_size)
    ev.update({"thread_size": thread_size, "coverage": coverage})
    if found:
        ev.update({"verdict": R_VISIBLE_SHOW_MORE, "show_more_visible": 1,
                   "direct_visible": 1, "parent_visible": 1,
                   "structurally_valid": 1,
                   "reason": "فقط پشت «نمایش بیشتر» دیده شد — کاهش نمایش ریپلای، نه گوست‌بن"})
        return ev
    ev["show_more_visible"] = 0
    min_coverage = float(settings.get("min_coverage",
                                      DEFAULT_SETTINGS["min_coverage"]))
    if coverage < min_coverage:
        # X exposed too little of this thread for absence to mean anything. A
        # healthy account is missing from a 2,685-reply giveaway too, so
        # counting this would manufacture a ghost ban out of thread size.
        # Not worth spending the delete/parent round trips to explain.
        ev.update({"verdict": R_UNPROVEN_CROWDED,
                   "reason": "این ترد آن‌قدر شلوغ است که قابل قضاوت نیست — از %s "
                             "ریپلای فقط %d تا برای هر کسی دیده می‌شود (%.0f٪)"
                             % (thread_size or "؟", len(seen_replies),
                                coverage * 100)})
        return ev
    # The reply is genuinely absent from a thread we could largely enumerate.
    # Now — and only now — rule out "deleted" and "parent gone".
    if not _explain_absence():
        return ev
    ev.update({"verdict": R_MISSING_FROM_CONVERSATION,
               "reason": "دیده نشد، در حالی که از %s ریپلای این ترد %d تا "
                         "(%.0f٪) برای ناظر بی‌طرف قابل دیدن بود"
                         % (thread_size or "؟", len(seen_replies),
                            coverage * 100)})
    return ev


def _coverage(seen_replies, thread_size):
    """Share of a thread's replies this observer could actually enumerate.

    Doubles as P(a healthy reply is visible here), which is what turns a bare
    absence into a probability instead of an accusation. X's own reply_count is
    the denominator; it can lag the timeline, so the ratio is clamped.
    """
    try:
        total = int(thread_size or 0)
    except (TypeError, ValueError):
        total = 0
    seen = len(seen_replies or ())
    if total <= 0:
        # No count from X. Treat what we enumerated as the whole thread only
        # when it is small enough to plausibly be complete.
        return 1.0 if seen and seen < 50 else 0.0
    return max(0.0, min(1.0, seen / float(total)))


# ---------------------------------------------------------------------------
# Naming the rule — x_algorithm.diagnose over what the observers actually saw
# ---------------------------------------------------------------------------

def observation(evidences, profile=None):
    """Fold per-reply evidence into the audience split `diagnose` reads.

    The three channels and where each comes from:

    * **stranger** — the monitor's own observers. `biased_accounts()` exists to
      keep them from following anybody, so a sighting by one of them is the
      answer for a logged-in non-follower, which is the audience
      `Audience::ExceptAuthor` covers.
    * **follower** — evidence whose `observer_follows_target` is set. Such
      evidence is deliberately excluded from the VERDICT (an observer who
      follows sees more than a stranger and would fake health), but for the
      DIAGNOSIS it is the one instrument that separates the two rules sparing
      followers — AbusiveHighRecallRule and DoNotAmplifyNonFollowerRule — from
      the fifty-four that do not.
    * **logged out** — the syndication read, filled only on the absence path.

    Nothing is inferred. A channel with no evidence stays absent, because
    `diagnose` must never be handed a False nobody measured.
    """
    stranger_seen = stranger_missing = False
    follower_seen = follower_missing = False
    direct_seen = direct_missing = False
    logged_out_seen = logged_out_missing = False
    show_more_only = None
    for ev in evidences or []:
        verdict = (ev or {}).get("verdict")
        follows = bool((ev or {}).get("observer_follows_target"))
        if verdict in (R_VISIBLE_MAIN, R_VISIBLE_SHOW_MORE):
            if follows:
                follower_seen = True
            else:
                stranger_seen = True
            if verdict == R_VISIBLE_SHOW_MORE:
                show_more_only = True if show_more_only is None else show_more_only
            else:
                show_more_only = False
        elif verdict == R_MISSING_FROM_CONVERSATION:
            if follows:
                follower_missing = True
            else:
                stranger_missing = True
        elif verdict == R_DIRECT_NOT_VISIBLE:
            direct_missing = True
        if (ev or {}).get("direct_visible") == 1:
            direct_seen = True
        seen_out = (ev or {}).get("logged_out_visible")
        if seen_out == 1:
            logged_out_seen = True
        elif seen_out == 0:
            logged_out_missing = True

    obs = {}
    if profile:
        if profile.get("protected"):
            obs["author_state"] = "protected"
        elif profile.get("suspended"):
            obs["author_state"] = "suspended"
    if stranger_seen:
        obs["visible_to_stranger"] = True
    elif stranger_missing:
        obs["visible_to_stranger"] = False
    if follower_seen:
        obs["visible_to_follower"] = True
    elif follower_missing:
        obs["visible_to_follower"] = False
    if direct_seen:
        obs["direct_visible"] = True
    elif direct_missing:
        obs["direct_visible"] = False
    if logged_out_seen:
        obs["visible_logged_out"] = True
    elif logged_out_missing:
        obs["visible_logged_out"] = False
    if show_more_only:
        obs["only_behind_show_more"] = True
    return obs


def diagnose_check(evidences, profile=None):
    """`x_algorithm.diagnose`, fed this check's own evidence."""
    return _xalg.diagnose(observation(evidences, profile))


def diagnosis_of(row):
    """The stored diagnosis for a state or check row, or None."""
    raw = _row_get(row, "vf_json", "") or ""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("family") else None


def diagnosis_line(row):
    """One Persian line naming the rule family, or "" when there is none."""
    diagnosis = diagnosis_of(row)
    if not diagnosis:
        return ""
    family = diagnosis.get("family")
    if family in (_xalg.D_HEALTHY, _xalg.D_UNKNOWN):
        return ""
    name = _xalg.DIAGNOSIS_FA.get(family, "")
    rule = diagnosis.get("rule") or ""
    return "%s%s" % (name, (" — %s" % rule) if rule else "")


# ---------------------------------------------------------------------------
# Deterministic classifier
# ---------------------------------------------------------------------------

def tally(evidences):
    counts = {R_VISIBLE_MAIN: 0, R_VISIBLE_SHOW_MORE: 0,
              R_MISSING_FROM_CONVERSATION: 0, R_DIRECT_NOT_VISIBLE: 0,
              R_INELIGIBLE: 0, R_UNKNOWN_ERROR: 0, R_UNPROVEN_CROWDED: 0}
    for ev in evidences or []:
        verdict = (ev or {}).get("verdict")
        if verdict in counts:
            counts[verdict] += 1
    return counts


def _dominant_error(evidences):
    for ev in evidences or []:
        category = (ev or {}).get("error_category") or E_NONE
        if category in TRANSPORT_ERRORS:
            return category
    return E_UNKNOWN


def absence_probability(evidences):
    """P(every absence seen here | the account is actually healthy).

    Each probe measures `coverage` — the share of that thread X exposes to any
    neutral observer, which is also the chance a healthy reply would have shown
    up. Missing from a thread that was 90% visible is damning; missing from one
    that was 4% visible is expected. Multiplying the misses is what separates
    the two, and it is why a crowded thread can no longer convict anybody.
    """
    probability = 1.0
    for ev in evidences or []:
        if (ev or {}).get("verdict") not in (R_MISSING_FROM_CONVERSATION,
                                             R_UNPROVEN_CROWDED):
            continue
        try:
            coverage = float((ev or {}).get("coverage") or 0.0)
        except (TypeError, ValueError):
            coverage = 0.0
        # Capped below certainty on purpose: an author can hide a reply, and X
        # drops individual posts for reasons of its own, so no single thread is
        # ever conclusive no matter how completely it was enumerated.
        probability *= max(0.05, 1.0 - min(_MAX_SINGLE_COVERAGE, coverage))
    return probability


# ---------------------------------------------------------------------------
# The absence ledger — one entry per REPLY, not per observation
# ---------------------------------------------------------------------------
#
# `absence_p` used to be a running product: every cycle multiplied that cycle's
# own improbability into the account's total. The arithmetic is only valid if
# each factor is a NEW experiment, and it was not. An account posts a handful
# of replies; `select_replies` hands the prober the same handful hour after
# hour. Measured on @BlankYCrypto (2026-09-03..05): reply 2090914504481603863
# was probed MISSING in thirty consecutive checks, and each one multiplied its
# ~0.35 into the total. Three replies that a neutral observer half-enumerated —
# no evidence at all — crossed the 5% ban threshold in under four hours, and
# kept doing it: confirmed, recovered an hour later, confirmed again.
#
# So the ledger holds one entry per reply id, carrying the most complete
# enumeration in which that reply was still missing. Re-probing the same reply
# can only SHARPEN its number; it can never add a second factor. A reply the
# observer manages to see leaves the ledger, and a sighting anywhere clears it
# outright — that has always been direct proof of health.
#
# What still convicts, and must: an account whose NEW replies keep landing
# missing collects new entries, and the product falls exactly as it should.

#: Absent replies remembered at once. Beyond this the oldest fall away — the
#: verdict should rest on what the account is doing now, not on a fortnight ago.
_ABSENCE_LEDGER_MAX = 40


def absence_ledger_update(ledger, evidences, now=None, ttl_seconds=None):
    """Fold one check's evidence into the per-reply ledger.

    Returns ``(ledger, probability)``. Pure: no I/O, no clock unless `now` is
    omitted, so the whole rule is unit-testable.
    """
    now = _now() if now is None else now
    if ttl_seconds is None:
        ttl_seconds = int(DEFAULT_SETTINGS["max_reply_age_days"]) * 86400
    entries = {}
    if isinstance(ledger, str) and ledger.strip():
        try:
            ledger = json.loads(ledger)
        except (ValueError, TypeError):
            ledger = None
    if isinstance(ledger, dict):
        for reply_id, value in ledger.items():
            try:
                coverage, seen_at = float(value[0]), float(value[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if ttl_seconds and now - seen_at > ttl_seconds:
                continue
            entries[str(reply_id)] = [max(0.0, min(1.0, coverage)), seen_at]

    for ev in evidences or []:
        reply_id = str((ev or {}).get("reply_id") or "")
        if not reply_id:
            continue
        verdict = (ev or {}).get("verdict")
        if verdict in (R_VISIBLE_MAIN, R_VISIBLE_SHOW_MORE):
            # Seen. Whatever this reply used to prove, it does not prove it
            # any more.
            entries.pop(reply_id, None)
            continue
        if verdict not in (R_MISSING_FROM_CONVERSATION, R_UNPROVEN_CROWDED):
            # An error or an ineligible reply measured nothing.
            continue
        try:
            coverage = float((ev or {}).get("coverage") or 0.0)
        except (TypeError, ValueError):
            coverage = 0.0
        coverage = max(0.0, min(1.0, coverage))
        previous = entries.get(reply_id)
        # The most complete enumeration that still could not find it is the
        # honest reading of this one reply.
        entries[reply_id] = [max(coverage, previous[0]) if previous else coverage,
                             now]

    if len(entries) > _ABSENCE_LEDGER_MAX:
        keep = sorted(entries.items(), key=lambda kv: kv[1][1],
                      reverse=True)[:_ABSENCE_LEDGER_MAX]
        entries = dict(keep)

    probability = 1.0
    for coverage, _seen_at in entries.values():
        probability *= max(0.05, 1.0 - min(_MAX_SINGLE_COVERAGE, coverage))
    return entries, probability


def classify(evidences, min_evidence=2, is_confirmation=False,
             prev_state=S_UNINITIALIZED, settings=None):
    """Evidence -> account verdict. Pure, deterministic, no I/O.

    Two outcomes carry meaning: a reply that a neutral observer can see proves
    health outright, and a run of absences from threads that were largely
    visible proves a ghost ban. Everything else is "not enough evidence yet",
    never a suspicion aimed at the owner.
    """
    settings = settings or {}
    ban_probability = float(settings.get("ban_probability",
                                         DEFAULT_SETTINGS["ban_probability"]))
    counts = tally(evidences)
    visible_main = counts[R_VISIBLE_MAIN]
    visible_more = counts[R_VISIBLE_SHOW_MORE]
    missing = counts[R_MISSING_FROM_CONVERSATION]
    crowded = counts[R_UNPROVEN_CROWDED]
    not_visible = counts[R_DIRECT_NOT_VISIBLE]
    errors = counts[R_UNKNOWN_ERROR]
    inspected = visible_main + visible_more + missing
    visible = visible_main + visible_more
    transport_tainted = any(
        ((ev or {}).get("error_category") or E_NONE) in TRANSPORT_ERRORS
        for ev in evidences or [])

    # Evidence produced by an observer that FOLLOWS the account is biased in one
    # direction only: a follower sees replies a stranger might not. So a healthy
    # reading from it is weak, while a missing reading from it is if anything
    # stronger — even a follower could not find the reply.
    biased = any(int((ev or {}).get("observer_follows_target") or 0)
                 for ev in evidences or [])
    biased_health = biased and visible and not missing

    def out(state, confidence, reason, category=E_NONE):
        if state == S_HEALTHY and biased_health:
            confidence = min(confidence, 0.6)
            reason += " — ⚠️ این تأیید فقط با ناظری بوده که این اکانت را فالو می‌کند"
        return {"state": state, "confidence": round(float(confidence), 2),
                "reason": reason[:_MAX_EVIDENCE_CHARS], "error_category": category,
                "counts": counts, "eligible": inspected,
                "biased_evidence": 1 if biased_health else 0,
                "absence_p": absence_probability(evidences),
                "ban_probability": ban_probability,
                "coverage": max([float((ev or {}).get("coverage") or 0.0)
                                 for ev in evidences or []] or [0.0]),
                "reply_deboost": 1 if (visible_more and not visible_main) else 0}

    # A reply a neutral observer can actually see settles it. Nothing about
    # thread size, ranking or sample size can argue with a positive sighting,
    # so this is checked first and needs no corroboration.
    if visible:
        confidence = min(0.97, 0.80 + 0.06 * visible)
        if visible_main:
            reason = "%d ریپلای در ترد اصلی دیده شد" % visible_main
            if visible_more:
                reason += " (%d تا فقط پشت «نمایش بیشتر»)" % visible_more
        else:
            reason = ("%d ریپلای فقط پشت «نمایش بیشتر» دیده شد — یعنی کمتر "
                      "نشان داده می‌شود، ولی گوست‌بن نیست" % visible_more)
            confidence = min(confidence, 0.80)
        return out(S_HEALTHY, confidence, reason)

    if errors and inspected == 0 and crowded == 0:
        return out(S_MONITOR_ERROR, 0.0,
                   "هیچ ریپلایی قابل بررسی نبود — %d خطای فنی" % errors,
                   _dominant_error(evidences))
    if inspected == 0 and crowded == 0:
        if not_visible:
            return out(S_UNTESTABLE, 0.0,
                       "هیچ ریپلایی برای ناظر بی‌طرف دیده نشد "
                       "(پاک شده، خصوصی یا محدود شده)", E_DELETED)
        return out(S_UNTESTABLE, 0.0,
                   "ریپلای تازه‌ای برای بررسی پیدا نشد")

    probability = absence_probability(evidences)
    # Corroboration is still mandatory. One absence, however improbable, can be
    # a reply the thread's author hid — only a pattern is a ghost ban.
    if missing >= min_evidence and not transport_tainted \
            and probability <= ban_probability:
        return out(S_GHOST_BANNED, round(1.0 - probability, 2),
                   "در %d مکالمه که بیشترشان برای ناظر بی‌طرف قابل دیدن بود، "
                   "هیچ ریپلایی از این اکانت دیده نشد — یک اکانت سالم با "
                   "احتمال %.0f٪ دیده می‌شد"
                   % (missing, (1.0 - probability) * 100))

    if transport_tainted and missing:
        # A rate limit or schema drift could explain the absence just as well as
        # a ghost ban; refuse to convict on tainted evidence.
        return out(S_UNTESTABLE, 0.0,
                   "%d ریپلای دیده نشد، ولی در همین بررسی خطای فنی هم رخ داد — "
                   "پس شمرده نشد" % missing, _dominant_error(evidences))

    if crowded and not missing:
        return out(S_UNTESTABLE, 0.0,
                   "%d ریپلای تازه در تردهایی است که X تقریباً به هیچ‌کس "
                   "نشان نمی‌دهد — هنوز چیزی قابل اندازه‌گیری نیست" % crowded)
    return out(S_UNTESTABLE, 0.0,
               "هنوز قطعی نیست: یک اکانت سالم هم با احتمال %.0f٪ همین‌قدر "
               "دیده نمی‌شد" % (probability * 100))


def _views_or_unknown(value):
    """Normalize a view count, preserving a genuine 0 and mapping junk to -1."""
    if value is None or value == "":
        return -1
    try:
        number = int(value)
    except (TypeError, ValueError):
        return -1
    return number if number >= 0 else -1


def _row_get(row, key, default=None):
    """Read a column that may not exist yet on an un-migrated row."""
    if row is None:
        return default
    try:
        if hasattr(row, "keys") and key not in row.keys():
            return default
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def risk_reasons(row):
    """The stored Persian explanation list for an account's risk level."""
    raw = _row_get(row, "risk_reasons_json", "") or ""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    reasons = (data or {}).get("reasons")
    return [str(r) for r in reasons] if isinstance(reasons, list) else []


def risk_signals(row):
    raw = _row_get(row, "risk_reasons_json", "") or ""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    signals = (data or {}).get("signals")
    return [str(s) for s in signals] if isinstance(signals, list) else []


def _median(values):
    data = sorted(float(v) for v in values)
    if not data:
        return None
    mid = len(data) // 2
    if len(data) % 2:
        return data[mid]
    return (data[mid - 1] + data[mid]) / 2.0


def check_reach(evidences):
    """Median views/engagement across the account's own replies in one check.

    Returns ``(views_median, engagement_median)``, either of which is None when
    X reported nothing usable. A reply we could not even look at contributes
    nothing — a failed read is not a zero-reach reply.
    """
    usable = [ev or {} for ev in (evidences or [])
              if (ev or {}).get("verdict") not in
              (R_UNKNOWN_ERROR, R_INELIGIBLE)]
    # `x or -1` here would have discarded a genuine 0-view reply — the single
    # most suppressed case — exactly like the sentinel bug in probe_reply.
    views = [_views_or_unknown(ev.get("reply_views")) for ev in usable]
    views = [v for v in views if v >= 0]
    engagements = [int(ev.get("reply_engagements") or 0) for ev in usable
                   if ev.get("reply_engagements") is not None]
    return (_median(views) if views else None,
            _median(engagements) if engagements else None)


def assess_risk(row, history, settings=None):
    """Early-warning risk for an account that is NOT currently ghost-banned.

    Pure and deterministic, like `classify`. `row` is the state record and
    `history` the most recent checks (newest first), each a mapping with
    `result_state`, `visible_main`, `visible_show_more`, `missing`,
    `reply_views_median`, `reply_engagement_median` and `coverage`.

    The question this answers is NOT "is this account ghost-banned" — that is
    `classify`'s job and it is deliberately conservative. This answers "is this
    healthy account drifting toward one", which is what makes it possible to
    act BEFORE the ban.
    """
    settings = settings or {}

    def num(key):
        return float(settings.get(key, DEFAULT_SETTINGS[key]))

    out = {"level": RISK_NONE, "score": 0.0, "signals": [], "reasons": [],
           "views_baseline": None, "engagement_baseline": None,
           "considered": 0}

    if not float(settings.get("warn_enabled",
                              DEFAULT_SETTINGS["warn_enabled"]) or 0):
        return out

    window = int(num("warn_window_checks"))
    min_checks = int(num("warn_min_checks"))

    # Only checks that actually measured something can carry a trend. A
    # technical failure or a crowded-thread non-result is not a decline.
    measured = [h for h in (history or [])
                if str((h or {}).get("result_state") or "") in
                (S_HEALTHY, S_UNTESTABLE, S_SUSPECTED, S_CONFIRMING)
                and (int((h or {}).get("visible_main") or 0)
                     + int((h or {}).get("visible_show_more") or 0)
                     + int((h or {}).get("missing") or 0)) > 0][:window]

    out["considered"] = len(measured)

    if len(measured) < min_checks:
        # Say nothing rather than warn on two data points; a false alarm here
        # costs Mohsen exactly the trust this feature needs.
        out["reasons"].append(
            "برای هشدار دادن هنوز داده کافی نیست (%d بررسی از %d لازم)"
            % (len(measured), min_checks))
        return out

    score = 0.0
    signals = []
    reasons = []

    # ---- 1. reply deboosting: seen, but only behind «نمایش بیشتر» ----------
    sightings = sum(int(h.get("visible_main") or 0)
                    + int(h.get("visible_show_more") or 0) for h in measured)
    show_more = sum(int(h.get("visible_show_more") or 0) for h in measured)

    if sightings:
        deboost_ratio = show_more / float(sightings)
        if deboost_ratio >= num("warn_deboost_ratio"):
            score += RISK_WEIGHTS[K_DEBOOST]
            signals.append(K_DEBOOST)
            reasons.append(
                "%d٪ از ریپلای‌های دیده‌شده فقط پشت «نمایش بیشتر» بودند — "
                "یعنی ریپلای‌ها به ته ترد رانده می‌شوند (قدم پیش از گوست‌بن)"
                % int(round(deboost_ratio * 100)))

    # ---- 2. the ban verdict itself getting closer --------------------------
    absence_p = float(row.get("absence_p") or 1.0)
    ban_p = float(settings.get("ban_probability",
                               DEFAULT_SETTINGS["ban_probability"]))

    if ban_p < absence_p <= num("warn_absence_p"):
        score += RISK_WEIGHTS[K_ABSENCE]
        signals.append(K_ABSENCE)
        reasons.append(
            "احتمال اینکه این اکانت سالم باشد به %.0f٪ رسیده — آستانهٔ "
            "گوست‌بن %.0f٪ است" % (absence_p * 100, ban_p * 100))

    # ---- 3. how often the reply simply is not in the conversation ----------
    inspected = sum(int(h.get("visible_main") or 0)
                    + int(h.get("visible_show_more") or 0)
                    + int(h.get("missing") or 0) for h in measured)
    missing = sum(int(h.get("missing") or 0) for h in measured)

    if inspected:
        missing_ratio = missing / float(inspected)
        if missing_ratio >= num("warn_missing_ratio"):
            score += RISK_WEIGHTS[K_MISSING]
            signals.append(K_MISSING)
            reasons.append(
                "در %d بررسی اخیر، %d٪ ریپلای‌ها در مکالمه پیدا نشدند"
                % (len(measured), int(round(missing_ratio * 100))))

    # ---- 4/5. reach and engagement measured against this account's own past -
    # Newest half vs. older half: comparing an account only to itself is what
    # keeps a naturally low-traffic account from looking suppressed.
    def trend(field, baseline_key, signal, weight, label):
        nonlocal score
        series = [float(h[field]) for h in measured
                  if h.get(field) is not None and float(h[field]) >= 0]
        if len(series) < min_checks:
            return
        recent = series[:max(1, len(series) // 2)]
        older = series[max(1, len(series) // 2):]
        if not older:
            return
        recent_med = _median(recent)
        older_med = _median(older)
        out[baseline_key] = older_med
        if not older_med or older_med <= 0:
            return
        ratio = recent_med / older_med
        if ratio <= num("warn_reach_drop"):
            score += weight
            signals.append(signal)
            reasons.append(
                "%s نسبت به روند خودِ این اکانت %d٪ افت کرده (%s ← %s)"
                % (label, int(round((1 - ratio) * 100)),
                   _compact_number(older_med), _compact_number(recent_med)))

    trend("reply_views_median", "views_baseline", K_VIEWS,
          RISK_WEIGHTS[K_VIEWS], "ویوی ریپلای‌ها")
    trend("reply_engagement_median", "engagement_baseline", K_ENGAGEMENT,
          RISK_WEIGHTS[K_ENGAGEMENT], "تعامل روی ریپلای‌ها")

    warn_at = num("warn_score")
    watch_at = num("warn_watch_score")

    if score >= warn_at:
        level = RISK_WARN
    elif score >= watch_at:
        level = RISK_WATCH
    else:
        level = RISK_NONE

    # Hysteresis. The alert fires on the ENTRY EDGE (none/watch → warning), so
    # an account parked on the threshold — 2.0 one hour, 1.5 the next, 2.0
    # again — re-announced itself all day with nothing new to say. Once warned,
    # it takes a fall past the WATCH line to clear, not merely a dip below the
    # WARN line. The way out of هشدار is to actually get better.
    if (level == RISK_WATCH
            and str(row.get("risk_level") or RISK_NONE) == RISK_WARN):
        level = RISK_WARN

    out.update({"level": level, "score": round(score, 2),
                "signals": signals, "reasons": reasons})
    return out


def _compact_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "?"
    if number >= 1_000_000:
        return "%.1fM" % (number / 1_000_000)
    if number >= 1_000:
        return "%.1fK" % (number / 1_000)
    return "%d" % int(round(number))


# ---------------------------------------------------------------------------
# State machine — all transition rules live here, nowhere else
# ---------------------------------------------------------------------------

_STRONG = (S_CONFIRMING, S_GHOST_BANNED)
_ACTIVE_INCIDENT = (S_GHOST_BANNED, S_RECOVERY_PENDING)


#: Bad checks needed before the monitor says the word «گوست‌بن» out loud. One
#: check looks at one handful of replies through one observer at one moment;
#: on 2026-09-04 that was enough to accuse eight accounts, seven of which were
#: «recovered» within the hour. A ghost ban lasts days — waiting one cycle for
#: a second opinion costs nothing and is the difference between a verdict and
#: a guess.
_MIN_BAD_FOR_CONFIRM = 2


def transition(row, verdict, source=SRC_SCHEDULED, cycle_id=None, now=None,
               min_clean_for_recovery=2, ledger_p=None):
    """Pure state transition.

    `row` is the current state record (dict-like), `verdict` the classifier
    output. Returns {'state', 'updates', 'notifications', 'followups', 'incident'}
    without touching the database, so every rule below is unit-testable.

    `ledger_p` is the cumulative P(absent | healthy) computed over DISTINCT
    replies (see absence_ledger_update). When omitted the old per-check
    product is used, which only the unit tests still do.

    Two rules here exist because a single check is not a verdict:
      * a first bad check parks the account in CONFIRMING and says nothing;
      * a first clean check on a banned account parks it in RECOVERY_PENDING,
        unless the sighting was in the MAIN thread — a reply a stranger sees
        without unfolding anything is proof, while one found only behind
        «نمایش بیشتر» is the documented step BEFORE a ban and cannot, on its
        own, end one.
    """
    now = _now() if now is None else now
    prev = (row or {}).get("state") or S_UNINITIALIZED
    result = verdict["state"]
    clean = int((row or {}).get("consecutive_clean") or 0)
    bad = int((row or {}).get("consecutive_bad") or 0)
    tech = int((row or {}).get("consecutive_tech_fail") or 0)

    updates = {}
    notifications = []
    followups = []
    incident = None                      # 'open' | 'confirm' | 'recover' | None
    confidence_override = None

    # Cumulative evidence carried between cycles: P(every reply still counted
    # absent | the account is healthy). It comes from the per-reply ledger, so
    # re-probing the same reply for the twentieth hour sharpens one factor
    # instead of adding a twentieth — see absence_ledger_update().
    prior = (row or {}).get("absence_p")
    try:
        prior = float(1.0 if prior is None else prior)
    except (TypeError, ValueError):
        prior = 1.0
    ban_p = float(verdict.get("ban_probability") or DEFAULT_SETTINGS["ban_probability"])
    pass_p = float(verdict.get("absence_p", 1.0) or 1.0)
    combined = prior * pass_p if ledger_p is None else float(ledger_p)

    # A reply a stranger sees in the MAIN thread, without unfolding anything,
    # is the strong sighting: nothing about a ghost ban survives it. One found
    # only behind «نمایش بیشتر» is a WEAKER reading of the same word "healthy"
    # — it is literally the deboost the risk layer warns about — so it may end
    # an incident only with a second opinion behind it.
    counts = verdict.get("counts") or {}
    strong_sighting = int(counts.get(R_VISIBLE_MAIN) or 0) > 0
    min_clean = max(1, int(min_clean_for_recovery or 1))

    def confirm_ban(probability=None, summary=None):
        """Open or re-confirm an incident, once the evidence is corroborated."""
        if probability is not None:
            updates["absence_p"] = probability
        if summary:
            updates["evidence_summary"] = summary
        updates["confirmed_at"] = now
        updates["last_reconfirmed_at"] = now
        notifications.append(N_CONFIRMED)
        return S_GHOST_BANNED, "open"

    if result == S_HEALTHY:
        clean, bad, tech = clean + 1, 0, 0
        updates["absence_p"] = 1.0
        updates["absence_ledger"] = ""
        if prev in _ACTIVE_INCIDENT:
            if strong_sighting or clean >= min_clean:
                state = S_HEALTHY
                updates["recovered_at"] = now
                updates["current_incident_id"] = None
                notifications.append(N_RECOVERED)
                incident = "recover"
            else:
                # Looks over. The incident stays open, the screen already reads
                # «سالم», and nothing is announced until the next check agrees.
                state = S_RECOVERY_PENDING
                updates["recovery_pending_at"] = now
                incident = "recovery_pending"
        else:
            state = S_HEALTHY
            updates["first_suspected_at"] = None
    elif result == S_GHOST_BANNED:
        clean, tech = 0, 0
        bad += 1
        updates["absence_p"] = combined if ledger_p is not None else pass_p
        if prev in _ACTIVE_INCIDENT:
            state = S_GHOST_BANNED
            updates["last_reconfirmed_at"] = now
            incident = "confirm"
            if source == SRC_SCHEDULED and cycle_id:
                notifications.append(N_ONGOING)
        elif bad >= _MIN_BAD_FOR_CONFIRM or source != SRC_SCHEDULED:
            # A check he asked for by hand is his question, and it gets the
            # answer the evidence supports right now.
            state, incident = confirm_ban()
        else:
            # First strike. Nothing is said — «هنوز داده کافی نیست» on screen,
            # and one more cycle decides.
            state = S_CONFIRMING
            if not (row or {}).get("first_suspected_at"):
                updates["first_suspected_at"] = now
    elif result == S_MONITOR_ERROR:
        tech += 1
        state = prev if prev in _ACTIVE_INCIDENT else S_MONITOR_ERROR
    else:                          # UNTESTABLE — inconclusive this pass
        tech = 0
        updates["absence_p"] = combined
        stacked = (prev not in _ACTIVE_INCIDENT
                   and combined <= ban_p
                   and (pass_p < 1.0 if ledger_p is None else combined < 1.0))
        if stacked:
            # Individually inconclusive passes have stacked up to proof — over
            # DISTINCT replies, so this is a pattern and not one reply counted
            # many times. An account already under a declared ban skips this
            # entirely: an inconclusive pass has never been news, and «همچنان
            # گوست‌بن» belongs to a pass that actually saw the absence.
            clean, bad = 0, bad + 1
            confidence_override = round(1.0 - combined, 2)
            summary = ("هیچ ریپلای این اکانت در چند بررسی پیاپی دیده نشد — "
                       "احتمال سالم بودن %.0f%%" % (combined * 100))
            if bad >= _MIN_BAD_FOR_CONFIRM or source != SRC_SCHEDULED:
                state, incident = confirm_ban(summary=summary)
            else:
                state = S_CONFIRMING
                if not (row or {}).get("first_suspected_at"):
                    updates["first_suspected_at"] = now
        else:
            # Never regress a settled answer to "unknown" because one pass was
            # inconclusive; only genuine evidence changes a verdict.
            state = prev if prev in (S_GHOST_BANNED, S_HEALTHY, S_CONFIRMING,
                                     S_RECOVERY_PENDING) else S_UNTESTABLE

    summary = updates.get("evidence_summary") or verdict.get("reason") or ""
    updates.update({
        "state": state,
        "confidence": (verdict.get("confidence", 0.0)
                       if confidence_override is None else confidence_override),
        "error_category": verdict.get("error_category") or "",
        "evidence_summary": redact(summary)[:_MAX_EVIDENCE_CHARS],
        "reply_deboost": int(verdict.get("reply_deboost") or 0),
        "biased_evidence": int(verdict.get("biased_evidence") or 0),
        "consecutive_clean": clean,
        "consecutive_bad": bad,
        "consecutive_tech_fail": tech,
        "last_checked_at": now,
        "last_cycle_id": cycle_id,
    })
    if not (row or {}).get("first_checked_at"):
        updates["first_checked_at"] = now
    if state == S_GHOST_BANNED and not (row or {}).get("incident_started_at"):
        updates["incident_started_at"] = now
    return {"state": state, "updates": updates, "notifications": notifications,
            "followups": followups, "incident": incident, "previous": prev}


# ---------------------------------------------------------------------------
# Incidents
# ---------------------------------------------------------------------------

def _apply_incident(conn, row, action, verdict, now, check_id):
    """Keep the permanent incident record in step with the state machine."""
    account_key = row["account_key"]
    incident_id = row["current_incident_id"]
    now_iso = _now_iso(now)
    summary = redact(verdict.get("reason") or "")[:_MAX_EVIDENCE_CHARS]
    if action == "open":
        if incident_id:
            conn.execute(
                "UPDATE twitter_ghost_monitor_incidents SET confirmations=confirmations+1, "
                "last_confirmed_at=?, evidence_summary=?, updated_at=? WHERE id=?",
                (now, summary, now_iso, incident_id))
            return incident_id
        cur = conn.execute(
            "INSERT INTO twitter_ghost_monitor_incidents "
            "(account_key, handle, status, started_at, confirmed_at, "
            " last_confirmed_at, confirmations, confirm_check_id, "
            " evidence_summary, created_at, updated_at) "
            "VALUES (?,?,'open',?,?,?,1,?,?,?,?)",
            (account_key, row["handle"], now, now, now, check_id, summary,
             now_iso, now_iso))
        return cur.lastrowid
    if incident_id and action == "confirm":
        conn.execute(
            "UPDATE twitter_ghost_monitor_incidents SET confirmations=confirmations+1, "
            "last_confirmed_at=?, evidence_summary=?, updated_at=? WHERE id=?",
            (now, summary, now_iso, incident_id))
    elif incident_id and action == "recovery_pending":
        conn.execute(
            "UPDATE twitter_ghost_monitor_incidents SET status='recovery_pending', "
            "recovery_pending_at=?, updated_at=? WHERE id=?",
            (now, now_iso, incident_id))
    elif incident_id and action == "recover":
        conn.execute(
            "UPDATE twitter_ghost_monitor_incidents SET status='recovered', "
            "recovered_at=?, recovery_check_id=?, evidence_summary=?, updated_at=? "
            "WHERE id=?", (now, check_id, summary, now_iso, incident_id))
    return incident_id


def incident_duration_text(started_at, ended_at):
    seconds = max(0, int((ended_at or _now()) - (started_at or 0)))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return "%s روز و %s ساعت" % (_fa(days), _fa(hours))
    if hours:
        return "%s ساعت و %s دقیقه" % (_fa(hours), _fa(minutes))
    return "%s دقیقه" % _fa(minutes)


# ---------------------------------------------------------------------------
# Notifications — insert-then-send makes duplicates structurally impossible
# ---------------------------------------------------------------------------

def _dedup_key(kind, account_key, incident_id, cycle_id):
    if kind == N_ONGOING:
        return "ongoing:%s:%s" % (incident_id or account_key, cycle_id or "-")
    if kind in (N_CONFIRMED, N_RECOVERED):
        return "%s:%s" % (kind, incident_id or account_key)
    if kind == N_SUSPECTED:
        return "suspected:%s:%s" % (account_key, cycle_id or "-")
    if kind == N_WARNING:
        # Per ACCOUNT, not per cycle. The fall-through below keys on cycle_id
        # alone, which is right for the monitor-wide alerts but would let the
        # first warned account in a cycle claim the key for every other one —
        # and since risk_level is still advanced to 'warning' for those, the
        # entry-edge never fires again and they would be silenced forever.
        return "warning:%s:%s" % (account_key, cycle_id or "-")
    return "%s:%s" % (kind, cycle_id or account_key)


def _claim_notification(conn, kind, account_key, incident_id, cycle_id):
    """Reserve the right to send. Returns False when somebody already did."""
    key = _dedup_key(kind, account_key, incident_id, cycle_id)
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO twitter_ghost_monitor_notifications "
            "(dedup_key, account_key, kind, incident_id, cycle_id, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (key, account_key, kind, incident_id, cycle_id, _now_iso()))
        return cur.rowcount == 1
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------------------
# «گوست‌بن همچنان برقرار است» — the repeat alert learns to be quiet
# ---------------------------------------------------------------------------
# The account keeps being CHECKED every cycle; only the repeat ALERT decays.
# A re-confirmation carries no new information — the news was the ban itself,
# and the next real news will be the recovery — so twenty identical messages a
# day are twenty chances to start ignoring the one that matters.
#
# Gaps are hours that must pass since the last alert actually sent for this
# incident (the «گوست‌بن تأیید شد» message counts as the first one):
_ONGOING_LADDER_HOURS = (1, 1, 2, 2, 3, 4, 6, 8, 12, 24)
# ≈ 7 repeats on day one, 2 on day two, then one a day for as long as it lasts.
# Deliberately not instant silence: the first day is when he is still deciding
# whether the ban is real, and that is when he wants to see it re-confirmed.
#
# Cycles jitter (jobs are spread across `spread_minutes`), so a check landing a
# few minutes early must not push the whole ladder out by a full rung.
_ONGOING_SLACK_SHARE = 0.25
_ONGOING_SLACK_CAP = 1800.0


def ongoing_gap_hours(alerts_sent):
    """Hours of silence owed before repeat number `alerts_sent + 1`."""
    try:
        index = int(alerts_sent or 0)
    except (TypeError, ValueError):
        index = 0
    index = min(max(index, 0), len(_ONGOING_LADDER_HOURS) - 1)
    return _ONGOING_LADDER_HOURS[index]


def ongoing_alert_due(alerts_sent, last_alert_at, now=None):
    """Is the next «still banned» repeat allowed to go out?  Pure."""
    if not last_alert_at:
        return True
    gap = ongoing_gap_hours(alerts_sent) * 3600.0
    slack = min(gap * _ONGOING_SLACK_SHARE, _ONGOING_SLACK_CAP)
    return (float(now if now is not None else _now())
            - float(last_alert_at)) >= (gap - slack)


def ongoing_ladder_text():
    """One human sentence describing the ladder, for the settings screen."""
    return ("روز اول حدود %s بار، روز دوم %s بار، بعد از آن روزی یک بار"
            % (_fa(7), _fa(2)))


def _ongoing_alert_stats(conn, account_key, incident_id):
    """Repeat history for ONE ban incident.

    Returns {'sent': repeats already delivered, 'last_at': when the last alert
    of any kind for this incident went out, 'silent': re-confirmations that
    happened during the current quiet stretch}. The silent count is what the
    next alert reports, so nothing measured is ever actually lost — the checks
    still ran, they just did not each buy a message.
    """
    if incident_id:
        clause, args = "incident_id=?", (incident_id,)
    else:
        clause, args = "account_key=?", (account_key,)
    table = "twitter_ghost_monitor_notifications"
    sent = conn.execute(
        "SELECT COUNT(*) AS n FROM %s WHERE kind=? AND sent_at IS NOT NULL "
        "AND %s" % (table, clause), (N_ONGOING,) + args).fetchone()["n"]
    last = conn.execute(
        "SELECT MAX(sent_at) AS at, MAX(id) AS id FROM %s "
        "WHERE kind IN (?,?) AND sent_at IS NOT NULL AND %s" % (table, clause),
        (N_CONFIRMED, N_ONGOING) + args).fetchone()
    silent = conn.execute(
        "SELECT COUNT(*) AS n FROM %s WHERE kind=? AND sent_at IS NULL "
        "AND id > ? AND %s" % (table, clause),
        (N_ONGOING, int(last["id"] or 0)) + args).fetchone()["n"]
    return {"sent": int(sent or 0), "last_at": last["at"], "silent": int(silent or 0)}


def _send_notification(conn, kind, row, verdict, incident_id, cycle_id, now):
    if kind == N_SUSPECTED and not get_bool("notify_suspected", conn=conn):
        return
    if kind == N_ONGOING and not get_bool("notify_ongoing", conn=conn):
        return
    if kind == N_WARNING and not get_bool("notify_warning", conn=conn):
        return
    if kind in (N_MONITOR_DOWN, N_MONITOR_UP) and \
            not get_bool("notify_monitor_errors", conn=conn):
        return
    if not _claim_notification(conn, kind, row["account_key"], incident_id, cycle_id):
        return
    ongoing = None
    if kind == N_ONGOING:
        # The claim row is inserted first and stays UNSENT when the repeat is
        # held back — that unsent row IS the record that this cycle re-confirmed
        # the ban, and it is what the next delivered alert counts and reports.
        ongoing = _ongoing_alert_stats(conn, row["account_key"], incident_id)
        if not ongoing_alert_due(ongoing["sent"], ongoing["last_at"], now):
            return
    payload = {
        "kind": kind,
        "account_key": row["account_key"],
        "handle": row["handle"],
        "number": row["account_number"],
        "confidence": verdict.get("confidence", 0.0),
        "eligible": verdict.get("eligible", 0),
        "reason": redact(verdict.get("reason") or ""),
        "cycle_id": cycle_id,
        "incident_id": incident_id,
        "at": now,
        "next_due_at": row["next_due_at"],
    }
    if kind == N_WARNING:
        payload["risk_level"] = _row_get(row, "risk_level", RISK_NONE)
        payload["risk_score"] = float(_row_get(row, "risk_score", 0.0) or 0.0)
        payload["risk_reasons"] = risk_reasons(row)
        # The signals, not just their Persian sentences: the advice is keyed
        # off the signal so it stays in step with the weights, and a reworded
        # reason can never silently drop the suggestion attached to it.
        payload["risk_signals"] = risk_signals(row)
    if kind == N_ONGOING and ongoing is not None:
        # Everything the quiet stretch swallowed, said once instead of N times.
        payload["silent_checks"] = ongoing["silent"]
        payload["repeat_number"] = ongoing["sent"] + 1
        payload["next_gap_hours"] = ongoing_gap_hours(ongoing["sent"] + 1)
        if incident_id:
            inc = conn.execute(
                "SELECT started_at, confirmations FROM "
                "twitter_ghost_monitor_incidents WHERE id=?",
                (incident_id,)).fetchone()
            if inc:
                payload["duration"] = incident_duration_text(inc["started_at"], now)
                payload["confirmations"] = inc["confirmations"]
    if kind == N_RECOVERED:
        inc = None
        if incident_id:
            inc = conn.execute(
                "SELECT started_at FROM twitter_ghost_monitor_incidents WHERE id=?",
                (incident_id,)).fetchone()
        if inc is None:
            # No incident row to read (an older record, or a state repair) — the
            # account still carries when the ban began, and saying "since <date>"
            # is strictly better than the dash this used to print.
            started = _row_get(row, "incident_started_at", None) \
                or _row_get(row, "confirmed_at", None)
            inc = {"started_at": started} if started else None
        if inc and inc["started_at"]:
            payload["started_at"] = inc["started_at"]
            payload["duration"] = incident_duration_text(inc["started_at"], now)
    sender = CTX.get("notify")
    message_id = None
    if callable(sender):
        try:
            message_id = sender(kind, payload)
        except Exception as exc:
            _log("ghost monitor: notification %s failed: %s" % (kind, type(exc).__name__))
    conn.execute(
        "UPDATE twitter_ghost_monitor_notifications SET sent_at=?, message_id=? "
        "WHERE dedup_key=?",
        (now, message_id if isinstance(message_id, int) else None,
         _dedup_key(kind, row["account_key"], incident_id, cycle_id)))


def notify_observer_down(observer_id, reason=""):
    """A dead observer session is announced immediately, not after two cycles.

    With a single configured observer this blinds the whole monitor, and the fix
    is a 60-second re-upload — so waiting 6 hours to mention it would be the
    wrong trade. De-duplicated per (observer, cookie file), so it fires once per
    broken session and goes quiet again as soon as a new jar is uploaded.
    """
    try:
        conn = db()
    except Exception:
        return
    try:
        if not get_bool("notify_monitor_errors", conn=conn):
            return
        fingerprint = get_setting("observer_source_fingerprint", "", conn=conn) or "-"
        key = "observer_down:%s:%s" % (observer_id, fingerprint)
        cur = conn.execute(
            "INSERT OR IGNORE INTO twitter_ghost_monitor_notifications "
            "(dedup_key, kind, created_at) VALUES (?,?,?)",
            (key, N_OBSERVER_DOWN, _now_iso()))
        if cur.rowcount != 1:
            conn.commit()
            return
        sender = CTX.get("notify")
        if callable(sender):
            try:
                sender(N_OBSERVER_DOWN,
                       {"kind": N_OBSERVER_DOWN, "observer_id": observer_id,
                        "reason": redact(reason)[:_MAX_EVIDENCE_CHARS],
                        "at": _now()})
            except Exception as exc:
                _log("ghost monitor: observer_down alert failed: %s"
                     % type(exc).__name__)
        conn.execute(
            "UPDATE twitter_ghost_monitor_notifications SET sent_at=? "
            "WHERE dedup_key=?", (_now(), key))
        conn.commit()
    except sqlite3.Error:
        pass
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Circuit breaker — one broken endpoint must not produce 34 identical failures
# ---------------------------------------------------------------------------

_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN = 1800


def _breaker_read(conn):
    try:
        raw = get_setting("breaker_state", "{}", conn=conn)
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def breaker_open(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        data = _breaker_read(conn)
        return float(data.get("open_until") or 0) > _now(), data
    finally:
        if own:
            conn.close()


def _breaker_record(conn, category):
    """Global failures trip the breaker; any account-level success resets it."""
    if category == E_CIRCUIT_OPEN:
        # A short-circuited check carries no new information about the endpoint.
        # Counting it as a fresh failure would re-arm the cooldown on every
        # skipped account, so the breaker could never close again — a deadlock
        # that only ends when the process restarts.
        return _breaker_read(conn)
    data = _breaker_read(conn)
    if category in TRANSPORT_ERRORS:
        streak = int(data.get("streak") or 0) + 1
        data = {"streak": streak, "category": category,
                "open_until": _now() + _BREAKER_COOLDOWN
                if streak >= _BREAKER_THRESHOLD else 0}
    else:
        data = {"streak": 0, "category": "", "open_until": 0}
    set_setting("breaker_state", json.dumps(data), conn=conn)
    return data


# ---------------------------------------------------------------------------
# One account check — the orchestration of everything above
# ---------------------------------------------------------------------------

def check_account(account, source=SRC_SCHEDULED, adapter=None, pool=None,
                  settings=None, conn=None, cycle_id=None, job_id=None,
                  is_confirmation=False):
    """Probe one account and return the check payload (no DB writes).

    Kept free of persistence so it can be driven straight from a fixture in the
    tests; `record_check` is the write half.
    """
    settings = settings or settings_snapshot(conn=conn)
    pool = pool if pool is not None else ObserverPool()
    adapter = adapter or XAdapter(pool, settings)
    min_evidence = int(float(settings.get("min_evidence",
                                          DEFAULT_SETTINGS["min_evidence"])))
    started = _now()
    account = dict(account)
    handle = account.get("handle") or display_handle(account.get("account_key"))
    base = {"account_key": account.get("account_key"), "handle": handle,
            "source": source, "started_at": started, "cycle_id": cycle_id,
            "job_id": job_id, "observer_id": "", "evidences": [],
            "x_user_id": account.get("x_user_id") or ""}

    #: Filled by the profile read below, so a suspended or protected author is
    #: diagnosed by the rule that actually fires first — AUTHOR_STATE_DROPS
    #: sits at the very top of the published rule order, above every label.
    seen_profile = {}

    def finish(verdict, evidences=(), observer_id=""):
        base.update({"evidences": list(evidences), "observer_id": observer_id,
                     "finished_at": _now(), "verdict": verdict,
                     "diagnosis": diagnose_check(evidences, seen_profile)})
        return base

    open_now, _ = breaker_open(conn=conn)
    if open_now:
        return finish(classify([{"verdict": R_UNKNOWN_ERROR,
                                 "error_category": E_CIRCUIT_OPEN}],
                               min_evidence=min_evidence))

    # -- profile (guest-capable) -------------------------------------------
    try:
        profile = adapter.lookup_user(handle)
    except ObserverError as exc:
        verdict = classify([{"verdict": R_UNKNOWN_ERROR,
                             "error_category": exc.category}],
                           min_evidence=min_evidence)
        verdict["reason"] = redact("خواندن پروفایل ناموفق بود: %s" % exc.message)
        return finish(verdict)
    if not profile.get("ok"):
        verdict = classify([], min_evidence=min_evidence)
        verdict.update({"state": S_UNTESTABLE, "confidence": 0.0,
                        "error_category": E_PRIVATE if "protect" in profile["reason"]
                        else E_DELETED,
                        "reason": "این اکانت برای یک ناظر بی‌طرف در دسترس نیست (%s)"
                                  % profile["reason"][:40]})
        return finish(verdict)
    base["x_user_id"] = profile.get("id") or ""
    account["x_user_id"] = base["x_user_id"]
    seen_profile.update(profile)
    if profile.get("protected"):
        verdict = classify([], min_evidence=min_evidence)
        verdict.update({"state": S_UNTESTABLE, "error_category": E_PRIVATE,
                        "reason": "اکانت خصوصی است — ریپلای‌هایش برای عموم قابل دیدن نیست"})
        return finish(verdict)

    # -- an authenticated neutral observer is required past this point ------
    # Self-exclusion happens here: an observer may judge every account except
    # its own, because an account always sees its own replies.
    observer, excluded = None, []
    while True:
        candidate = pool.pick(exclude=excluded)
        if candidate is None:
            break
        if not pool.verify(candidate):
            excluded.append(candidate.id)
            continue
        if pool.is_self_for(candidate, account):
            excluded.append(candidate.id)
            continue
        observer = candidate
        break
    if observer is None:
        verdict = classify([{"verdict": R_UNKNOWN_ERROR,
                             "error_category": E_OBSERVER_UNCONFIGURED}],
                           min_evidence=min_evidence)
        if not pool.has_authed():
            verdict["reason"] = (
                "هیچ ناظر بی‌طرفی تنظیم نشده — فایل کوکی اکانت ناظر را با نامی "
                "که «%s» در آن باشد در پوشهٔ «%s» آپلود کن"
                % (COOKIE_NAME_KEY, COOKIE_FOLDER))
        elif excluded:
            verdict["reason"] = ("تنها ناظر موجود، خودِ همین اکانت است — یک "
                                 "اکانت نمی‌تواند دربارهٔ دیده‌شدن خودش قضاوت کند")
        else:
            verdict["reason"] = "همهٔ ناظرها در حال استراحت‌اند"
        return finish(verdict)

    # -- how does this observer stand toward this account? -------------------
    relation = observer_relation(conn, adapter, observer,
                                 account.get("account_key"), handle) \
        if conn is not None else dict(NEUTRAL_RELATION)
    if relation_blocks_view(relation):
        verdict = classify([], min_evidence=min_evidence)
        verdict.update({"state": S_UNTESTABLE, "error_category": E_BLOCKED,
                        "reason": "بین ناظر و این اکانت بلاک وجود دارد، پس ریپلای‌هایش "
                                  "برای این ناظر دیده نمی‌شود — این نشانهٔ "
                                  "گوست‌بن نیست"})
        return finish(verdict, observer_id=observer.id)

    # -- reply discovery ----------------------------------------------------
    try:
        recent = adapter.recent_replies(profile["id"], observer)
    except ObserverError as exc:
        pool.penalise(observer, exc.category, getattr(exc, "retry_after", 0),
                      conn=conn)
        verdict = classify([{"verdict": R_UNKNOWN_ERROR,
                             "error_category": exc.category}],
                           min_evidence=min_evidence)
        verdict["reason"] = redact("پیدا کردن ریپلای‌ها ناموفق بود: %s" % exc.message)
        return finish(verdict, observer_id=observer.id)
    selected = select_replies(recent, account.get("account_key"), settings, started)
    if not selected:
        verdict = classify([], min_evidence=min_evidence)
        verdict["reason"] = reply_pool_diagnosis(
            recent, account.get("account_key"), settings, started)
        return finish(verdict, observer_id=observer.id)

    # -- probe replies until the answer is settled -------------------------
    # Stop the moment a reply is seen: visibility is proof, and a healthy
    # account therefore costs one probe instead of a fixed batch. Keep going
    # only while absences are still not improbable enough to convict.
    ban_probability = float(settings.get("ban_probability",
                                         DEFAULT_SETTINGS["ban_probability"]))
    evidences = []
    for reply in selected:
        evidences.append(probe_reply(adapter, reply, account, observer, settings,
                                     relation=relation))
        last = evidences[-1].get("verdict")
        if last in (R_VISIBLE_MAIN, R_VISIBLE_SHOW_MORE):
            break
        if last == R_UNKNOWN_ERROR and \
                evidences[-1].get("error_category") in TRANSPORT_ERRORS:
            break
        confirmed_absences = sum(
            1 for e in evidences if e.get("verdict") == R_MISSING_FROM_CONVERSATION)
        if confirmed_absences >= min_evidence and \
                absence_probability(evidences) <= ban_probability:
            break
    pool.mark_ok(observer, conn=conn)
    verdict = classify(evidences, min_evidence=min_evidence,
                       is_confirmation=is_confirmation,
                       prev_state=account.get("state") or S_UNINITIALIZED,
                       settings=settings)
    return finish(verdict, evidences=evidences, observer_id=observer.id)


def record_check(payload, conn=None, min_clean_for_recovery=2):
    """Persist a check, run the state machine, fire notifications, queue
    follow-ups. Everything happens in one transaction so a crash mid-way cannot
    leave a half-applied transition."""
    own = conn is None
    conn = conn or db()
    try:
        with _STATE_LOCK:
            account_key = payload["account_key"]
            verdict = payload["verdict"]
            now = payload.get("finished_at") or _now()
            row = conn.execute(
                "SELECT * FROM twitter_ghost_monitor_state WHERE account_key=?",
                (account_key,)).fetchone()
            if row is None:
                sync_accounts(conn=conn)
                row = conn.execute(
                    "SELECT * FROM twitter_ghost_monitor_state WHERE account_key=?",
                    (account_key,)).fetchone()
            if row is None:
                return None
            if payload.get("x_user_id"):
                account_key = reconcile_identity(conn, account_key,
                                                 payload["x_user_id"],
                                                 payload.get("handle") or row["handle"])
                row = conn.execute(
                    "SELECT * FROM twitter_ghost_monitor_state WHERE account_key=?",
                    (account_key,)).fetchone()

            counts = verdict.get("counts") or {}
            views_median, engagement_median = check_reach(
                payload.get("evidences") or [])
            cur = conn.execute(
                "INSERT INTO twitter_ghost_monitor_checks "
                "(account_key, handle, cycle_id, job_id, source, started_at, "
                " finished_at, observer_id, parser_version, classifier_version, "
                " result_state, confidence, eligible_replies, visible_main, "
                " visible_show_more, missing, direct_not_visible, probe_errors, "
                " error_category, reason, details_json, biased_evidence, "
                " coverage, reply_views_median, reply_engagement_median, "
                " vf_json, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (account_key, row["handle"], payload.get("cycle_id"),
                 payload.get("job_id"), payload.get("source"),
                 payload.get("started_at"), now, payload.get("observer_id"),
                 PARSER_VERSION, CLASSIFIER_VERSION, verdict["state"],
                 verdict.get("confidence", 0.0), verdict.get("eligible", 0),
                 counts.get(R_VISIBLE_MAIN, 0), counts.get(R_VISIBLE_SHOW_MORE, 0),
                 counts.get(R_MISSING_FROM_CONVERSATION, 0),
                 counts.get(R_DIRECT_NOT_VISIBLE, 0), counts.get(R_UNKNOWN_ERROR, 0),
                 verdict.get("error_category") or "",
                 redact(verdict.get("reason") or "")[:_MAX_EVIDENCE_CHARS],
                 json.dumps({"deboost": verdict.get("reply_deboost", 0),
                             "absence_p": round(verdict.get("absence_p", 1.0), 4),
                             "crowded": counts.get(R_UNPROVEN_CROWDED, 0)}),
                 int(verdict.get("biased_evidence") or 0),
                 float(verdict.get("coverage") or 0.0),
                 views_median, engagement_median,
                 json.dumps(payload.get("diagnosis") or {}, ensure_ascii=False),
                 _now_iso(now)))
            check_id = cur.lastrowid
            for ev in payload.get("evidences") or []:
                conn.execute(
                    "INSERT INTO twitter_ghost_monitor_reply_evidence "
                    "(check_id, account_key, reply_id, parent_id, conversation_id, "
                    " reply_created_at, verdict, direct_visible, parent_visible, "
                    " main_thread_visible, show_more_visible, structurally_valid, "
                    " cursor_pages, observer_id, parser_version, error_category, "
                    " reason, observer_follows_target, thread_size, coverage, "
                    " reply_views, reply_likes, reply_engagements, "
                    " logged_out_visible, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (check_id, account_key, ev.get("reply_id"), ev.get("parent_id"),
                     ev.get("conversation_id"), ev.get("reply_created_at"),
                     ev.get("verdict"), ev.get("direct_visible"),
                     ev.get("parent_visible"), ev.get("main_thread_visible"),
                     ev.get("show_more_visible"), ev.get("structurally_valid"),
                     ev.get("cursor_pages", 0), ev.get("observer_id"),
                     PARSER_VERSION, ev.get("error_category") or "",
                     redact(ev.get("reason") or "")[:_MAX_EVIDENCE_CHARS],
                     int(ev.get("observer_follows_target") or 0),
                     ev.get("thread_size"), float(ev.get("coverage") or 0.0),
                     _views_or_unknown(ev.get("reply_views")),
                     int(ev.get("reply_likes") or 0),
                     int(ev.get("reply_engagements") or 0),
                     ev.get("logged_out_visible"),
                     _now_iso(now)))

            # One entry per REPLY. The running product this replaces counted
            # the same reply once per hour, which is what made the monitor
            # convict (and then un-convict) healthy accounts all week.
            ledger, ledger_p = absence_ledger_update(
                _row_get(row, "absence_ledger", ""),
                payload.get("evidences") or [], now=now,
                ttl_seconds=int(float(get_setting(
                    "max_reply_age_days",
                    DEFAULT_SETTINGS["max_reply_age_days"],
                    conn=conn))) * 86400)

            step = transition(dict(row), verdict, source=payload.get("source"),
                              cycle_id=payload.get("cycle_id"), now=now,
                              min_clean_for_recovery=min_clean_for_recovery,
                              ledger_p=ledger_p)
            incident_id = row["current_incident_id"]
            if step["incident"]:
                incident_id = _apply_incident(conn, row, step["incident"], verdict,
                                              now, check_id)
            updates = dict(step["updates"])
            # transition() clears the ledger on a sighting by writing "";
            # anything else keeps the freshly folded one.
            if updates.get("absence_ledger") != "":
                updates["absence_ledger"] = (
                    json.dumps(ledger, ensure_ascii=False) if ledger else "")
            # The incident the notifications are ABOUT, which on a recovery is
            # the one just closed. Detaching it from the account (below) must
            # not detach it from the message: the recovery alert reads the
            # incident to say how long the ban lasted — without it that line
            # rendered as a bare «—» — and its dedup key is per-incident, so a
            # None here silently keyed every recovery an account ever had to
            # the same row and the second one would never have been sent.
            notify_incident_id = incident_id
            if step["incident"] == "recover":
                incident_id = None
            updates["current_incident_id"] = incident_id
            updates["last_check_id"] = check_id
            updates["last_job_id"] = payload.get("job_id")
            updates["next_due_at"] = _next_due(conn, now)
            updates["updated_at"] = _now_iso(now)
            # The named rule rides along with the state. Kept only while it
            # says something: a HEALTHY or UNKNOWN diagnosis is cleared rather
            # than stored, so a screen never shows a stale accusation next to
            # an account that has since been seen.
            diagnosis = payload.get("diagnosis") or {}
            updates["vf_json"] = (
                json.dumps(diagnosis, ensure_ascii=False)
                if diagnosis.get("family") not in (None, _xalg.D_HEALTHY,
                                                   _xalg.D_UNKNOWN) else "")

            # ---- early-warning risk layer ---------------------------------
            # Computed from the freshly written check onward, and only for an
            # account that is not already convicted: once it IS ghost-banned,
            # warning about the risk of one is noise.
            notifications = list(step["notifications"])
            risk = {"level": RISK_NONE, "score": 0.0, "reasons": [],
                    "signals": []}
            previous_level = str(_row_get(row, "risk_level", RISK_NONE))

            if step["state"] in (S_GHOST_BANNED, S_RECOVERY_PENDING):
                # An open incident supersedes the warning entirely.
                updates["risk_level"] = RISK_NONE
                updates["risk_score"] = 0.0
                updates["risk_reasons_json"] = ""
                updates["risk_since_at"] = None
                updates["risk_updated_at"] = now
            else:
                # Only evidence gathered SINCE the last incident closed may
                # argue that a new one is coming. Without this floor the eight
                # checks behind a warning were the ban's own checks, so the
                # very moment an account recovered it was warned about — a
                # «برگشت» and a «هشدار» in the same second, which is exactly
                # what the owner reported. `recovered_at` is written by the
                # same transaction, so read the value being written.
                since = updates.get("recovered_at") or _row_get(
                    row, "recovered_at", 0) or 0
                history = [dict(h) for h in conn.execute(
                    "SELECT result_state, visible_main, visible_show_more, "
                    "missing, coverage, reply_views_median, "
                    "reply_engagement_median FROM twitter_ghost_monitor_checks "
                    "WHERE account_key=? AND started_at >= ? "
                    "ORDER BY id DESC LIMIT ?",
                    (account_key, float(since),
                     int(float(get_setting(
                         "warn_window_checks",
                         DEFAULT_SETTINGS["warn_window_checks"],
                         conn=conn))))).fetchall()]

                state_for_risk = dict(row)
                # The CUMULATIVE probability the state machine just settled on,
                # not this pass's own. `classify` reports a per-pass absence_p
                # on every verdict — including HEALTHY — while `transition`
                # resets the stored value to 1.0 on a sighting and multiplies it
                # across inconclusive passes. Reading the pass value here warned
                # about accounts that had just been proven healthy, and missed
                # the accounts whose stored probability was genuinely creeping
                # toward the ban threshold.
                state_for_risk["absence_p"] = updates.get(
                    "absence_p", _row_get(row, "absence_p", 1.0))
                # assess_risk reads the PREVIOUS level for its hysteresis;
                # dict(row) already carries it, this only makes it explicit.
                state_for_risk["risk_level"] = previous_level

                risk = assess_risk(state_for_risk, history,
                                   settings_snapshot(conn=conn))

                updates["risk_level"] = risk["level"]
                updates["risk_score"] = risk["score"]
                updates["risk_reasons_json"] = json.dumps(
                    {"reasons": [redact(r)[:_MAX_EVIDENCE_CHARS]
                                 for r in risk["reasons"]],
                     "signals": risk["signals"],
                     "considered": risk.get("considered", 0)},
                    ensure_ascii=False)
                updates["risk_updated_at"] = now

                if risk["level"] == RISK_WARN and previous_level != RISK_WARN:
                    updates["risk_since_at"] = now
                    # Only a row the screens will actually SHOW as warned may
                    # send the alert, or the message and the dashboard would
                    # disagree — and a CONFIRMING account is one check from a
                    # verdict of its own. See _RISK_BEARING_STATES.
                    if (get_bool("notify_warning", conn=conn)
                            and step["state"] in _RISK_BEARING_STATES):
                        notifications.append(N_WARNING)
                elif risk["level"] != RISK_WARN:
                    updates["risk_since_at"] = None

                if risk.get("views_baseline") is not None:
                    updates["views_baseline"] = risk["views_baseline"]
                if risk.get("engagement_baseline") is not None:
                    updates["engagement_baseline"] = risk["engagement_baseline"]

            updates["reply_deboost"] = int(verdict.get("reply_deboost") or 0)

            if notifications:
                updates["last_notification_kind"] = notifications[-1]
                updates["last_notification_at"] = now
            columns = ", ".join("%s=?" % k for k in updates)
            conn.execute(
                "UPDATE twitter_ghost_monitor_state SET %s, version=version+1 "
                "WHERE account_key=?" % columns,
                list(updates.values()) + [account_key])

            _breaker_record(conn, verdict.get("error_category") or "")

            fresh = conn.execute(
                "SELECT * FROM twitter_ghost_monitor_state WHERE account_key=?",
                (account_key,)).fetchone()
            for kind in notifications:
                _send_notification(conn, kind, fresh, verdict, notify_incident_id,
                                   payload.get("cycle_id"), now)
            for source_kind, flavour in step["followups"]:
                _enqueue_followup(conn, account_key, fresh["handle"], flavour, now)
            conn.commit()
            return {"check_id": check_id, "state": step["state"],
                    "previous": step["previous"],
                    "notifications": notifications,
                    "risk_level": risk["level"], "risk_score": risk["score"],
                    "risk_reasons": risk["reasons"],
                    "incident_id": incident_id}
    finally:
        if own:
            conn.close()


def _next_due(conn, now):
    return now + get_int("interval_hours", conn=conn) * 3600


def _enqueue_followup(conn, account_key, handle, flavour, now):
    delay = get_int("confirmation_delay_minutes", conn=conn) * 60
    jitter = get_int("confirmation_jitter_minutes", conn=conn) * 60
    due = now + delay + random.uniform(0, max(0, jitter))
    enqueue(conn, account_key, handle, SRC_CONFIRMATION, priority=10, due_at=due)


# ---------------------------------------------------------------------------
# Durable queue
# ---------------------------------------------------------------------------

def enqueue(conn, account_key, handle, source, priority=0, due_at=None,
            batch_id=None, cycle_id=None):
    """Add a job unless the account already has one live.

    The unique partial index does the real work; catching IntegrityError is how
    manual and scheduled scans agree on a single probe per account instead of
    racing. Returns the job id, or None when a live job already existed.
    """
    now_iso = _now_iso()
    try:
        cur = conn.execute(
            "INSERT INTO twitter_ghost_monitor_queue "
            "(account_key, handle, source, priority, due_at, state, batch_id, "
            " cycle_id, created_at, updated_at) "
            "VALUES (?,?,?,?,?,'pending',?,?,?,?)",
            (account_key, handle, source, int(priority),
             float(due_at if due_at is not None else _now()), batch_id, cycle_id,
             now_iso, now_iso))
        return cur.lastrowid
    except sqlite3.IntegrityError:
        # A confirmation job outranks whatever is already waiting, so promote
        # the existing row rather than silently dropping the priority signal.
        if int(priority) > 0:
            conn.execute(
                "UPDATE twitter_ghost_monitor_queue "
                "SET priority=?, source=?, due_at=MIN(due_at, ?), updated_at=? "
                "WHERE account_key=? AND state='pending' AND priority < ?",
                (int(priority), source,
                 float(due_at if due_at is not None else _now()), now_iso,
                 account_key, int(priority)))
        return None


def recover_stale_jobs(conn):
    """Crash/restart safety: a job left 'running' past its lease is debris."""
    cutoff = _now() - _LEASE_SECONDS
    cur = conn.execute(
        "UPDATE twitter_ghost_monitor_queue SET state='pending', claimed_at=NULL, "
        "updated_at=? WHERE state='running' AND COALESCE(claimed_at,0) < ?",
        (_now_iso(), cutoff))
    return cur.rowcount


def claim_job(conn):
    """Atomically take the next due job. Concurrency stays at one by design."""
    with _STATE_LOCK:
        running = conn.execute(
            "SELECT COUNT(*) AS n FROM twitter_ghost_monitor_queue "
            "WHERE state='running'").fetchone()["n"]
        if running >= max(1, get_int("max_concurrency", conn=conn)):
            return None
        row = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_queue "
            "WHERE state='pending' AND due_at<=? "
            "ORDER BY priority DESC, due_at ASC, id ASC LIMIT 1",
            (_now(),)).fetchone()
        if row is None:
            return None
        cur = conn.execute(
            "UPDATE twitter_ghost_monitor_queue SET state='running', claimed_at=?, "
            "attempts=attempts+1, updated_at=? WHERE id=? AND state='pending'",
            (_now(), _now_iso(), row["id"]))
        conn.commit()
        if cur.rowcount != 1:
            return None
        return row


def finish_job(conn, job_id, state="done", error=None):
    conn.execute(
        "UPDATE twitter_ghost_monitor_queue SET state=?, last_error=?, updated_at=? "
        "WHERE id=?", (state, redact(error or "")[:200], _now_iso(), job_id))
    conn.commit()


def cancel_batch(batch_id, conn=None):
    """Cooperative cancel: the running account finishes, the rest are dropped."""
    own = conn is None
    conn = conn or db()
    try:
        set_setting("cancel_batch", str(batch_id), conn=conn)
        cur = conn.execute(
            "UPDATE twitter_ghost_monitor_queue SET state='cancelled', updated_at=? "
            "WHERE batch_id=? AND state='pending'", (_now_iso(), batch_id))
        conn.commit()
        return cur.rowcount
    finally:
        if own:
            conn.close()


def batch_cancelled(conn, batch_id):
    return bool(batch_id) and get_setting("cancel_batch", "", conn=conn) == str(batch_id)


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def plan_cycle(conn, source=SRC_SCHEDULED, batch_id=None, account_keys=None):
    """Spread the due accounts across the configured window.

    Spacing is derived from the live account count, so 3 accounts and 300
    accounts both land inside the window while never dropping below the minimum
    inter-account gap.
    """
    sync_accounts(conn=conn)
    rows = active_accounts(conn=conn)
    if account_keys is not None:
        wanted = set(account_keys)
        rows = [r for r in rows if r["account_key"] in wanted]
    if not rows:
        return {"cycle_id": None, "planned": 0, "spacing": 0}
    now = _now()
    spread = max(0, get_int("spread_minutes", conn=conn) * 60)
    min_gap = max(1, get_int("min_gap_seconds", conn=conn))
    spacing = max(min_gap, (spread / len(rows)) if len(rows) > 1 else min_gap)
    cycle_id = "%s-%s" % (datetime.fromtimestamp(now, timezone.utc)
                          .strftime("%Y%m%dT%H%M%S"),
                          "manual" if source == SRC_MANUAL else "auto")
    conn.execute(
        "INSERT OR REPLACE INTO twitter_ghost_monitor_cycles "
        "(cycle_id, started_at, planned, spread_seconds, source, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (cycle_id, now, len(rows), int(spacing * max(0, len(rows) - 1)), source,
         _now_iso(now)))
    planned = 0
    for index, row in enumerate(rows):
        # A manual "check all now" is still sequential, but it must not sit
        # behind an hour-long spread — it uses the minimum gap instead.
        offset = index * (min_gap if source == SRC_MANUAL else spacing)
        jitter = random.uniform(0, min_gap * 0.5) if source != SRC_MANUAL else 0
        job = enqueue(conn, row["account_key"], row["handle"], source,
                      priority=5 if source == SRC_MANUAL else 0,
                      due_at=now + offset + jitter, batch_id=batch_id,
                      cycle_id=cycle_id)
        if job:
            planned += 1
    set_setting("last_cycle_started_at", str(now), conn=conn)
    if source == SRC_SCHEDULED:
        set_setting("next_cycle_at",
                    str(now + get_int("interval_hours", conn=conn) * 3600),
                    conn=conn)
    conn.commit()
    return {"cycle_id": cycle_id, "planned": planned, "spacing": spacing,
            "total": len(rows)}


def due_for_cycle(conn):
    if not get_bool("enabled", conn=conn):
        return False
    try:
        next_at = float(get_setting("next_cycle_at", "0", conn=conn) or 0)
    except (TypeError, ValueError):
        next_at = 0.0
    if next_at <= 0:
        return True
    return _now() >= next_at


def start_manual_scan(conn=None, account_keys=None):
    """Queue every current X account for an immediate sequential pass."""
    own = conn is None
    conn = conn or db()
    try:
        batch_id = "m%d" % int(_now())
        set_setting("cancel_batch", "", conn=conn)
        plan = plan_cycle(conn, source=SRC_MANUAL, batch_id=batch_id,
                          account_keys=account_keys)
        plan["batch_id"] = batch_id
        set_setting("active_batch", batch_id, conn=conn)
        conn.commit()
        return plan
    finally:
        if own:
            conn.close()


def batch_progress(batch_id, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM twitter_ghost_monitor_queue "
            "WHERE batch_id=? GROUP BY state", (batch_id,)).fetchall()
        by_state = {r["state"]: r["n"] for r in rows}
        total = sum(by_state.values())
        running = conn.execute(
            "SELECT handle FROM twitter_ghost_monitor_queue "
            "WHERE batch_id=? AND state='running' LIMIT 1", (batch_id,)).fetchone()
        cycle = conn.execute(
            "SELECT cycle_id FROM twitter_ghost_monitor_queue "
            "WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone()
        results = {}
        if cycle:
            for row in conn.execute(
                    "SELECT result_state, COUNT(*) AS n "
                    "FROM twitter_ghost_monitor_checks WHERE cycle_id=? "
                    "GROUP BY result_state", (cycle["cycle_id"],)):
                results[row["result_state"]] = row["n"]
        started = conn.execute(
            "SELECT started_at FROM twitter_ghost_monitor_cycles WHERE cycle_id=?",
            (cycle["cycle_id"],)).fetchone() if cycle else None
        warning = 0
        if cycle:
            warning = conn.execute(
                "SELECT COUNT(*) AS n FROM twitter_ghost_monitor_checks c "
                "JOIN twitter_ghost_monitor_state s "
                "  ON s.account_key = c.account_key "
                "WHERE c.cycle_id=? AND s.risk_level=? "
                "AND s.state IN (?,?)",
                (cycle["cycle_id"], RISK_WARN,
                 S_HEALTHY, S_RECOVERY_PENDING)).fetchone()["n"]
        return {"batch_id": batch_id, "total": total, "warning": warning,
                "done": by_state.get("done", 0),
                "pending": by_state.get("pending", 0),
                "running": by_state.get("running", 0),
                "cancelled": by_state.get("cancelled", 0),
                "failed": by_state.get("failed", 0),
                "current": running["handle"] if running else None,
                "results": results,
                "cancel_requested": batch_cancelled(conn, batch_id),
                "started_at": started["started_at"] if started else None,
                "finished": by_state.get("pending", 0) == 0
                            and by_state.get("running", 0) == 0}
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def run_one_job(conn=None, pool=None, adapter=None):
    """Claim and execute a single job. Returns the job dict or None when idle."""
    own = conn is None
    conn = conn or db()
    try:
        recover_stale_jobs(conn)
        job = claim_job(conn)
        if job is None:
            return None
        if batch_cancelled(conn, job["batch_id"]):
            finish_job(conn, job["id"], "cancelled")
            return {"job_id": job["id"], "cancelled": True}
        row = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_state WHERE account_key=?",
            (job["account_key"],)).fetchone()
        if row is None or row["archived"]:
            finish_job(conn, job["id"], "cancelled", "account archived")
            return {"job_id": job["id"], "cancelled": True}
        settings = settings_snapshot(conn=conn)
        pool = pool if pool is not None else ObserverPool()
        try:
            payload = check_account(
                dict(row), source=job["source"], pool=pool, adapter=adapter,
                settings=settings, conn=conn, cycle_id=job["cycle_id"],
                job_id=job["id"],
                is_confirmation=job["source"] == SRC_CONFIRMATION)
        except Exception as exc:                       # never kill the worker
            finish_job(conn, job["id"], "failed", "%s" % type(exc).__name__)
            _log("ghost monitor: check crashed for %s: %s"
                 % (job["account_key"], type(exc).__name__))
            return {"job_id": job["id"], "error": type(exc).__name__}
        outcome = record_check(payload, conn=conn)
        finish_job(conn, job["id"], "done")
        conn.execute(
            "UPDATE twitter_ghost_monitor_cycles SET completed=completed+1 "
            "WHERE cycle_id=?", (job["cycle_id"],))
        remaining = conn.execute(
            "SELECT COUNT(*) AS n FROM twitter_ghost_monitor_queue "
            "WHERE cycle_id=? AND state IN ('pending','running')",
            (job["cycle_id"],)).fetchone()["n"]
        if not remaining:
            conn.execute(
                "UPDATE twitter_ghost_monitor_cycles SET finished_at=? "
                "WHERE cycle_id=? AND finished_at IS NULL", (_now(), job["cycle_id"]))
            review_cycle_health(conn, job["cycle_id"])
        conn.commit()
        return {"job_id": job["id"], "account_key": job["account_key"],
                "state": (outcome or {}).get("state"),
                "cycle_id": job["cycle_id"]}
    finally:
        if own:
            conn.close()


_MONITOR_DOWN_CYCLES = 2


def review_cycle_health(conn, cycle_id):
    """Whole-monitor health, judged once per completed cycle.

    A single broken account is that account's problem; a cycle in which EVERY
    account failed technically means the monitor itself is down, and the owner
    should hear that exactly once — not 34 false per-account alerts.
    """
    rows = conn.execute(
        "SELECT result_state, COUNT(*) AS n FROM twitter_ghost_monitor_checks "
        "WHERE cycle_id=? GROUP BY result_state", (cycle_id,)).fetchall()
    total = sum(r["n"] for r in rows)
    if not total:
        return None
    broken = sum(r["n"] for r in rows if r["result_state"] == S_MONITOR_ERROR)
    down_since = get_setting("monitor_down_since", "", conn=conn)
    if broken == total:
        streak = int(float(get_setting("monitor_down_streak", "0", conn=conn) or 0)) + 1
        set_setting("monitor_down_streak", str(streak), conn=conn)
        if not down_since:
            down_since = cycle_id
            set_setting("monitor_down_since", down_since, conn=conn)
        if streak >= _MONITOR_DOWN_CYCLES:
            reason = conn.execute(
                "SELECT reason FROM twitter_ghost_monitor_checks WHERE cycle_id=? "
                "AND result_state=? ORDER BY id DESC LIMIT 1",
                (cycle_id, S_MONITOR_ERROR)).fetchone()
            _send_monitor_alert(conn, N_MONITOR_DOWN, down_since,
                                (reason["reason"] if reason else "") or "")
        return N_MONITOR_DOWN
    streak = int(float(get_setting("monitor_down_streak", "0", conn=conn) or 0))
    set_setting("monitor_down_streak", "0", conn=conn)
    if down_since:
        set_setting("monitor_down_since", "", conn=conn)
        # "It works again" is only news if the owner was told it was broken.
        if streak >= _MONITOR_DOWN_CYCLES:
            _send_monitor_alert(conn, N_MONITOR_UP, down_since, "")
            return N_MONITOR_UP
    return None


def _send_monitor_alert(conn, kind, streak_id, reason):
    if not get_bool("notify_monitor_errors", conn=conn):
        return
    key = "%s:%s" % (kind, streak_id)
    cur = conn.execute(
        "INSERT OR IGNORE INTO twitter_ghost_monitor_notifications "
        "(dedup_key, kind, cycle_id, created_at) VALUES (?,?,?,?)",
        (key, kind, streak_id, _now_iso()))
    if cur.rowcount != 1:
        return
    sender = CTX.get("notify")
    if callable(sender):
        try:
            sender(kind, {"kind": kind, "cycle_id": streak_id,
                          "reason": redact(reason)[:_MAX_EVIDENCE_CHARS],
                          "at": _now()})
        except Exception as exc:
            _log("ghost monitor: %s alert failed: %s" % (kind, type(exc).__name__))
    conn.execute(
        "UPDATE twitter_ghost_monitor_notifications SET sent_at=? WHERE dedup_key=?",
        (_now(), key))


def tick(conn=None, pool=None, adapter=None):
    """One scheduler beat: open a cycle when due, then run at most one job."""
    own = conn is None
    conn = conn or db()
    try:
        # A re-uploaded cookie jar must take effect on the next beat, not the
        # next deploy — that is the owner's whole repair path.
        if pool is not None:
            try:
                pool.refresh(conn=conn)
            except Exception:
                pass
        if due_for_cycle(conn):
            plan_cycle(conn, source=SRC_SCHEDULED)
        _prune(conn)
        return run_one_job(conn=conn, pool=pool, adapter=adapter)
    finally:
        if own:
            conn.close()


_PRUNE_EVERY = 200
_prune_counter = [0]


def _prune(conn, force=False):
    """Bound the bulky tables. Incidents are never pruned — they are the record."""
    _prune_counter[0] += 1
    if not force and _prune_counter[0] % _PRUNE_EVERY != 0:
        return
    now = _now()
    conn.execute(
        "DELETE FROM twitter_ghost_monitor_reply_evidence WHERE created_at < ?",
        (_now_iso(now - get_int("evidence_retention_days", conn=conn) * 86400),))
    conn.execute(
        "DELETE FROM twitter_ghost_monitor_checks WHERE created_at < ?",
        (_now_iso(now - get_int("checks_retention_days", conn=conn) * 86400),))
    conn.execute(
        "DELETE FROM twitter_ghost_monitor_queue "
        "WHERE state IN ('done','cancelled','failed') AND updated_at < ?",
        (_now_iso(now - 7 * 86400),))
    conn.commit()


def _proxy_alert(kind, reason=""):
    """Tell the owner the exit died or came back. Never raises."""
    sender = CTX.get("notify")
    if not callable(sender):
        return
    try:
        sender(kind, {"kind": kind, "reason": redact(reason)[:_MAX_EVIDENCE_CHARS],
                      "at": _now()})
    except Exception as exc:
        _log("ghost monitor: %s alert failed: %s" % (kind, type(exc).__name__))


def _proxy_loop():
    """Keep testing the observer's exit, and stop the monitor if it goes.

    Waiting for a cycle to fail is not good enough. A dying proxy looks exactly
    like X being slow, so every account would turn into MONITOR_ERROR and the
    owner would be told monitoring is broken — true, but not why. Testing the
    exit directly means a dead one is a KNOWN dead one within half an hour, the
    monitor stands down instead of hunting for another way out, and the alert
    says the one thing that leads to a fix.
    """
    first = True
    while not _worker_stop.is_set():
        # A short first pass so a restart does not run for half an hour on a
        # verdict recorded before whatever caused the restart.
        if _worker_stop.wait(45 if first else _PROXY_RECHECK):
            return
        first = False
        try:
            conn = db()
            try:
                if not get_bool("enabled", conn=conn):
                    continue
                configured = observer_proxy(conn=conn)
                health = observer_proxy_health(conn=conn) or {}
            finally:
                conn.close()
            if not configured:
                # Nothing to test. The gate already refuses every read; saying
                # it again every half hour would only be noise.
                continue
            # "Never tested" is deliberately not the same as "was failing":
            # without that distinction the very first successful test after a
            # restart would announce a recovery from a failure that never
            # happened.
            known_bad = bool(health) and not health.get("ok")
            result = check_observer_proxy()
            if result["ok"] and known_bad:
                _proxy_alert(N_PROXY_UP, result["ip"])
                _log("ghost monitor: observer proxy is back (%s)" % result["ip"])
            elif not result["ok"] and not known_bad:
                _proxy_alert(N_PROXY_DOWN, result["error"])
                _log("ghost monitor: observer proxy is down")
        except Exception as exc:
            _log("ghost monitor: proxy loop error %s" % type(exc).__name__)


def _worker_loop():
    pool = ObserverPool()
    while not _worker_stop.is_set():
        try:
            outcome = tick(pool=pool)
        except Exception as exc:
            outcome = None
            _log("ghost monitor: worker beat failed: %s" % type(exc).__name__)
        # Idle beats are cheap; a completed job waits out the inter-account gap
        # so the observer is never hammered.
        try:
            gap = get_int("min_gap_seconds")
        except Exception:
            gap = 20
        _worker_stop.wait(max(5, gap) if outcome else 20)


def start(**kw):
    """Configure, migrate and spawn the single monitoring worker thread."""
    global _worker_thread
    configure(**kw)
    if not CTX.get("db_path"):
        return False
    ensure_schema()
    conn = db()
    try:
        recover_stale_jobs(conn)
        sync_accounts(conn=conn)
        conn.commit()
    finally:
        conn.close()
    if _worker_thread is not None and _worker_thread.is_alive():
        return True
    _worker_stop.clear()
    _worker_thread = threading.Thread(target=_worker_loop, daemon=True,
                                      name="ghost-monitor")
    _worker_thread.start()
    global _proxy_thread
    if _proxy_thread is None or not _proxy_thread.is_alive():
        _proxy_thread = threading.Thread(target=_proxy_loop, daemon=True,
                                         name="ghost-proxy")
        _proxy_thread.start()
    return True


def stop():
    _worker_stop.set()


# ---------------------------------------------------------------------------
# Presentation — pure (text, keyboard) builders, no Telegram calls
# ---------------------------------------------------------------------------

_TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
PAGE_SIZE = 8
CB = "gb"

# Only two states are verdicts. The rest describe the absence of a verdict and
# are never dressed up as suspicion about the account.
STATE_ICON = {
    S_UNINITIALIZED: "⚪️", S_HEALTHY: "🟢", S_SUSPECTED: "⚪️",
    S_CONFIRMING: "⚪️", S_GHOST_BANNED: "👻", S_RECOVERY_PENDING: "🟢",
    S_UNTESTABLE: "⚪️", S_MONITOR_ERROR: "🛠",
}
STATE_FA = {
    S_UNINITIALIZED: "بررسی‌نشده", S_HEALTHY: "سالم",
    S_SUSPECTED: "هنوز داده کافی نیست", S_CONFIRMING: "هنوز داده کافی نیست",
    S_GHOST_BANNED: "گوست‌بن", S_RECOVERY_PENDING: "سالم",
    S_UNTESTABLE: "هنوز داده کافی نیست", S_MONITOR_ERROR: "خطای فنی",
}
# The early-warning layer adds a THIRD thing an account can be shown as. It is
# not a verdict: the account is still «سالم», but it is heading toward a ghost
# ban, which is the whole point — to see it coming instead of after the fact.
RISK_ICON = {RISK_NONE: "", RISK_WATCH: "👁", RISK_WARN: "⚠️"}
RISK_FA = {
    RISK_NONE: "",
    RISK_WATCH: "زیر نظر",
    RISK_WARN: "هشدار (در مسیر گوست‌بن)",
}
SIGNAL_FA = {
    K_DEBOOST: "ریپلای‌ها به ته ترد رانده می‌شوند",
    K_ABSENCE: "احتمال سالم‌بودن دارد کم می‌شود",
    K_MISSING: "ریپلای‌ها در مکالمه پیدا نمی‌شوند",
    K_VIEWS: "ویوی ریپلای‌ها افت کرده",
    K_ENGAGEMENT: "تعامل روی ریپلای‌ها افت کرده",
}


#: What to DO about each signal, grounded in X's own published code rather
#: than in advice-shaped sentences. A warning that names a symptom and stops
#: leaves Mohsen holding a diagnosis he cannot act on, which is how this
#: feature earned the reputation of being an alarm rather than a tool.
SIGNAL_ADVICE = {
    K_DEBOOST: ("چند روز به این اکانت استراحت بده و به جایش با اکانت‌های سالم "
                "کامنت بگذار. ته‌ترد‌رفتن یعنی ریپلای از فیلترها رد شده و روی "
                "رتبه باخته؛ فشارِ بیشتر آن را بدتر می‌کند نه بهتر."),
    K_ABSENCE: ("با این اکانت کامنتِ تازه نگذار تا وضعیتش روشن شود. هر ریپلایی "
                "که الان دیده نشود، فقط احتمال سالم‌بودنش را پایین‌تر می‌آورد."),
    K_MISSING: ("متنِ کامنت‌های این اکانت را با بقیه مقایسه کن: کارِ "
                "«متنِ تکراری» ایکس مخصوصِ ریپلای‌ها یک کارِ جداگانه دارد و به "
                "همهٔ اعضای خوشه برچسب COPYPASTA_SPAM می‌زند."),
    K_VIEWS: ("چند روز استراحت، و بعد کامنت‌ها را کوتاه‌تر و بدون لینک بگذار. "
              "یک لینکِ «بی‌کیفیت» کافی است تا پست برچسب SPAM_HIGH_RECALL "
              "بگیرد و از پیشنهاد به غیرفالوئرها بیفتد."),
    K_ENGAGEMENT: ("برای پست‌های خودِ این اکانت چند لایک جمع کن. مدل اسپمِ "
                   "ایکس «گزارش به ازای هر لایک» را می‌سنجد و لایک در مخرجِ "
                   "آن کسر است — اکانتی که لایک نمی‌گیرد با اولین گزارش به "
                   "سقف می‌رسد."),
}


def risk_advice(signals):
    """The suggestions for one set of risk signals, strongest first.

    Ordered by `RISK_WEIGHTS` so the advice for the heaviest signal is read
    first, and deduplicated — two signals can honestly want the same rest.
    """
    ordered = sorted(set(signals or []),
                     key=lambda k: -RISK_WEIGHTS.get(k, 0.0))
    out, seen = [], set()
    for signal in ordered:
        text = SIGNAL_ADVICE.get(signal)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


#: Risk only ever qualifies an otherwise-healthy account. One predicate so the
#: dashboard tally, the problem list, the picker and the AI can never disagree
#: about whether a given row counts as warned — and so the header's arithmetic
#: holds: «سالم» is HEALTHY + RECOVERY_PENDING minus the warned ones, which is
#: only true while a warned row is one of those two.
#:
#: CONFIRMING is deliberately not here even though its risk IS assessed and
#: stored (that is what lets the hysteresis survive a one-cycle dip): an
#: account one check away from a verdict should not be told about in the
#: meantime, or he gets «هشدار» and then «گوست‌بن» an hour later — the
#: two-messages-for-one-event pattern this whole change is removing.
_RISK_BEARING_STATES = (S_HEALTHY, S_RECOVERY_PENDING)


def risk_level_of(row):
    """The risk level that should be SHOWN for this row, or RISK_NONE."""
    if _row_get(row, "state", S_UNINITIALIZED) not in _RISK_BEARING_STATES:
        return RISK_NONE
    level = str(_row_get(row, "risk_level", RISK_NONE))
    return level if level in ALL_RISK_LEVELS else RISK_NONE


def is_warned(row):
    return risk_level_of(row) == RISK_WARN


def display_state(row):
    """(icon, label) for a row — the warning layer folded into the verdict.

    A confirmed ghost ban always wins; otherwise a warning is shown in place of
    the bare «سالم» so it cannot be scrolled past.
    """
    state = _row_get(row, "state", S_UNINITIALIZED)
    level = risk_level_of(row)
    if level == RISK_WARN:
        return RISK_ICON[RISK_WARN], RISK_FA[RISK_WARN]
    if level == RISK_WATCH:
        return RISK_ICON[RISK_WATCH], "%s (%s)" % (
            STATE_FA.get(state, state), RISK_FA[RISK_WATCH])
    return STATE_ICON.get(state, "⚪️"), STATE_FA.get(state, state)
ERROR_FA = {
    E_AUTH: "احراز هویت ناظر", E_RATE_LIMIT: "محدودیت نرخ",
    E_NETWORK: "شبکه", E_SCHEMA: "تغییر ساختار پاسخ X",
    E_HTTP_5XX: "خطای سرور X", E_DELETED: "حذف‌شده/نامرئی",
    E_PRIVATE: "خصوصی", E_BLOCKED: "بلاک", E_WITHHELD: "محدودیت منطقه‌ای",
    E_OBSERVER_UNCONFIGURED: "ناظر تنظیم نشده", E_CIRCUIT_OPEN: "قطع‌کننده فعال",
    E_CURSOR_LIMIT: "سقف پیمایش", E_UNKNOWN: "نامشخص",
}


def _esc(text):
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


# ---------------------------------------------------------------------------
# Bidirectional text — why every line below is wrapped
# ---------------------------------------------------------------------------
# These screens mix Persian (RTL) with @handles, timestamps and cycle ids
# (LTR). Telegram picks a line's base direction from its FIRST strong
# character, so a line that happens to begin with an emoji + "@Handle" was laid
# out left-to-right and the Persian half of the SAME line was then reordered
# around it — that is the "چپ و راست قاطی می‌شن" complaint, not a wording
# problem. Two rules fix it and must be kept:
#   * every line starts with RLM, so the paragraph is always RTL;
#   * every Latin run is wrapped in an isolate, so it is laid out as one
#     opaque unit instead of being reshuffled with the text around it.
# Numbers are additionally rendered in Persian digits, which read as RTL-native
# and stop counts from swapping places with their labels.
_RLM = "‏"          # right-to-left mark  — pins the base direction
_LRI = "⁦"          # left-to-right isolate
_PDI = "⁩"          # pop directional isolate
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _rtl(line):
    """One dashboard line, forced to lay out right-to-left."""
    return _RLM + line


def _ltr(text):
    """Isolate a Latin run (handle, timestamp, cycle id) inside Persian text."""
    return "%s%s%s" % (_LRI, text, _PDI)


def _fa(value):
    """Digits in Persian, so a number never jumps across its own label."""
    return str(value).translate(_FA_DIGITS)


def _pct(value):
    """A 0-100 number as «۹۰٪»."""
    try:
        return "%s٪" % _fa(int(round(float(value))))
    except (TypeError, ValueError):
        return "—"


def _ratio_pct(value):
    """A 0.0-1.0 ratio as «۹۰٪»."""
    try:
        return _pct(float(value or 0) * 100)
    except (TypeError, ValueError):
        return "—"


def _clock(ts):
    if not ts:
        return "—"
    stamp = datetime.fromtimestamp(float(ts), _TEHRAN_TZ).strftime("%Y-%m-%d %H:%M")
    return _ltr(_fa(stamp))


def _time_only(ts):
    """Just the wall clock — enough when the date is obviously today."""
    if not ts:
        return "—"
    when = datetime.fromtimestamp(float(ts), _TEHRAN_TZ)
    if when.date() == datetime.now(_TEHRAN_TZ).date():
        return "ساعت %s" % _ltr(_fa(when.strftime("%H:%M")))
    return _clock(ts)


def _ago(ts, now=None):
    if not ts:
        return "هرگز"
    delta = int((now or _now()) - float(ts))
    if delta < 0:
        return "تا %s" % _span(-delta)
    return "%s پیش" % _span(delta)


def _span(seconds):
    if seconds < 60:
        return "%s ثانیه" % _fa(seconds)
    if seconds < 3600:
        return "%s دقیقه" % _fa(seconds // 60)
    if seconds < 86400:
        return "%s ساعت" % _fa(seconds // 3600)
    return "%s روز" % _fa(seconds // 86400)


def _handle_fa(handle):
    """A @handle as one LTR block that Persian text cannot reorder."""
    return _ltr(_esc(str(handle or "—")))


#: A number standing on its own — not part of @handle123, a domain or an id.
_STANDALONE_NUMBER = re.compile(r"(?<![A-Za-z0-9_@./:-])\d+(?![A-Za-z0-9_@./-])")


def _fa_text(text):
    """Persian digits inside generated Persian prose (evidence, reasons).

    Only free-standing numbers are converted: «در 2 مکالمه» reads badly beside
    Persian digits everywhere else, but rewriting the digits inside a handle or
    an id would make it wrong to copy.
    """
    return _STANDALONE_NUMBER.sub(lambda m: _fa(m.group()), str(text or ""))


def overview(conn=None):
    """Everything the dashboard header needs, in one read."""
    own = conn is None
    conn = conn or db()
    try:
        sync_accounts(conn=conn)
        conn.commit()
        rows = active_accounts(conn=conn)
        counts = {}
        deboost = 0
        warning_rows = []
        watch = 0
        for row in rows:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
            deboost += 1 if row["reply_deboost"] else 0
            # A warning means "otherwise HEALTHY, but declining", so only a
            # healthy row can carry one (risk_level_of enforces that). Counting
            # a MONITOR_ERROR/UNTESTABLE row that still holds a stale warning
            # would both double-count it and subtract it from the سالم tally.
            level = risk_level_of(row)
            if level == RISK_WARN:
                warning_rows.append(row)
            elif level == RISK_WATCH:
                watch += 1
        running = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_queue WHERE state='running' "
            "LIMIT 1").fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM twitter_ghost_monitor_queue "
            "WHERE state='pending'").fetchone()["n"]
        last_cycle = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_cycles "
            "WHERE finished_at IS NOT NULL ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        try:
            next_at = float(get_setting("next_cycle_at", "0", conn=conn) or 0)
        except (TypeError, ValueError):
            next_at = 0.0
        pool = ObserverPool()
        observers = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_observers").fetchall()
        cookie_file = observer_file_status(conn=conn)
        observer_error = get_setting("observer_source_error", "", conn=conn)
        proxy_url = observer_proxy(conn=conn)
        proxy_state = observer_proxy_health(conn=conn)
        _proxy, proxy_block = proxy_gate(conn=conn)
        open_breaker, breaker = breaker_open(conn=conn)
        return {
            "rows": rows, "counts": counts, "total": len(rows),
            "deboost": deboost, "pending": pending,
            "warning_rows": warning_rows, "warning": len(warning_rows),
            "watch": watch,
            "running": running["handle"] if running else None,
            "last_cycle": last_cycle, "next_cycle_at": next_at,
            "enabled": get_bool("enabled", conn=conn),
            "interval_hours": get_int("interval_hours", conn=conn),
            "spread_minutes": get_int("spread_minutes", conn=conn),
            "has_observer": pool.has_authed(),
            "observers": observers,
            "cookie_file": cookie_file,
            "observer_error": observer_error,
            # Redacted at the source: this ends up in Telegram messages and the
            # password in a proxy URL is the whole secret.
            "proxy": redact_proxy(proxy_url),
            "proxy_set": bool(proxy_url),
            "proxy_ip": proxy_state.get("ip") or "",
            "proxy_ok": bool(proxy_state.get("ok")),
            "proxy_tested": bool(proxy_state),
            "proxy_error": proxy_state.get("error") or "",
            "proxy_blocked": proxy_block,
            "biased": len(biased_accounts(conn=conn)),
            "active_batch": get_setting("active_batch", "", conn=conn),
            "breaker_open": open_breaker, "breaker": breaker,
        }
    finally:
        if own:
            conn.close()


def _nav_row(page, pages, prefix):
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append({"text": "‹ قبلی", "callback_data": "%s:%d" % (prefix, page - 1)})
    row.append({"text": "%d/%d" % (page + 1, pages), "callback_data": "%s:%d" % (prefix, page)})
    if page < pages - 1:
        row.append({"text": "بعدی ›", "callback_data": "%s:%d" % (prefix, page + 1)})
    return row


def account_line(row, indent="      "):
    """Two tidy lines for one account, safe to drop into any RTL screen."""
    icon, label = display_state(row)
    number = row["account_number"]
    head = "%s %s%s — %s · اطمینان %s" % (
        icon,
        ("%s · " % _fa(number)) if number else "",
        "<b>%s</b>" % _handle_fa(row["handle"]),
        label,
        _ratio_pct(row["confidence"]))
    detail = "%sآخرین بررسی: %s · بعدی: %s" % (
        indent, _ago(row["last_checked_at"]), _time_only(row["next_due_at"]))
    return [_rtl(head), _rtl(detail)]


def dashboard_view(page=0, conn=None):
    """The main «اکانت‌های توییتر» screen.

    Laid out as titled blocks with ONE fact per line rather than long mixed
    Persian/English sentences: a run-on line such as «🟢 30 سالم · ⚠️ 1 هشدار»
    is exactly where bidi reordering made the numbers change places with their
    labels and the screen became unreadable.
    """
    data = overview(conn=conn)
    counts = data["counts"]
    lines = [_rtl("👻 <b>مانیتورینگ گوست‌بن اکانت‌های توییتر</b>"), ""]
    lines.append(_rtl("%s · %s" % (
        "🟢 مانیتورینگ روشن" if data["enabled"] else "🔴 مانیتورینگ خاموش",
        ("در حال بررسی %s" % _handle_fa(data["running"])) if data["running"]
        else ("%s کار در صف" % _fa(data["pending"]) if data["pending"]
              else "بیکار"))))
    if data["proxy_blocked"]:
        # Stated before anything else on the screen: while this is true the
        # numbers below are frozen, and every other line would otherwise read
        # as if the monitor were still working.
        lines += ["", _rtl("⛔️ <b>بررسی‌ها متوقف است — %s</b>"
                           % _esc(data["proxy_blocked"]))]
    elif not data["has_observer"]:
        lines += ["", _rtl("⚠️ <b>ناظر بی‌طرف تنظیم نشده است.</b>")]
        if data["observer_error"]:
            lines.append(_rtl("<i>%s</i>" % _esc(data["observer_error"])))
    else:
        healthy = [o for o in data["observers"] if o["state"] == "ok"]
        if healthy:
            lines.append(_rtl("🕵️ ناظر: 🟢 %s" % _handle_fa(
                ("@" + healthy[0]["screen_name"]) if healthy[0]["screen_name"]
                else healthy[0]["observer_id"])))
        else:
            lines.append(_rtl("🕵️ ناظر: 🔴 در دسترس نیست"))
        if data["cookie_file"]["present"]:
            lines.append(_rtl("      فایل کوکی: <code>%s</code>"
                              % _ltr(_esc(data["cookie_file"]["name"]))))
    if data["biased"]:
        lines.append(_rtl("⚠️ ناظر %s اکانت را فالو می‌کند — نتیجهٔ آن‌ها "
                          "کم‌اعتبارتر است." % _fa(data["biased"])))
    if data["breaker_open"]:
        lines.append(_rtl("🚧 قطع‌کننده فعال است (%s) — بررسی‌ها موقتاً متوقف‌اند."
                          % _esc(ERROR_FA.get(data["breaker"].get("category"),
                                              "نامشخص"))))

    healthy_count = max(0, counts.get(S_HEALTHY, 0)
                        + counts.get(S_RECOVERY_PENDING, 0)
                        - data.get("warning", 0))
    thin_count = (counts.get(S_UNTESTABLE, 0) + counts.get(S_UNINITIALIZED, 0)
                  + counts.get(S_SUSPECTED, 0) + counts.get(S_CONFIRMING, 0))
    lines += ["",
              _rtl("📊 <b>وضعیت %s اکانت</b>" % _fa(data["total"])),
              _rtl("🟢 سالم: <b>%s</b>" % _fa(healthy_count)),
              _rtl("⚠️ هشدار (در مسیر گوست‌بن): <b>%s</b>"
                   % _fa(data.get("warning", 0))),
              _rtl("👻 گوست‌بن: <b>%s</b>" % _fa(counts.get(S_GHOST_BANNED, 0))),
              _rtl("👁 زیر نظر: <b>%s</b>" % _fa(data.get("watch", 0))),
              _rtl("⚪️ هنوز داده کافی نیست: <b>%s</b>" % _fa(thin_count)),
              _rtl("🛠 خطای فنی: <b>%s</b>" % _fa(counts.get(S_MONITOR_ERROR, 0)))]
    if data["deboost"]:
        lines.append(_rtl("↩️ ریپلای‌های %s اکانت به ته ترد رانده می‌شوند."
                          % _fa(data["deboost"])))

    if data.get("warning"):
        # Named up front: an account heading toward a ghost ban is the single
        # most actionable thing on this screen.
        lines += ["", _rtl("⚠️ <b>دارند به گوست‌بن نزدیک می‌شوند</b>")]
        for row in data["warning_rows"][:5]:
            lines.append(_rtl("• <b>%s</b>" % _handle_fa(row["handle"])))
            lines.append(_rtl("   %s" % _esc(
                "، ".join(SIGNAL_FA.get(s, s) for s in risk_signals(row))
                or "نشانهٔ افت")))
        if data["warning"] > 5:
            lines.append(_rtl("… و %s اکانت دیگر" % _fa(data["warning"] - 5)))
    if data.get("watch"):
        lines += ["", _rtl("👁 <b>%s اکانت زیر نظر است</b>" % _fa(data["watch"]))]

    last = data["last_cycle"]
    lines += ["",
              _rtl("⏱ <b>زمان‌بندی</b>"),
              _rtl("آخرین دور کامل: %s"
                   % (_clock(last["finished_at"]) if last else "—")),
              _rtl("دور بعدی: %s" % _time_only(data["next_cycle_at"])),
              _rtl("هر %s ساعت یک دور · پخش در %s دقیقه"
                   % (_fa(data["interval_hours"]), _fa(data["spread_minutes"])))]

    rows = data["rows"]
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(int(page), pages - 1))
    window = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines += ["", _rtl("📋 <b>اکانت‌ها — صفحهٔ %s از %s</b>"
                       % (_fa(page + 1), _fa(pages)))]
    for row in window:
        lines += account_line(row)
        reasons = risk_reasons(row)
        if is_warned(row) and reasons:
            for reason in reasons[:2]:
                lines.append(_rtl("      ⚠️ <i>%s</i>" % _fa_text(_esc(reason[:180]))))
        elif row["state"] not in (S_HEALTHY, S_UNINITIALIZED) \
                and row["evidence_summary"]:
            lines.append(_rtl("      ↳ <i>%s</i>"
                              % _fa_text(_esc(row["evidence_summary"][:150]))))

    kb = []
    nav = _nav_row(page, pages, "%s:home" % CB)
    if nav:
        kb.append(nav)
    kb += [
        [{"text": "🔄 تازه‌سازی", "callback_data": "%s:home:%d" % (CB, page)},
         {"text": "🧪 بررسی همه همین حالا", "callback_data": "%s:all" % CB}],
        [{"text": "👤 بررسی یک اکانت", "callback_data": "%s:pick:0" % CB},
         {"text": "👻 اکانت‌های مشکل‌دار", "callback_data": "%s:bad:0" % CB}],
    ]
    if data.get("watch") or data.get("warning"):
        kb.append([{"text": "👁 اکانت‌های زیر نظر (%s)"
                            % _fa(data.get("watch", 0) + data.get("warning", 0)),
                    "callback_data": "%s:watch:0" % CB}])
    kb += [
        [{"text": "📜 تاریخچه", "callback_data": "%s:hist:0" % CB},
         {"text": "⚙️ تنظیمات مانیتورینگ", "callback_data": "%s:cfg" % CB}],
        [{"text": "🩺 تست ناظر", "callback_data": "%s:test" % CB}],
    ]
    if data["biased"]:
        kb.append([{"text": "⚠️ نیاز به ناظر بی‌طرف",
                    "callback_data": "%s:biased" % CB}])
    if data["running"] or data["pending"]:
        kb.append([{"text": "⛔ لغو بررسی جاری", "callback_data": "%s:cancel" % CB}])
    kb.append([{"text": "بازگشت", "callback_data": "%s:back" % CB}])
    return "\n".join(lines), kb


def progress_view(batch_id, conn=None):
    """Live manual-scan progress; re-rendered into the same message each time."""
    own = conn is None
    conn = conn or db()
    try:
        prog = batch_progress(batch_id, conn=conn)
        results = prog["results"]
        elapsed = int(_now() - (prog["started_at"] or _now()))
        total = int(prog["total"] or 0)
        done = int(prog["done"] or 0)
        pct = (done * 100.0 / total) if total else 0.0
        lines = [_rtl("🧪 <b>بررسی همهٔ اکانت‌ها</b>"), ""]
        lines.append(_rtl("%s %s" % (_ltr(progress_bar(pct)), _pct(pct))))
        lines.append(_rtl("✅ <b>%s از %s</b> بررسی شد" % (_fa(done), _fa(total))))
        lines.append(_rtl("در حال بررسی: %s"
                          % (_handle_fa(prog["current"]) if prog["current"]
                             else "—")))
        if done and not prog["finished"] and elapsed > 0:
            remaining = int((elapsed / max(1, done)) * max(0, total - done))
            if remaining > 0:
                lines.append(_rtl("⏳ حدود %s مانده" % _span(remaining)))
        lines += ["",
                  _rtl("🟢 سالم: %s" % _fa(results.get(S_HEALTHY, 0))),
                  _rtl("   ↳ ⚠️ از این‌ها %s در حالت هشدار"
                       % _fa(int(prog.get("warning") or 0))),
                  _rtl("👻 گوست‌بن: %s" % _fa(results.get(S_GHOST_BANNED, 0))),
                  _rtl("⚪️ هنوز داده کافی نیست: %s"
                       % _fa(results.get(S_UNTESTABLE, 0)
                             + results.get(S_SUSPECTED, 0)
                             + results.get(S_CONFIRMING, 0))),
                  _rtl("🛠 خطای فنی: %s" % _fa(results.get(S_MONITOR_ERROR, 0))),
                  "",
                  _rtl("⏱ زمان سپری‌شده: %s" % _span(max(0, elapsed)))]
        if prog["cancel_requested"]:
            lines.append(_rtl("⛔ لغو درخواست شد — پس از پایان اکانت جاری "
                              "متوقف می‌شود."))
        if prog["cancelled"]:
            lines.append(_rtl("لغوشده: %s" % _fa(prog["cancelled"])))
        if prog["finished"]:
            lines += ["", _rtl("✅ <b>بررسی کامل شد.</b>")]
        kb = []
        if not prog["finished"] and not prog["cancel_requested"]:
            kb.append([{"text": "⛔ لغو بررسی", "callback_data": "%s:cancel" % CB}])
        kb.append([{"text": "🔄 تازه‌سازی", "callback_data": "%s:prog:%s" % (CB, batch_id)},
                   {"text": "بازگشت", "callback_data": "%s:home:0" % CB}])
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def problem_view(page=0, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        # An account that is technically «سالم» but heading for a ghost ban
        # belongs on this screen too — it is the one where acting still helps.
        rows = [r for r in active_accounts(conn=conn)
                if r["state"] not in (S_HEALTHY, S_UNINITIALIZED)
                or is_warned(r)]
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(page), pages - 1))
        lines = [_rtl("👻 <b>اکانت‌های مشکل‌دار</b>"), ""]
        if not rows:
            lines.append(_rtl("هیچ اکانت مشکل‌داری نیست. ✅"))
        for row in rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            lines += account_line(row)
            for reason in risk_reasons(row)[:3]:
                lines.append(_rtl("      ⚠️ <i>%s</i>" % _fa_text(_esc(reason[:180]))))
            if row["evidence_summary"]:
                lines.append(_rtl("      ↳ <i>%s</i>"
                                  % _fa_text(_esc(row["evidence_summary"][:180]))))
            if row["error_category"]:
                lines.append(_rtl("      ⚠️ %s"
                                  % _esc(ERROR_FA.get(row["error_category"],
                                                      row["error_category"]))))
        kb = []
        nav = _nav_row(page, pages, "%s:bad" % CB)
        if nav:
            kb.append(nav)
        kb.append([{"text": "🔄 تازه‌سازی", "callback_data": "%s:bad:%d" % (CB, page)},
                   {"text": "بازگشت", "callback_data": "%s:home:0" % CB}])
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def watched_accounts(conn=None):
    """Every account currently carrying a risk signal, worst first.

    «زیر نظر» used to be a bare number on the dashboard with no way to find out
    WHICH accounts it meant — which is useless, because the whole point of the
    signal is to go look at those accounts. Warned accounts are included and
    sorted first: هشدار is the same ladder one rung up, and splitting them
    across two screens would hide the rung below it.
    """
    own = conn is None
    conn = conn or db()
    try:
        rows = [r for r in active_accounts(conn=conn)
                if risk_level_of(r) in (RISK_WARN, RISK_WATCH)]
        rows.sort(key=lambda r: (0 if is_warned(r) else 1,
                                 -float(_row_get(r, "risk_score", 0.0) or 0.0),
                                 str(r["handle"] or "")))
        return rows
    finally:
        if own:
            conn.close()


def watch_view(page=0, conn=None):
    """«اکانت‌های زیر نظر» — which accounts, which signal, and since when."""
    own = conn is None
    conn = conn or db()
    try:
        rows = watched_accounts(conn=conn)
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(page), pages - 1))
        warned = sum(1 for r in rows if is_warned(r))
        lines = [_rtl("👁 <b>اکانت‌های زیر نظر</b>"), ""]
        if not rows:
            lines += [_rtl("هیچ اکانتی زیر نظر نیست — هیچ نشانهٔ افتی دیده "
                           "نشده. ✅")]
        else:
            lines += [
                _rtl("هیچ‌کدام از این‌ها <b>گوست‌بن نشده‌اند</b> — روندشان "
                     "دارد بد می‌شود و هنوز می‌شود جلویش را گرفت."),
                "",
                _rtl("⚠️ هشدار: <b>%s</b> · 👁 زیر نظر: <b>%s</b>"
                     % (_fa(warned), _fa(len(rows) - warned))),
                "",
            ]
        for row in rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            lines += account_line(row)
            signals = risk_signals(row)
            if signals:
                lines.append(_rtl("      نشانه‌ها: %s" % _esc(
                    "، ".join(SIGNAL_FA.get(s, s) for s in signals))))
            for reason in risk_reasons(row)[:3]:
                lines.append(_rtl("      ↳ <i>%s</i>" % _fa_text(_esc(reason[:180]))))
            since = _row_get(row, "risk_since_at", None)
            if since:
                lines.append(_rtl("      از %s در این وضعیت است." % _ago(since)))
            lines.append(_rtl("      امتیاز خطر: %s"
                              % _fa("%.1f" % float(
                                  _row_get(row, "risk_score", 0.0) or 0.0))))
        kb = []
        nav = _nav_row(page, pages, "%s:watch" % CB)
        if nav:
            kb.append(nav)
        for row in rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            kb.append([{"text": "%s %s" % (display_state(row)[0], row["handle"]),
                        "callback_data": "%s:acct:%s" % (CB, row["account_key"])}])
        kb.append([{"text": "🔄 تازه‌سازی",
                    "callback_data": "%s:watch:%d" % (CB, page)},
                   {"text": "بازگشت", "callback_data": "%s:home:0" % CB}])
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def history_view(page=0, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        rows = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_incidents "
            "ORDER BY started_at DESC LIMIT 60").fetchall()
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(page), pages - 1))
        lines = [_rtl("📜 <b>تاریخچهٔ رویدادها</b>"), ""]
        if not rows:
            lines.append(_rtl("هنوز هیچ رویداد گوست‌بنی ثبت نشده است."))
        for row in rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            icon = {"open": "👻", "recovery_pending": "🔵",
                    "recovered": "✅"}.get(row["status"], "•")
            lines.append(_rtl("%s <b>%s</b>" % (icon, _handle_fa(row["handle"]))))
            lines.append(_rtl("      شروع: %s" % _clock(row["started_at"])))
            if row["recovered_at"]:
                lines.append(_rtl("      بازگشت: %s (مدت: %s)" % (
                    _clock(row["recovered_at"]),
                    incident_duration_text(row["started_at"],
                                           row["recovered_at"]))))
            else:
                lines.append(_rtl("      ادامه‌دار · %s بار تأیید · مدت: %s"
                                  % (_fa(row["confirmations"]),
                                     incident_duration_text(row["started_at"],
                                                            _now()))))
        kb = []
        nav = _nav_row(page, pages, "%s:hist" % CB)
        if nav:
            kb.append(nav)
        kb.append([{"text": "بازگشت", "callback_data": "%s:home:0" % CB}])
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def picker_view(page=0, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        rows = active_accounts(conn=conn)
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(page), pages - 1))
        window = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        # display_state, not STATE_ICON: an account Mohsen was just warned
        # about must not show a green 🟢 on the very screen he opens to re-check
        # it.
        kb = [[{"text": "%s %s. %s" % (display_state(r)[0],
                                       r["account_number"] or "—", r["handle"]),
                "callback_data": "%s:one:%s" % (CB, r["account_key"])}]
              for r in window]
        nav = _nav_row(page, pages, "%s:pick" % CB)
        if nav:
            kb.append(nav)
        kb.insert(0, [{"text": "🔎 نوشتن نام کاربری",
                       "callback_data": "%s:ask:0" % CB}])
        kb.append([{"text": "بازگشت", "callback_data": "%s:home:0" % CB}])
        return ("👤 <b>بررسی یک اکانت</b>\n\nنام کاربری را بنویس (مثل "
                "<code>@Saeed1683e</code>) یا از لیست انتخاب کن.\n"
                "هر اکانت توییتری را می‌شود بررسی کرد — لازم نیست در سیستم "
                "اکانت‌ها باشد.", kb)
    finally:
        if own:
            conn.close()


def ask_handle_view():
    return ("🔎 <b>بررسی با نام کاربری</b>\n\n"
            "نام کاربری را بفرست — چند تا هم می‌شود، هر کدام در یک خط.",
            [[{"text": "انصراف", "callback_data": "%s:pick:0" % CB}]])


def account_view(account_key, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_state WHERE account_key=?",
            (account_key,)).fetchone()
        if row is None:
            return "اکانت پیدا نشد.", [[{"text": "بازگشت",
                                         "callback_data": "%s:home:0" % CB}]]
        checks = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_checks WHERE account_key=? "
            "ORDER BY id DESC LIMIT 5", (account_key,)).fetchall()
        icon, label = display_state(row)
        lines = [_rtl("%s %s<b>%s</b>"
                      % (icon,
                         ("%s · " % _fa(row["account_number"]))
                         if row["account_number"] else "",
                         _handle_fa(row["handle"]))),
                 "",
                 _rtl("وضعیت: <b>%s</b>" % label),
                 _rtl("اطمینان: %s" % _ratio_pct(row["confidence"])),
                 _rtl("آخرین بررسی: %s" % _ago(row["last_checked_at"])),
                 _rtl("بررسی بعدی: %s" % _time_only(row["next_due_at"]))]
        risk_level = risk_level_of(row)
        if risk_level in (RISK_WARN, RISK_WATCH):
            reasons = risk_reasons(row)
            lines += ["",
                      _rtl("%s <b>%s</b> (امتیاز خطر %s)"
                           % (RISK_ICON[risk_level], RISK_FA[risk_level],
                              _fa("%.1f" % float(
                                  _row_get(row, "risk_score", 0.0) or 0.0))))]
            for reason in reasons:
                lines.append(_rtl("• %s" % _fa_text(_esc(reason))))
            since = _row_get(row, "risk_since_at", None)
            if since:
                lines.append(_rtl("از %s در این وضعیت است." % _ago(since)))
            advice = risk_advice(risk_signals(row))
            if advice:
                lines += ["", _rtl("✅ <b>پیشنهاد</b>")]
                for item in advice:
                    lines.append(_rtl("• %s" % _fa_text(_esc(item))))
        named = diagnosis_line(row)
        if named:
            # Which of X's own rules best explains what the observers saw.
            # Stated separately from the verdict on purpose: the verdict is
            # «is it hidden», this is «by what», and conflating them is how a
            # reach limit started getting called a ghost ban.
            lines += ["", _rtl("🔍 <b>بر پایهٔ الگوریتم ایکس</b>"),
                      _rtl(_fa_text(_esc(named)))]
            diagnosis = diagnosis_of(row) or {}
            if diagnosis.get("fa"):
                lines.append(_rtl("<i>%s</i>" % _fa_text(_esc(diagnosis["fa"]))))
            labels = diagnosis.get("labels") or []
            if labels:
                lines.append(_rtl("برچسب‌های محتمل: <code>%s</code>"
                                  % _esc("، ".join(labels[:4]))))
        if row["evidence_summary"]:
            lines.append(_rtl("شواهد: <i>%s</i>" % _fa_text(_esc(row["evidence_summary"]))))
        if row["error_category"]:
            lines.append(_rtl("خطا: %s" % _esc(ERROR_FA.get(row["error_category"],
                                                            row["error_category"]))))
        if row["reply_deboost"]:
            lines.append(_rtl("↩️ ریپلای‌ها فقط پشت «نمایش بیشتر» دیده می‌شوند."))
        if row["incident_started_at"] and row["state"] in _ACTIVE_INCIDENT:
            lines.append(_rtl("شروع رویداد: %s (مدت: %s)"
                              % (_clock(row["incident_started_at"]),
                                 incident_duration_text(row["incident_started_at"],
                                                        _now()))))
        evidence = conn.execute(
            "SELECT verdict, thread_size, coverage, reply_created_at "
            "FROM twitter_ghost_monitor_reply_evidence WHERE account_key=? "
            "ORDER BY id DESC LIMIT 4", (account_key,)).fetchall()
        if evidence:
            lines += ["", _rtl("<b>ریپلای‌های سنجیده‌شده:</b>")]
            for ev in evidence:
                mark = {R_VISIBLE_MAIN: "🟢 در ترد اصلی دیده شد",
                        R_VISIBLE_SHOW_MORE: "🟢 پشت «نمایش بیشتر» دیده شد",
                        R_MISSING_FROM_CONVERSATION: "👻 دیده نشد",
                        R_UNPROVEN_CROWDED: "⚪️ ترد خیلی شلوغ — غیرقابل‌سنجش",
                        }.get(ev["verdict"], "• %s" % (ev["verdict"] or "—"))
                size = ev["thread_size"]
                lines.append(_rtl("• %s — %s" % (_clock(ev["reply_created_at"]),
                                                 mark)))
                lines.append(_rtl("   ترد %s ریپلایی · %s آن دیده شد"
                                  % (_fa(size) if size else "؟",
                                     _ratio_pct(ev["coverage"]))))
        if checks:
            lines += ["", _rtl("<b>۵ بررسی اخیر:</b>")]
            for chk in checks:
                lines.append(_rtl("• %s %s — %s (ریپلای: %s)" % (
                    _clock(chk["started_at"]),
                    STATE_ICON.get(chk["result_state"], "•"),
                    STATE_FA.get(chk["result_state"], chk["result_state"] or "—"),
                    _fa(chk["eligible_replies"] or 0))))
        kb = [[{"text": "🧪 بررسی همین حالا",
                "callback_data": "%s:one:%s" % (CB, account_key)}],
              [{"text": "🔄 تازه‌سازی", "callback_data": "%s:acct:%s" % (CB, account_key)},
               {"text": "بازگشت", "callback_data": "%s:home:0" % CB}]]
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def test_observer():
    """Read-only liveness check for the configured observer session.

    Deliberately makes no judgement about any account — it answers exactly one
    question: is the uploaded cookie jar still a working X session?
    """
    pool = ObserverPool()
    status = observer_file_status()
    lines = ["🩺 <b>تست ناظر بی‌طرف</b>", ""]
    if status["present"]:
        lines.append("فایل کوکی: <code>%s</code>" % _esc(status["name"]))
        lines.append("آپلود: %s" % _esc((status["uploaded_at"] or "")[:19]))
    else:
        lines.append("فایل کوکی: — پیدا نشد")
    _url, blocked = proxy_gate()
    if blocked:
        return "\n".join(lines + ["", "⛔️ <b>%s</b>" % _esc(blocked)]), [
            [{"text": "🌐 پروکسی ناظر", "callback_data": "%s:px" % CB}],
            [{"text": "بازگشت", "callback_data": "%s:home:0" % CB}]]
    if not pool.has_authed():
        error = get_setting("observer_source_error", "")
        lines += ["", "❌ <b>هیچ نشست ناظری بارگذاری نشد.</b>",
                  _esc(error) if error else
                  "فایلی با <code>%s</code> در نامش داخل پوشهٔ <code>%s</code> بگذار."
                  % (COOKIE_NAME_KEY, COOKIE_FOLDER)]
        return "\n".join(lines), [[{"text": "بازگشت",
                                    "callback_data": "%s:home:0" % CB}]]
    observer = pool.pick()
    ok = observer is not None and pool.verify(observer)
    if ok:
        lines += ["", "✅ <b>نشست سالم است.</b>",
                  "اکانت ناظر: <b>@%s</b>" % _esc(observer.screen_name or "?"),
                  "شناسهٔ عددی: <code>%s</code>" % _esc(observer.x_user_id or "?")]
        # The test is the only place that proves the proxy actually carried a
        # real X call, rather than merely answering an egress probe.
        if getattr(observer, "proxy", ""):
            lines.append("از پروکسی: <code>%s</code>"
                         % _esc(redact_proxy(observer.proxy)))
        lines += ["", "می‌توانی «🧪 بررسی همه همین حالا» را بزنی."]
    else:
        lines += ["", "❌ <b>نشست کار نمی‌کند.</b>",
                  "معمولاً یعنی از آن اکانت خارج شده‌ای یا کوکی منقضی شده.",
                  "دوباره در مرورگر وارد شو، کوکی‌ها را export کن و همان فایل را "
                  "در پوشهٔ <code>%s</code> جایگزین کن." % COOKIE_FOLDER]
    return "\n".join(lines), [
        [{"text": "🔄 تست دوباره", "callback_data": "%s:test" % CB}],
        [{"text": "بازگشت", "callback_data": "%s:home:0" % CB}]]


def biased_view(conn=None):
    """Accounts the observer follows — i.e. the follows worth removing."""
    rows = biased_accounts(conn=conn)
    lines = ["⚠️ <b>ناظر این‌ها را فالو می‌کند</b>", "",
             "نتیجهٔ «سالم» برایشان کم‌اعتبارتر است — آنفالوشان کن.", ""]
    if not rows:
        lines.append(_rtl("هیچ‌کدام — ناظر هیچ اکانتی را فالو نمی‌کند. ✅"))
    for row in rows:
        lines.append(_rtl("• %s<b>%s</b> — %s (%s)" % (
            ("%s · " % _fa(row["account_number"])) if row["account_number"] else "",
            _handle_fa(row["handle"]),
            display_state(row)[1],
            _ratio_pct(row["confidence"]))))
    return "\n".join(lines), [[{"text": "بازگشت",
                                "callback_data": "%s:home:0" % CB}]]


def proxy_view(conn=None):
    """The observer's exit: what it is, whether it works, and how to change it."""
    own = conn is None
    conn = conn or db()
    try:
        url = observer_proxy(conn=conn)
        health = observer_proxy_health(conn=conn)
        lines = [_rtl("🌐 <b>پروکسی ناظر</b>"), ""]
        if not url:
            lines += [_rtl("⛔️ <b>پروکسی ندارد — مانیتورینگ متوقف است.</b>"),
                      _rtl("تا وقتی پروکسی نگیرد هیچ اکانتی بررسی نمی‌شود؛ از "
                           "آی‌پی خود سرور سراغ توییتر نمی‌رویم.")]
        elif health.get("ok"):
            lines += [_rtl("🟢 <code>%s</code>" % _esc(redact_proxy(url))),
                      _rtl("آی‌پی خروجی: <code>%s</code>"
                           % _esc(health.get("ip") or "?")),
                      _rtl("آخرین تست: %s" % _ago(health.get("at")))]
        else:
            lines += [_rtl("🔴 <code>%s</code>" % _esc(redact_proxy(url))),
                      _rtl("<b>کار نمی‌کند:</b> %s"
                           % _esc(health.get("error") or "هنوز تست نشده")),
                      _rtl("مانیتورینگ تا برگشتنش متوقف است.")]
        lines += ["",
                  _rtl("<b>فرمت:</b> <code>آدرس:پورت:نام‌کاربری:رمز</code>"),
                  _rtl("هر نیم‌ساعت خودش تست می‌شود؛ اگر بیفتد خبر می‌دهم و "
                       "بررسی‌ها می‌ایستند.")]
        kb = [[{"text": "✏️ تغییر پروکسی" if url else "➕ ثبت پروکسی",
                "callback_data": "%s:pxset" % CB}],
              [{"text": "🔄 تست پروکسی", "callback_data": "%s:pxtest" % CB}],
              [{"text": "بازگشت", "callback_data": "%s:cfg" % CB}]]
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def settings_view(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        data = overview(conn=conn)
        lines = [_rtl("⚙️ <b>تنظیمات مانیتورینگ</b>"), "",
                 _rtl("مانیتورینگ: %s"
                      % ("🟢 فعال" if data["enabled"] else "🔴 خاموش")),
                 _rtl("بازهٔ دورها: هر %s ساعت" % _fa(data["interval_hours"])),
                 _rtl("پنجرهٔ پخش: %s دقیقه" % _fa(data["spread_minutes"])),
                 _rtl("حداکثر ریپلای در هر بررسی: %s"
                      % _fa(get_int("max_replies", conn=conn))),
                 _rtl("حداقل شواهد لازم: %s"
                      % _fa(get_int("min_evidence", conn=conn))),
                 "",
                 _rtl("<b>معیار تصمیم</b>"),
                 _rtl("حداقل پوشش ترد برای اینکه «دیده نشدن» معنا داشته باشد: %s"
                      % _ratio_pct(get_setting("min_coverage", "0.2", conn=conn)
                                   or 0.2)),
                 _rtl("اعلام گوست‌بن وقتی احتمال سالم بودن کمتر از: %s"
                      % _ratio_pct(get_setting("ban_probability", "0.05",
                                               conn=conn) or 0.05)),
                 "",
                 _rtl("<b>اعلان‌ها</b>"),
                 _rtl("اعلان «گوست‌بن ادامه دارد»: %s"
                      % ("روشن" if get_bool("notify_ongoing", conn=conn)
                         else "خاموش")),
                 _rtl("اعلان خطای فنی: %s"
                      % ("روشن" if get_bool("notify_monitor_errors", conn=conn)
                         else "خاموش")),
                 "", _rtl("<b>ناظر بی‌طرف</b>")]
        if not data["proxy_set"]:
            lines.append(_rtl("🌐 پروکسی: ⛔️ ندارد — بررسی‌ها متوقف است"))
        elif data["proxy_ok"]:
            lines.append(_rtl("🌐 پروکسی: 🟢 <code>%s</code>"
                              % _esc(data["proxy_ip"] or data["proxy"])))
        else:
            lines.append(_rtl("🌐 پروکسی: 🔴 کار نمی‌کند — بررسی‌ها متوقف است"))
        if not data["has_observer"] and not data["proxy_blocked"]:
            lines.append(_rtl("هیچ ناظری تنظیم نشده."))
        for obs in data["observers"]:
            lines.append(_rtl("• <code>%s</code> — %s%s" % (
                _ltr(_esc(obs["observer_id"])), _esc(obs["state"]),
                (" (%s)" % _handle_fa("@" + obs["screen_name"]))
                if obs["screen_name"] else "")))
        kb = [
            [{"text": "🔴 خاموش کن" if data["enabled"] else "🟢 روشن کن",
              "callback_data": "%s:set:enabled" % CB}],
            [{"text": "اعلان ادامه‌دار: %s" % ("روشن" if get_bool("notify_ongoing", conn=conn) else "خاموش"),
              "callback_data": "%s:set:notify_ongoing" % CB}],
            [{"text": "اعلان خطای فنی: %s" % ("روشن" if get_bool("notify_monitor_errors", conn=conn) else "خاموش"),
              "callback_data": "%s:set:notify_monitor_errors" % CB}],
            [{"text": "🌐 پروکسی ناظر", "callback_data": "%s:px" % CB}],
            [{"text": "بازگشت", "callback_data": "%s:home:0" % CB}],
        ]
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def toggle_setting(key, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        if key not in ("enabled", "notify_suspected", "notify_ongoing",
                       "notify_monitor_errors"):
            return None
        value = "0" if get_bool(key, conn=conn) else "1"
        set_setting(key, value, conn=conn)
        conn.commit()
        return value == "1"
    finally:
        if own:
            conn.close()


def queue_single(account_key, conn=None):
    """Put one account at the head of the queue for an immediate check."""
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute(
            "SELECT handle FROM twitter_ghost_monitor_state WHERE account_key=?",
            (account_key,)).fetchone()
        if row is None:
            return False
        job = enqueue(conn, account_key, row["handle"], SRC_SINGLE, priority=8,
                      due_at=_now())
        conn.commit()
        return job is not None
    finally:
        if own:
            conn.close()


def progress_bar(pct, width=12):
    """Same filled-block bar the download flow uses, so progress looks alike."""
    pct = max(0.0, min(100.0, float(pct or 0)))
    full = int(round(pct / 100.0 * width))
    return "▰" * full + "▱" * (width - full)


VERDICT_FA = {
    S_HEALTHY: "🟢 سالم",
    S_GHOST_BANNED: "👻 گوست‌بن",
    S_MONITOR_ERROR: "🛠 خطای فنی",
}


def verdict_line(result):
    """One readable Persian line for a finished check."""
    state = (result or {}).get("state") or S_UNTESTABLE
    label = VERDICT_FA.get(state, "⚪️ هنوز داده کافی نیست")
    confidence = float((result or {}).get("confidence") or 0)
    handle = (result or {}).get("handle") or "?"
    if state in (S_HEALTHY, S_GHOST_BANNED):
        return "%s — <b>%s</b> (اطمینان %s)" % (
            _handle_fa(handle), label, _ratio_pct(confidence))
    return "%s — <b>%s</b>" % (_handle_fa(handle), label)


def check_handle(handle, conn=None, record=None, pool=None, adapter=None):
    """Check ANY X handle right now, monitored or not, and return the verdict.

    Runs inline instead of going through the queue: a healthy account costs two
    requests, so waiting for the real answer beats telling somebody it was
    "queued". An account that is not in the Accounts System is checked exactly
    the same way but leaves no state behind — asking about a friend's account
    must not silently enrol it in monitoring.
    """
    own = conn is None
    conn = conn or db()
    try:
        key = normalize_handle(handle)
        if not key:
            return {"handle": handle, "state": S_UNTESTABLE, "confidence": 0.0,
                    "reason": "نام کاربری معتبر نیست", "tracked": False,
                    "recorded": False}
        row = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_state WHERE account_key=?",
            (key,)).fetchone()
        tracked = row is not None and not (row["archived"] if row else 0)
        if row is not None:
            account = dict(row)
        else:
            account = {"account_key": key, "handle": display_handle(key),
                       "x_user_id": "", "state": S_UNINITIALIZED}
        if record is None:
            record = tracked
        pool = pool if pool is not None else ObserverPool()
        try:
            pool.refresh(conn)
        except Exception:
            pass
        settings = settings_snapshot(conn=conn)
        adapter = adapter or XAdapter(pool, settings)
        payload = check_account(account, source=SRC_SINGLE, adapter=adapter,
                                pool=pool, settings=settings, conn=conn)
        verdict = payload["verdict"]
        if record:
            try:
                record_check(payload, conn=conn)
            except Exception as exc:
                _log("ghost monitor: recording %s failed: %s"
                     % (key, type(exc).__name__))
        return {"handle": account.get("handle") or display_handle(key),
                "account_key": key,
                "state": verdict["state"],
                "confidence": verdict.get("confidence", 0.0),
                "reason": verdict.get("reason") or "",
                "counts": verdict.get("counts") or {},
                "error_category": verdict.get("error_category") or "",
                "evidences": payload.get("evidences") or [],
                "tracked": tracked, "recorded": bool(record)}
    finally:
        if own:
            conn.close()


def parse_handles(text, limit=12):
    """Pull X handles out of free text — lines, spaces, commas, with or without @."""
    found, seen = [], set()
    for token in re.split(r"[\s,،;؛]+", str(text or "")):
        token = token.strip().strip("«».:()[]")
        if token.lower().startswith(("http://", "https://")):
            token = token.rstrip("/").rsplit("/", 1)[-1]
        key = normalize_handle(token)
        # X handles are 1-15 chars of [A-Za-z0-9_]; anything else is prose.
        if not key or key in seen or len(key) > 15:
            continue
        if not re.fullmatch(r"[a-z0-9_]{1,15}", key):
            continue
        seen.add(key)
        found.append(key)
        if len(found) >= limit:
            break
    return found


def check_handles(handles, on_progress=None, conn=None, pool=None, adapter=None):
    """Check several handles in order, reporting progress after each one.

    `on_progress(done, total, results)` is called after every account so the
    caller can redraw a live bar; it is never allowed to break the run.
    """
    own = conn is None
    conn = conn or db()
    try:
        keys = [normalize_handle(h) for h in (handles or [])]
        keys = [k for k in keys if k]
        # One observer pool and one adapter for the whole batch: verification
        # and the query-id resolve are cached per pool, and paying either of
        # them once per account is what used to make a scan crawl.
        if pool is None:
            pool = ObserverPool()
            try:
                pool.refresh(conn)
            except Exception:
                pass
        adapter = adapter or XAdapter(pool, settings_snapshot(conn=conn))
        results, total = [], len(keys)
        for key in keys:
            try:
                results.append(check_handle(key, conn=conn, pool=pool,
                                            adapter=adapter))
            except Exception as exc:
                results.append({"handle": display_handle(key),
                                "account_key": key, "state": S_MONITOR_ERROR,
                                "confidence": 0.0, "tracked": False,
                                "recorded": False,
                                "reason": redact("بررسی ناموفق بود: %s"
                                                 % type(exc).__name__)})
            if callable(on_progress):
                try:
                    on_progress(len(results), total, results)
                except Exception:
                    pass
        return results
    finally:
        if own:
            conn.close()


def batch_report(results, title="نتیجهٔ بررسی"):
    """Persian summary for a list of finished checks."""
    results = list(results or [])
    healthy = [r for r in results if r.get("state") == S_HEALTHY]
    banned = [r for r in results if r.get("state") == S_GHOST_BANNED]
    other = [r for r in results if r.get("state") not in (S_HEALTHY, S_GHOST_BANNED)]
    lines = [_rtl("🔎 <b>%s</b>" % _esc(title)), ""]
    for group, header in ((banned, "👻 گوست‌بن"), (healthy, "🟢 سالم"),
                          (other, "⚪️ هنوز داده کافی نیست")):
        if not group:
            continue
        lines.append(_rtl("<b>%s (%s)</b>" % (header, _fa(len(group)))))
        for item in group:
            lines.append(_rtl("• %s" % _handle_fa(item.get("handle") or "?")))
            if item.get("state") not in (S_HEALTHY, S_GHOST_BANNED) \
                    and item.get("reason"):
                lines.append(_rtl("   <i>%s</i>" % _fa_text(_esc(item["reason"][:90]))))
        lines.append("")
    return "\n".join(lines).strip()


def batch_progress_text(done, total, results, title="بررسی اکانت‌ها"):
    """Live block for an inline multi-account run — same shape as a download."""
    pct = (done * 100.0 / total) if total else 0.0
    healthy = sum(1 for r in results if r.get("state") == S_HEALTHY)
    banned = sum(1 for r in results if r.get("state") == S_GHOST_BANNED)
    lines = [_rtl("🔎 <b>%s</b>" % _esc(title)), "",
             _rtl("%s %s" % (_ltr(progress_bar(pct)), _pct(pct))),
             _rtl("✅ <b>%s از %s</b> بررسی شد" % (_fa(done), _fa(total)))]
    if healthy or banned:
        lines.append(_rtl("🟢 سالم: %s · 👻 گوست‌بن: %s"
                          % (_fa(healthy), _fa(banned))))
    return "\n".join(lines)


def handle_report(result):
    """Full Persian result card for one checked handle."""
    state = result.get("state")
    lines = [_rtl("🔎 <b>نتیجهٔ بررسی %s</b>"
                  % _handle_fa(result.get("handle") or "?")), "",
             _rtl(verdict_line(result))]
    if result.get("reason"):
        lines.append("")
        lines.append(_rtl("<i>%s</i>" % _fa_text(_esc(result["reason"]))))
    evidences = result.get("evidences") or []
    if evidences:
        lines += ["", _rtl("<b>ریپلای‌های سنجیده‌شده:</b>")]
        for ev in evidences[:4]:
            mark = {R_VISIBLE_MAIN: "🟢 در ترد اصلی دیده شد",
                    R_VISIBLE_SHOW_MORE: "🟢 پشت «نمایش بیشتر» دیده شد",
                    R_MISSING_FROM_CONVERSATION: "👻 دیده نشد",
                    R_UNPROVEN_CROWDED: "⚪️ ترد خیلی شلوغ — غیرقابل‌سنجش",
                    R_DIRECT_NOT_VISIBLE: "⚫️ ریپلای در دسترس نیست",
                    R_INELIGIBLE: "⚫️ قابل استفاده نبود",
                    }.get(ev.get("verdict"), "• %s" % (ev.get("verdict") or "—"))
            size = ev.get("thread_size")
            lines.append(_rtl("• %s" % mark))
            lines.append(_rtl("   ترد %s ریپلایی · %s آن دیده شد"
                              % (_fa(size) if size else "؟",
                                 _ratio_pct(ev.get("coverage")))))
    if not result.get("tracked"):
        lines += ["", _rtl("ℹ️ این اکانت در سیستم اکانت‌ها نیست — فقط همین یک "
                           "بار بررسی شد و به مانیتورینگ اضافه نشده.")]
    kb = [[{"text": "🔄 دوباره بررسی کن",
            "callback_data": "%s:re:%s" % (CB, result.get("account_key") or "")}],
          [{"text": "🔎 یک اکانت دیگر", "callback_data": "%s:ask:0" % CB},
           {"text": "بازگشت", "callback_data": "%s:home:0" % CB}]]
    if result.get("tracked"):
        kb.insert(1, [{"text": "📄 پروندهٔ این اکانت",
                       "callback_data": "%s:acct:%s"
                                        % (CB, result.get("account_key") or "")}])
    return "\n".join(lines), kb


def notification_text(kind, payload):
    """Persian alert bodies. The bot only has to send what comes out of here."""
    handle = _handle_fa(payload.get("handle"))
    number = ("%s · " % _fa(payload["number"])) if payload.get("number") else ""
    confidence = _ratio_pct(payload.get("confidence"))
    reason = _fa_text(_esc(payload.get("reason") or ""))

    def block(*lines):
        return "\n".join(_rtl(line) for line in lines)

    if kind == N_CONFIRMED:
        return block(
            "👻 <b>گوست‌بن تأیید شد</b>", "",
            "اکانت: %s<b>%s</b>" % (number, handle),
            "زمان تأیید: %s" % _clock(payload.get("at")),
            "اطمینان: %s" % confidence,
            "ریپلای بررسی‌شده: %s" % _fa(payload.get("eligible") or 0),
            "شواهد: <i>%s</i>" % reason, "",
            "بررسی بعدی: %s" % _time_only(payload.get("next_due_at")))
    if kind == N_ONGOING:
        silent = int(payload.get("silent_checks") or 0)
        lines = [
            "👻 <b>گوست‌بن همچنان برقرار است</b>", "",
            "اکانت: %s<b>%s</b>" % (number, handle),
            "مدت گوست‌بن تا الان: %s" % (payload.get("duration") or "—"),
            "اطمینان: %s · ریپلای بررسی‌شده: %s"
            % (confidence, _fa(payload.get("eligible") or 0)),
            "شواهد: <i>%s</i>" % reason,
        ]
        if silent:
            lines.append("در این فاصله %s بار دیگر هم بررسی شد، با همین نتیجه."
                         % _fa(silent))
        lines += ["",
                  "<i>یادآوری بعدی تا %s دیگر.</i>"
                  % _span(int(float(payload.get("next_gap_hours") or 1) * 3600))]
        return block(*lines)
    if kind == N_RECOVERED:
        lines = ["✅ <b>بازگشت تأیید شد</b>", "",
                 "اکانت: %s<b>%s</b>" % (number, handle)]
        # Both ends of the incident, then the span. The span alone used to be
        # the only time on this message, and when the incident could not be
        # read it printed a bare «—» — so a recovery said nothing at all about
        # when anything happened.
        if payload.get("started_at"):
            lines.append("شروع گوست‌بن: %s" % _clock(payload["started_at"]))
        lines.append("زمان تأیید بازگشت: %s" % _clock(payload.get("at")))
        lines.append("مدت گوست‌بن: %s"
                     % (payload.get("duration") or "ثبت نشده"))
        lines += ["", "شواهد پاک: <i>%s</i>" % reason]
        return block(*lines)
    if kind == N_WARNING:
        reasons = payload.get("risk_reasons") or []
        body = [("• %s" % _esc(r)) for r in reasons] or ["• نشانهٔ افت"]
        # The alert carries the WHAT TO DO, not just the what. An alarm that
        # names a decline and stops leaves the only possible response as
        # opening the app to work out what it meant.
        advice = risk_advice(payload.get("risk_signals") or [])
        suggestion = ([""] + ["✅ <b>پیشنهاد</b>"]
                      + [("• %s" % _esc(a)) for a in advice]) if advice else \
                     ["", "✅ <b>پیشنهاد</b>", "• چند ساعت با این اکانت ریپلای نده."]
        return block(
            "⚠️ <b>هشدار: این اکانت دارد به گوست‌بن نزدیک می‌شود</b>", "",
            "اکانت: %s<b>%s</b>" % (number, handle),
            "هنوز گوست‌بن <b>نشده</b> — ولی روند دیده‌شدنش دارد بد می‌شود.", "",
            *body,
            *suggestion, "",
            "امتیاز خطر: %s" % _fa("%.1f" % float(payload.get("risk_score") or 0.0)),
            "بررسی بعدی: %s" % _time_only(payload.get("next_due_at")))
    if kind == N_SUSPECTED:
        return block(
            "🟡 <b>مشکوک به گوست‌بن — در انتظار تأیید</b>", "",
            "اکانت: %s<b>%s</b>" % (number, handle),
            "شواهد: <i>%s</i>" % reason, "",
            "هنوز تأیید نشده؛ یک بررسی مستقل در نوبت است.")
    if kind == N_MONITOR_DOWN:
        return "🛠 <b>مانیتورینگ گوست‌بن کار نمی‌کند</b>\n\n%s" % reason
    if kind == N_MONITOR_UP:
        return "🛠 <b>مانیتورینگ گوست‌بن دوباره کار می‌کند.</b>"
    if kind == N_OBSERVER_DOWN:
        return ("🔴 <b>نشست اکانت ناظر از کار افتاد</b>\n\n"
                "تا درست نشود هیچ اکانتی بررسی نمی‌شود.\n"
                "کوکی <code>x.com</code> را دوباره export کن و در پوشهٔ "
                "<code>%s</code> جایگزین کن.\n\n"
                "<i>%s</i>" % (COOKIE_FOLDER, reason))
    if kind == N_PROXY_DOWN:
        return ("🔴 <b>مانیتورینگ گوست‌بن متوقف شد</b>\n\n"
                "پروکسی اکانت ناظر جواب نمی‌دهد، و بدون پروکسی از آی‌پی خود "
                "سرور سراغ توییتر نمی‌رویم — پس هیچ اکانتی بررسی نمی‌شود.\n\n"
                "<code>%s</code>\n\n"
                "پروکسی را در «🌐 پروکسی ناظر» درست کن؛ به‌محض برگشتنش خودش "
                "ادامه می‌دهد." % reason)
    if kind == N_PROXY_UP:
        return ("🟢 <b>پروکسی ناظر برگشت</b>\n\n"
                "آی‌پی خروجی: <code>%s</code>\nمانیتورینگ ادامه دارد." % reason)
    return "👻 %s" % reason


# ---------------------------------------------------------------------------
# Read-only diagnostic (`python3 ghost_monitor.py --diagnose`)
# ---------------------------------------------------------------------------

def diagnose(handle=None, verbose=True):
    """Report per-capability CLEAN / FAILED / CONFIG_REQUIRED.

    Strictly read-only: no post, reply, like, follow or DM is ever issued, no
    account state is written, and no cookie/token is printed.
    """
    pool = ObserverPool()
    adapter = XAdapter(pool, dict(DEFAULT_SETTINGS))
    probe_handle = handle or "jack"
    report = []

    def add(name, status, detail=""):
        report.append({"capability": name, "status": status,
                       "detail": redact(detail)[:200]})

    try:
        profile = adapter.lookup_user(probe_handle)
        if profile.get("ok"):
            add("profile_lookup", "CLEAN", "resolved id + protected flag")
        else:
            add("profile_lookup", "FAILED", "unavailable: %s" % profile.get("reason"))
    except ObserverError as exc:
        profile = None
        add("profile_lookup", "FAILED", "%s: %s" % (exc.category, exc.message))

    try:
        tweet = adapter.fetch_tweet("20")
        add("direct_post_fetch", "CLEAN" if tweet else "FAILED",
            "guest TweetResultByRestId")
    except ObserverError as exc:
        add("direct_post_fetch", "FAILED", "%s: %s" % (exc.category, exc.message))

    try:
        alt = adapter.fetch_tweet_syndication("20")
        add("direct_post_fetch_alt", "CLEAN" if alt else "FAILED",
            "cdn.syndication tweet-result")
    except ObserverError as exc:
        add("direct_post_fetch_alt", "FAILED", "%s: %s" % (exc.category, exc.message))

    if not pool.has_authed():
        for name in ("recent_reply_discovery", "conversation_fetch",
                     "reply_in_main_thread", "show_more_cursors"):
            add(name, "CONFIG_REQUIRED",
                "needs an authenticated neutral observer (X_OBSERVER_SESSIONS)")
        add("authenticated_observer_required", "CONFIG_REQUIRED",
            "guest access to conversations is 404 on current X")
        add("repository_credentials", "CONFIG_REQUIRED",
            "no X observer credentials are configured")
    else:
        observer = pool.pick()
        monitored = {a["key"] for a in discover_accounts()}
        if observer is None or not pool.verify(observer, monitored):
            for name in ("recent_reply_discovery", "conversation_fetch",
                         "reply_in_main_thread", "show_more_cursors"):
                add(name, "FAILED", "observer session rejected or is a monitored account")
        else:
            add("observer_session", "CLEAN", "observer id %s" % observer.id)
            try:
                replies = adapter.recent_replies(profile["id"], observer) \
                    if profile and profile.get("ok") else []
                add("recent_reply_discovery", "CLEAN" if replies else "FAILED",
                    "%d replies discovered" % len(replies))
            except ObserverError as exc:
                replies = []
                add("recent_reply_discovery", "FAILED",
                    "%s: %s" % (exc.category, exc.message))
            if replies:
                target = replies[0]
                try:
                    thread = adapter.conversation(
                        target.get("conversation_id") or target["parent_id"], observer)
                    add("conversation_fetch", "CLEAN",
                        "%d entries" % len(thread["tweet_ids"]))
                    add("reply_in_main_thread",
                        "CLEAN" if target["id"] in thread["tweet_ids"] else "FAILED",
                        "focal reply presence in main entries")
                    add("show_more_cursors",
                        "CLEAN" if thread["cursors"] else "FAILED",
                        "%d cursors offered" % len(thread["cursors"]))
                except ObserverError as exc:
                    add("conversation_fetch", "FAILED",
                        "%s: %s" % (exc.category, exc.message))

    blocked = [item for item in report if item["status"] == "FAILED"
               and "rate_limit" in item["detail"]]
    add("vps_not_blocked", "FAILED" if blocked else "CLEAN",
        "no challenge/rate-limit observed" if not blocked else "rate limited")

    if verbose:
        print("Ghost-ban monitor read-only capability report")
        print("=" * 62)
        for item in report:
            print("  %-30s %-16s %s" % (item["capability"], item["status"],
                                        item["detail"]))
        print("=" * 62)
        print("No post/reply/like/follow/DM was issued. No secret was printed.")
    return report


if __name__ == "__main__":
    import sys
    if "--diagnose" in sys.argv:
        base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
            os.path.abspath(__file__))
        configure(db_path=os.path.join(base, "data", "mohsen.sqlite"))
        target = None
        for index, arg in enumerate(sys.argv):
            if arg == "--handle" and index + 1 < len(sys.argv):
                target = sys.argv[index + 1]
        diagnose(target)
    else:
        print(__doc__)
