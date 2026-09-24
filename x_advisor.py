# -*- coding: utf-8 -*-
"""«پیشنهاد ارتقا» — per-account advice derived from X's published algorithm.

What this is for: every comment written here is written so that the person
running a giveaway SEES it. `x_algorithm` holds what X's own code says about
when that happens; this module measures each account against it and says, in
Persian, what to change.

It reads and never writes to anybody else's tables. Its inputs are:

  ghost_monitor      whether a neutral observer can see this account's replies
  tg_comment_*       the text actually posted, per account
  work_giveaway_*    when each account entered, against when the post went up
  tracker_accounts   which accounts exist at all

Its own two tables hold the latest audit per account and the ledger of what
has already been announced, so the same advice is never sent twice.

**When it speaks.** Once a day, and on a change. That cadence is not a guess:
the systems that produce the labels are batch jobs. `agatha/` is "offline batch
jobs", `under-the-hood/` aggregates daily, `user-cred-v2/` is a periodic
PageRank run. Nothing an account does at 10am can change any of those numbers
by 11am, so an hourly message would be the same message with a new timestamp —
and this repository has already learned once what that does to a notification
people are supposed to read. What CAN change between digests is something we
ourselves did: a comment with a link in it, a duplicate text, an account that
stopped being visible. Those three fire immediately; everything else waits for
the morning.
"""

import json
import math
import re
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone

import x_algorithm as X

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

CTX = {
    "db_path": None,
    "notify": None,       # callable(kind, payload)
    "log": None,
    "now": time.time,
    # callable() -> {handle: profile_dict}. Injected, because reading a
    # profile means an X session and a proxy, and this module must stay
    # importable with neither. The profiles come from each account's OWN
    # session: the author can always see their own numbers, which is the half
    # of the picture a neutral observer can never provide.
    "read_profiles": None,
    # callable(system, payload, schema, timeout) -> (parsed_json, model_name).
    # The AI layer. Absent or failing, the whole feature still works — every
    # finding below it is computed here and needs no model.
    "ai_json": None,
}

#: Tehran hour the daily digest goes out. Morning, before the day's entries.
DIGEST_HOUR = 9

#: How far back each measurement looks.
COMMENT_WINDOW_DAYS = 21
MARK_WINDOW_DAYS = 30

#: A finding urgent enough not to wait for the morning.
URGENT = ("fix_ghost", "stop_copypasta", "no_links")

#: How long a profile read stays fresh. One authenticated call per account per
#: day is nothing next to what «کار» already spends, and none of these numbers
#: moves faster than that.
PROFILE_TTL = 20 * 3600

_lock = threading.RLock()
_thread = None
_stop = threading.Event()


def configure(**kw):
    CTX.update({k: v for k, v in kw.items() if v is not None})


def _now():
    return float(CTX.get("now", time.time)())


def _log(msg):
    fn = CTX.get("log")
    if callable(fn):
        try:
            fn(str(msg)[:300])
        except Exception:
            pass


def db(timeout=15):
    conn = sqlite3.connect(CTX["db_path"], timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def ensure_schema(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        cur = conn.cursor()
        cur.execute("""
        CREATE TABLE IF NOT EXISTS x_advisor_audits (
            handle TEXT PRIMARY KEY,
            score INTEGER NOT NULL DEFAULT 0,
            parts_json TEXT NOT NULL DEFAULT '{}',
            advice_json TEXT NOT NULL DEFAULT '[]',
            facts_json TEXT NOT NULL DEFAULT '{}',
            digest TEXT NOT NULL DEFAULT '',
            model_version TEXT NOT NULL DEFAULT '',
            checked_at REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )""")
        # The announce ledger. Insert-before-send, exactly like the ghost
        # monitor's: a crash between the write and the send costs one silence,
        # never a duplicate.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS x_advisor_sent (
            dedup_key TEXT PRIMARY KEY,
            handle TEXT,
            kind TEXT NOT NULL,
            sent_at REAL NOT NULL,
            created_at TEXT NOT NULL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_xadv_sent_handle "
                    "ON x_advisor_sent(handle, sent_at DESC)")
        # What each account's OWN session said about itself, cached with a TTL.
        # Kept out of x_advisor_audits so a failed read never blanks the last
        # good picture: an audit that could not reach X shows yesterday's
        # numbers and says how old they are, rather than showing zeros.
        cur.execute("""
        CREATE TABLE IF NOT EXISTS x_advisor_profiles (
            handle TEXT PRIMARY KEY,
            profile_json TEXT NOT NULL DEFAULT '{}',
            ok INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '',
            read_at REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )""")
        # Rows written before `profile_key` existed are keyed by whatever
        # spelling the cookie jar happened to use. They are a cache with a TTL,
        # so dropping the un-normalised ones costs one re-read and removes the
        # possibility of two rows for one account.
        cur.execute("DELETE FROM x_advisor_profiles "
                    "WHERE handle <> lower(replace(handle, '@', ''))")
        cur.execute("""
        CREATE TABLE IF NOT EXISTS x_advisor_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        conn.commit()
    finally:
        if own:
            conn.close()


def get_setting(key, default="", conn=None):
    own = conn is None
    conn = conn or db()
    try:
        row = conn.execute("SELECT value FROM x_advisor_settings WHERE key=?",
                           (key,)).fetchone()
        return row["value"] if row else default
    finally:
        if own:
            conn.close()


def set_setting(key, value, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        conn.execute(
            "INSERT INTO x_advisor_settings (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, str(value), datetime.now(timezone.utc).isoformat()))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def enabled(conn=None):
    return get_setting("enabled", "1", conn=conn) != "0"


def ai_enabled(conn=None):
    return get_setting("ai_enabled", "1", conn=conn) != "0"


#: An AI reading is re-done when the deterministic picture CHANGED, or when it
#: is a day old. Re-reading an unchanged account every run would spend the
#: budget saying the same thing.
AI_TTL = 22 * 3600


def _ai_due(previous, audit):
    """True when the AI has something new to read.

    `previous` is the audit as it stood BEFORE this run wrote over it. Reading
    it back from the table here instead would compare the new audit with
    itself, and the answer would always be "nothing changed" — which is how
    an AI layer quietly stops running a week after it ships.
    """
    review = (previous or {}).get("ai") or {}
    if not review:
        return True
    if (previous or {}).get("digest") != audit.get("digest"):
        return True
    if (previous or {}).get("score") != audit.get("score"):
        return True
    return (_now() - float(review.get("at") or 0)) > AI_TTL


# ---------------------------------------------------------------------------
# Gathering — every number below is measured, none is assumed
# ---------------------------------------------------------------------------

def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def account_handles(conn):
    """Whoever the Accounts System currently knows, as `@handle`."""
    if not _table_exists(conn, "tracker_accounts"):
        return []
    out = []
    for row in conn.execute("SELECT handle FROM tracker_accounts").fetchall():
        handle = str(row["handle"] or "").strip()
        if not handle:
            continue
        out.append(handle if handle.startswith("@") else "@" + handle)
    return sorted(set(out))


def recent_comments(conn, handle, days=COMMENT_WINDOW_DAYS):
    """The comment text this account actually posted, newest last."""
    if not (_table_exists(conn, "tg_comment_selections")
            and _table_exists(conn, "tg_comment_candidates")):
        return []
    cutoff = datetime.fromtimestamp(_now() - days * 86400,
                                    timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT c.id AS id, c.text AS text, s.selected_at AS at "
        "FROM tg_comment_selections s "
        "JOIN tg_comment_candidates c ON c.id = s.candidate_id "
        "WHERE s.account_handle = ? AND s.selected_at >= ? "
        "ORDER BY s.selected_at", (handle, cutoff)).fetchall()
    return [{"id": r["id"], "text": r["text"], "account": handle,
             "at": r["at"]} for r in rows]


def all_recent_comments(conn, days=COMMENT_WINDOW_DAYS):
    """Every account's recent comments in one read.

    Needed whole, not per account: `BBQDuplicateTextRepliesProd` clusters
    across authors, so a duplicate that spans two of these accounts is only
    visible when they are compared with each other.
    """
    if not (_table_exists(conn, "tg_comment_selections")
            and _table_exists(conn, "tg_comment_candidates")):
        return []
    cutoff = datetime.fromtimestamp(_now() - days * 86400,
                                    timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT s.account_handle AS account, c.id AS id, c.text AS text, "
        "       s.selected_at AS at "
        "FROM tg_comment_selections s "
        "JOIN tg_comment_candidates c ON c.id = s.candidate_id "
        "WHERE s.selected_at >= ? ORDER BY s.selected_at", (cutoff,)).fetchall()
    return [dict(r) for r in rows]


def entry_timing(conn, handle, days=MARK_WINDOW_DAYS):
    """(median lateness seconds, entry timestamps) for this account.

    Lateness is measured against the giveaway post's own `posted_at`, which is
    the only clock that matters: `DropStaleTweetsRule` and `AgeFilter` both
    count from the post, and so does the host reading their thread.
    """
    if not (_table_exists(conn, "work_giveaway_marks")
            and _table_exists(conn, "work_giveaways")):
        return (None, [])
    cutoff_ms = int((_now() - days * 86400) * 1000)
    rows = conn.execute(
        "SELECT m.marked_at AS mk, g.posted_at AS posted "
        "FROM work_giveaway_marks m JOIN work_giveaways g ON g.id = m.post_id "
        "WHERE m.account = ? AND m.marked_at >= ?", (handle, cutoff_ms)).fetchall()
    stamps = sorted(float(r["mk"]) / 1000.0 for r in rows if r["mk"])
    deltas = [(float(r["mk"]) - float(r["posted"])) / 1000.0 for r in rows
              if r["mk"] and r["posted"] and float(r["posted"]) > 0
              and float(r["mk"]) > float(r["posted"])]
    return (statistics.median(deltas) if deltas else None, stamps)


def profile_key(handle):
    """The one spelling a profile is filed under.

    The Accounts System says «@Bullmode18» and the cookie jar for the same
    account is named `bullmode18`, so the profile was written under one key and
    looked up under another — read successfully from X, then silently dropped
    on the floor before it reached the audit. Neither spelling is wrong, so
    neither is authoritative: both are folded to the same key here.
    """
    return str(handle or "").strip().lstrip("@").lower()


def save_profile(conn, handle, profile, error=""):
    conn.execute(
        "INSERT INTO x_advisor_profiles (handle, profile_json, ok, error, "
        " read_at, updated_at) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(handle) DO UPDATE SET profile_json=excluded.profile_json, "
        "  ok=excluded.ok, error=excluded.error, read_at=excluded.read_at, "
        "  updated_at=excluded.updated_at",
        (profile_key(handle), json.dumps(profile or {}, ensure_ascii=False),
         1 if (profile or {}).get("ok") else 0, str(error or "")[:200],
         _now(), datetime.now(timezone.utc).isoformat()))


def load_profile(conn, handle):
    """(profile, age_seconds, error). An empty profile is not an error."""
    if not _table_exists(conn, "x_advisor_profiles"):
        return ({}, None, "")
    row = conn.execute("SELECT * FROM x_advisor_profiles WHERE handle=?",
                       (profile_key(handle),)).fetchone()
    if row is None:
        return ({}, None, "")
    try:
        profile = json.loads(row["profile_json"] or "{}")
    except (TypeError, ValueError):
        profile = {}
    return (profile, _now() - float(row["read_at"] or 0), row["error"] or "")


def refresh_profiles(conn, handles=None, force=False):
    """Read each account's own numbers through its own session.

    Returns {handle: profile}. Skips anything read inside `PROFILE_TTL`, so an
    hourly tick costs nothing and the daily one costs one call per account.
    A reader that is not wired at all is not an error — the deterministic half
    of the audit does not need it.
    """
    reader = CTX.get("read_profiles")
    if not callable(reader):
        return {}
    wanted = []
    for handle in (handles if handles is not None else account_handles(conn)):
        if force:
            wanted.append(handle)
            continue
        _, age, _err = load_profile(conn, handle)
        if age is None or age > PROFILE_TTL:
            wanted.append(handle)
    if not wanted:
        return {}
    try:
        fresh = reader(wanted) or {}
    except Exception as exc:
        _log("advisor: profile read failed: %s" % type(exc).__name__)
        return {}
    for handle, profile in fresh.items():
        if not isinstance(profile, dict):
            continue
        save_profile(conn, handle, profile,
                     error="" if profile.get("ok") else profile.get("reason", ""))
    conn.commit()
    return fresh


def ghost_facts(conn, handle):
    """What the ghost monitor currently believes about this account.

    Read straight off its tables rather than through its API, so a missing or
    not-yet-created monitor table is an empty answer instead of an import-time
    dependency between two features that must be able to ship apart.
    """
    if not _table_exists(conn, "twitter_ghost_monitor_state"):
        return {}
    bare = handle.lstrip("@").lower()
    row = conn.execute(
        "SELECT * FROM twitter_ghost_monitor_state "
        "WHERE lower(replace(handle,'@','')) = ?", (bare,)).fetchone()
    if row is None:
        return {}
    keys = set(row.keys())
    out = {"state": row["state"], "handle": row["handle"],
           "account_key": row["account_key"]}
    for key in ("risk_level", "risk_score", "reply_deboost", "absence_p",
                "last_checked_at", "views_baseline", "engagement_baseline"):
        if key in keys:
            out[key] = row[key]
    if "risk_reasons_json" in keys and row["risk_reasons_json"]:
        try:
            out["risk"] = json.loads(row["risk_reasons_json"])
        except (TypeError, ValueError):
            pass
    # The freshest check's own per-reply evidence is what `diagnose` needs; a
    # state row alone cannot answer the audience question.
    if _table_exists(conn, "twitter_ghost_monitor_checks"):
        check = conn.execute(
            "SELECT * FROM twitter_ghost_monitor_checks WHERE account_key=? "
            "ORDER BY id DESC LIMIT 1", (row["account_key"],)).fetchone()
        if check is not None:
            ckeys = set(check.keys())
            out["last_check"] = {
                k: check[k] for k in
                ("visible_main", "visible_show_more", "missing",
                 "direct_not_visible", "result_state", "reply_views_median")
                if k in ckeys}
    return out


def observation_from_ghost(facts):
    """Ghost-monitor counters -> the `x_algorithm.diagnose` observation.

    The monitor's observers are logged-in accounts that do not follow the
    target — `biased_accounts()` exists precisely to keep it that way — so a
    sighting by one of them IS the "stranger" channel of the audience split.
    """
    check = (facts or {}).get("last_check") or {}
    if not check:
        return {}
    main = int(check.get("visible_main") or 0)
    show_more = int(check.get("visible_show_more") or 0)
    missing = int(check.get("missing") or 0)
    gone = int(check.get("direct_not_visible") or 0)
    seen = main + show_more
    obs = {}
    if gone and not seen:
        obs["direct_visible"] = False
    if seen:
        obs["visible_to_stranger"] = True
        obs["only_behind_show_more"] = bool(show_more and not main)
    elif missing:
        obs["visible_to_stranger"] = False
        # Nothing followed this account, so the follower channel is unmeasured.
        # Left absent on purpose: `diagnose` must not be handed a False it
        # never observed.
    state = str((facts or {}).get("state") or "")
    if state == "GHOST_BANNED":
        obs.setdefault("visible_to_stranger", False)
    return obs


def _comment_behaviour(comments, marks):
    """The action stream this app can actually see, as bdsm-shaped events.

    Honest about its own limits: we record when a comment was PRODUCED and
    when an entry was marked. We do not record scrolling, reading or likes,
    so the consumption term is unknown rather than zero — and
    `behaviour_risk` is given no `read` events rather than fake ones, with
    the caller told that the reply-spam head is therefore an upper bound.
    """
    events = []
    for c in comments:
        try:
            at = datetime.fromisoformat(str(c["at"]).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            continue
        events.append({"kind": "reply", "at": at, "target": c.get("id")})
    for at in marks:
        events.append({"kind": "reply", "at": float(at)})
    return events


def audit_account(handle, conn=None, corpus=None, fleet_views=None):
    """Everything known about one account, scored and turned into advice."""
    own = conn is None
    conn = conn or db()
    try:
        comments = recent_comments(conn, handle)
        lateness, marks = entry_timing(conn, handle)
        facts = ghost_facts(conn, handle)
        pool = corpus if corpus is not None else all_recent_comments(conn)

        diagnosis = X.diagnose(observation_from_ghost(facts))

        # Copypasta is measured against the WHOLE pool, then narrowed to the
        # clusters this account is actually in.
        mine = {str(c["id"]) for c in comments}
        clusters = [c for c in X.copypasta_clusters(pool)
                    if mine & set(c["ids"])]

        content = {"findings": [], "score": 0.0, "urls": 0, "mentions": 0}
        if comments:
            per = [X.content_risk(c["text"]) for c in comments]
            seen = {}
            for result in per:
                for finding in result["findings"]:
                    seen.setdefault(finding["key"], finding)
            content = {"findings": list(seen.values()),
                       "score": max(r["score"] for r in per),
                       "urls": sum(r["urls"] for r in per),
                       "mentions": sum(r["mentions"] for r in per)}

        # consumption_known stays False: nothing in this system records
        # reading, and the honest cost of that is a head we cannot fully
        # score, not a head we score pessimistically.
        behaviour = X.behaviour_risk(_comment_behaviour(comments, marks),
                                     consumption_known=False)

        # The account's own numbers, read through its own session. This is the
        # half a neutral observer can never see — followers, following, the
        # pinned post, whether there is an avatar at all.
        profile, profile_age, profile_error = load_profile(conn, handle)
        profile_findings = X.profile_findings(profile) if profile else []

        parts = {
            "visibility": _visibility_health(diagnosis, facts),
            "behaviour": None if behaviour.get("thin") else
                         max(0.0, 1.0 - behaviour.get("score", 0.0)),
            "content": _content_health(content, clusters),
            "reputation": _reputation_health(facts, lateness, fleet_views),
            "profile": X.profile_health(profile_findings) if profile else None,
        }
        scored = X.account_score(parts)

        advice = X.advise({
            "diagnosis": diagnosis,
            "behaviour": behaviour,
            "content": content,
            "copypasta": clusters,
            "entry_lateness": lateness,
            "own_likes": None,
            "profile": profile,
            "profile_findings": profile_findings,
        })

        audit = {
            "handle": handle,
            "score": scored["score"],
            "gated": bool(scored.get("gated")),
            "parts": scored["parts"],
            "advice": advice,
            "facts": {
                "diagnosis": diagnosis,
                "behaviour": behaviour,
                "content": content,
                "clusters": clusters,
                "lateness": lateness,
                "comments": len(comments),
                "entries": len(marks),
                "ghost_state": facts.get("state"),
                "risk_level": facts.get("risk_level"),
                "profile": profile,
                "profile_findings": profile_findings,
                "profile_age": profile_age,
                "profile_error": profile_error,
                # Said out loud rather than hidden: the model cannot see
                # consumption, and a number that pretends otherwise is worse
                # than no number.
                "consumption_unknown": True,
            },
            "digest": X.advice_digest_key(handle, advice),
            "checked_at": _now(),
        }
        return audit
    finally:
        if own:
            conn.close()


def _visibility_health(diagnosis, facts):
    family = diagnosis.get("family")
    if family == X.D_UNKNOWN:
        return None
    if family in (X.D_GONE, X.D_ACCOUNT_STATE, X.D_CONVERSATION):
        return 0.0
    if family == X.D_NO_RECS:
        return 0.45
    if str(facts.get("risk_level") or "") == "warn":
        return 0.6
    if str(facts.get("risk_level") or "") == "watch":
        return 0.8
    return 1.0


def _content_health(content, clusters):
    health = 1.0 - float(content.get("score") or 0.0)
    for cluster in clusters:
        # A cross-account cluster is the one the duplicate-text job is built to
        # find, so it costs more than a repetitive single account.
        health -= 0.35 if cluster.get("cross_account") else 0.2
    return max(0.0, min(1.0, health))


def _reputation_health(facts, lateness, fleet_views=None):
    """Reputation, as far as anything published lets us see it.

    `IsHighPageRankUser` is the exemption every spam rule in `botmaker-rules/`
    checks before it labels anybody, and its inputs — a user-cred-v2 score, a
    PREDICTED_HIGH_PAGE_RANK label — are not readable from outside. So this
    does NOT claim to know the PageRank.

    It scores the two things that ARE visible. Impressions on the account's own
    replies are compared against the median of these accounts, never against a
    number invented here: measured on the live fleet, the median reply earns
    single-digit impressions, so any absolute line would have marked all 34
    accounts unhealthy and told Mohsen nothing about which to fix first.
    Lateness is compared against the clock in the published code —
    `DropStaleTweetsRule` gives a post 48 hours and nothing beyond.
    """
    health = 0.8
    baseline = facts.get("views_baseline")
    try:
        baseline = float(baseline) if baseline is not None else None
    except (TypeError, ValueError):
        baseline = None
    if baseline is not None and baseline >= 0 and fleet_views:
        # Half the fleet median is a real decline; twice it is real strength.
        ratio = baseline / float(fleet_views)
        health = 0.5 if ratio < 0.5 else (0.9 if ratio >= 2.0 else 0.75)
    if lateness is not None:
        if lateness > 24 * 3600:
            health -= 0.3
        elif lateness > 8 * 3600:
            health -= 0.15
    return max(0.0, min(1.0, health))


def fleet_view_median(conn):
    """Median reply-impression baseline across the monitored accounts."""
    if not _table_exists(conn, "twitter_ghost_monitor_state"):
        return None
    try:
        rows = conn.execute(
            "SELECT views_baseline FROM twitter_ghost_monitor_state "
            "WHERE archived=0 AND views_baseline IS NOT NULL").fetchall()
    except sqlite3.Error:
        return None
    values = []
    for row in rows:
        try:
            value = float(row["views_baseline"])
        except (TypeError, ValueError):
            continue
        if value >= 0:
            values.append(value)
    return statistics.median(values) if values else None


# ---------------------------------------------------------------------------
# The AI layer — the server computes, the model only speaks
# ---------------------------------------------------------------------------
#
# The division is the same one «نبض دفتر» settled on and for the same reason:
# every number the model sees has already been measured here, and the model is
# asked for judgement and wording, never for arithmetic. It cannot invent a
# follower count because it is handed one, and it cannot invent a rule because
# the rules it may cite are listed for it.
#
# Everything below this line is optional. With no `ai_json` wired, or with the
# model unreachable, every finding above still stands — the AI adds the part a
# rule table cannot: which two facts about THIS account combine into a problem,
# and what the one thing worth doing first is.

AI_SYSTEM = (
    "You advise a Persian-speaking man who enters X (Twitter) giveaways with "
    "about thirty accounts. His goal is narrow and specific: the person "
    "RUNNING the giveaway must SEE his comment.\n"
    "You are given one account, already measured. Every number is a "
    "measurement — never contradict one, never invent one, never round one "
    "into a different number. If a field is missing, it was not measured: say "
    "nothing about it rather than guessing.\n"
    "You are also given the findings X's own published algorithm produces for "
    "this account. Your job is NOT to repeat them. Your job is to say what a "
    "careful person would notice on top of them:\n"
    "  - which two or three facts COMBINE into a problem the separate "
    "findings do not show;\n"
    "  - what this account should do FIRST, given everything at once;\n"
    "  - whether this account should be used for giveaways at all right now.\n"
    "Facts you may rely on, all from the published algorithm: a reply from an "
    "account the viewer does not follow never enters the For You feed at all, "
    "so the only paths to the host are his notifications and the conversation "
    "under his post; duplicate-text replies are clustered and labelled "
    "COPYPASTA_SPAM by a job aimed specifically at replies; a low-quality link "
    "earns SPAM_HIGH_RECALL; the spam model divides reports by likes, so likes "
    "on one's own posts are a shield; the behaviour model reads the TIMING "
    "between actions and is built to see mechanical cadence; a post stops "
    "being recommended 48 hours after it is written; accounts under 1000 "
    "followers with under 1000 impressions get a boost, but only on original "
    "posts, never on replies.\n"
    "Write Persian, simple and direct, addressed to him as «تو». Persian "
    "digits. No English words except real identifiers (rule and label names). "
    "Never use the middle dot «·» next to a digit. Be concrete: «پینِ این "
    "اکانت را بردار» not «پروفایلت را بهبود بده». If the account is genuinely "
    "fine, say so in one line instead of manufacturing advice."
)

AI_SCHEMA = {
    "type": "object",
    "required": ["verdict", "headline", "insights", "first_action"],
    "properties": {
        "verdict": {"type": "string",
                    "enum": ["healthy", "watch", "repair", "stop"]},
        "headline": {"type": "string"},
        "insights": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "body"],
                "properties": {"title": {"type": "string"},
                               "body": {"type": "string"}},
            },
        },
        "first_action": {"type": "string"},
        "use_for_giveaways": {"type": "boolean"},
    },
}

AI_VERDICT_FA = {
    "healthy": ("🟢", "سالم"),
    "watch": ("🟡", "زیر نظر"),
    "repair": ("🟠", "نیاز به بازسازی"),
    "stop": ("🔴", "فعلاً استفاده نکن"),
}


def ai_payload(audit):
    """Exactly what the model is allowed to see. Nothing raw, nothing secret.

    No handle either: the model is answering about "this account", and a
    screen name is the one field in the record that identifies a real person
    on a public platform. It adds nothing to the judgement.
    """
    facts = audit.get("facts") or {}
    profile = facts.get("profile") or {}
    behaviour = facts.get("behaviour") or {}
    diagnosis = facts.get("diagnosis") or {}
    clusters = facts.get("clusters") or []
    return {
        "score_out_of_100": audit.get("score"),
        "comments_cannot_be_seen_by_strangers": bool(audit.get("gated")),
        "measured": {
            "followers": profile.get("followers"),
            "following": profile.get("friends"),
            "posts": profile.get("statuses"),
            "likes_given": profile.get("favourites"),
            "account_is_locked": profile.get("protected"),
            "has_avatar": profile.get("has_avatar"),
            "has_banner": profile.get("has_banner"),
            "has_pinned_post": bool(profile.get("pinned_tweet_id")),
            "bio_is_empty": not str(profile.get("description") or "").strip(),
            "comments_examined": facts.get("comments"),
            "giveaway_entries": facts.get("entries"),
            "median_hours_late": (round(facts["lateness"] / 3600.0, 1)
                                  if facts.get("lateness") else None),
            "action_timing_regularity_pct": (
                round(behaviour["cadence"] * 100)
                if behaviour.get("cadence") is not None else None),
            "duplicate_text_clusters": len(clusters),
            "reply_impressions_baseline": (facts.get("ghost_state")
                                           and profile.get("_views")) or None,
        },
        "not_measured": [
            "whether this account reads or scrolls (never recorded here)",
            "its user-cred PageRank score (not readable from outside)",
            "how comments rank INSIDE a conversation (X did not publish it)",
        ],
        "visibility_diagnosis": {
            "family": diagnosis.get("family"),
            "explanation_fa": diagnosis.get("fa"),
            "candidate_rules": diagnosis.get("rule"),
        },
        "findings_already_given_to_him": [
            {"title": a.get("title"), "why": a.get("why")}
            for a in (audit.get("advice") or [])[:8]
        ],
    }


#: Verdicts in order of concern, mildest first.
_VERDICT_ORDER = ("healthy", "watch", "repair", "stop")


def _floor_verdict(verdict, audit):
    """Raise the model's verdict to at least what the measurements justify."""
    floor = "healthy"
    urgent = {a["key"] for a in (audit.get("advice") or [])} & set(URGENT)
    if urgent:
        floor = "repair"
    if audit.get("gated"):
        floor = "stop"
    elif (audit.get("parts") or {}).get("profile", {}).get("health") == 0.0:
        # A locked account is as fatal as an invisible one: the host is not a
        # follower, so a locked account's comment reaches nobody either.
        floor = "stop"
    elif int(audit.get("score") or 100) < 70:
        floor = max(floor, "repair", key=_VERDICT_ORDER.index)
    return max(verdict, floor, key=_VERDICT_ORDER.index)


def ai_review(audit, conn=None):
    """One account's AI reading. Returns the dict, or None when unavailable.

    Never raises: a model that is down must not stop an audit that has already
    measured everything it needed.
    """
    caller = CTX.get("ai_json")
    if not callable(caller):
        return None
    try:
        result, model = caller(AI_SYSTEM, ai_payload(audit), AI_SCHEMA, 45)
    except Exception as exc:
        # Remembered, not just logged. Measured on the live server the first
        # time this ran: three models answered 503 in nine seconds and the
        # feature simply showed no AI section — with nothing on any screen
        # saying the model had been asked and had refused.
        _log("advisor AI failed: %s" % type(exc).__name__)
        if conn is not None:
            try:
                set_setting("ai_last_error",
                            "%s: %s" % (type(exc).__name__, str(exc)[:120]),
                            conn=conn)
                set_setting("ai_last_error_at", _now(), conn=conn)
            except sqlite3.Error:
                pass
        return None
    if not isinstance(result, dict):
        return None
    verdict = str(result.get("verdict") or "").strip()
    if verdict not in AI_VERDICT_FA:
        verdict = "watch"
    # The model may be gloomier than the measurements, never sunnier. A
    # «سالم» printed directly above a duplicate-text cluster would teach
    # Mohsen to stop reading the deterministic half — and the deterministic
    # half is the one that was actually measured.
    verdict = _floor_verdict(verdict, audit)
    insights = []
    for item in (result.get("insights") or [])[:4]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:120]
        body = str(item.get("body") or "").strip()[:900]
        if title and body:
            insights.append({"title": title, "body": body})
    if conn is not None:
        try:
            set_setting("ai_last_error", "", conn=conn)
        except sqlite3.Error:
            pass
    return {
        "verdict": verdict,
        "headline": str(result.get("headline") or "").strip()[:300],
        "insights": insights,
        "first_action": str(result.get("first_action") or "").strip()[:500],
        "use_for_giveaways": bool(result.get("use_for_giveaways", True))
                             and verdict != "stop",
        "model": str(model or "")[:80],
        "at": _now(),
    }


def save_audit(audit, conn=None):
    own = conn is None
    conn = conn or db()
    try:
        conn.execute(
            "INSERT INTO x_advisor_audits (handle, score, parts_json, "
            " advice_json, facts_json, digest, model_version, checked_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(handle) DO UPDATE SET score=excluded.score, "
            "  parts_json=excluded.parts_json, advice_json=excluded.advice_json, "
            "  facts_json=excluded.facts_json, digest=excluded.digest, "
            "  model_version=excluded.model_version, checked_at=excluded.checked_at, "
            "  updated_at=excluded.updated_at",
            (audit["handle"], int(audit["score"]),
             json.dumps(audit["parts"], ensure_ascii=False),
             json.dumps(audit["advice"], ensure_ascii=False),
             json.dumps(dict(audit["facts"], ai=audit.get("ai")),
                        ensure_ascii=False, default=str),
             audit["digest"], X.MODEL_VERSION, float(audit["checked_at"]),
             datetime.now(timezone.utc).isoformat()))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def load_audits(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        rows = conn.execute(
            "SELECT * FROM x_advisor_audits ORDER BY score ASC").fetchall()
        out = []
        for row in rows:
            try:
                out.append({
                    "handle": row["handle"], "score": int(row["score"]),
                    "parts": json.loads(row["parts_json"] or "{}"),
                    "advice": json.loads(row["advice_json"] or "[]"),
                    "facts": json.loads(row["facts_json"] or "{}"),
                    "ai": (json.loads(row["facts_json"] or "{}") or {}).get("ai"),
                    "digest": row["digest"],
                    "gated": int(row["score"]) <= X.VISIBILITY_GATE
                             and (json.loads(row["parts_json"] or "{}")
                                  .get("visibility", {}).get("health", 1) == 0),
                    "checked_at": float(row["checked_at"] or 0),
                })
            except (TypeError, ValueError):
                continue
        return out
    finally:
        if own:
            conn.close()


def load_audit(handle, conn=None):
    for audit in load_audits(conn=conn):
        if audit["handle"] == handle:
            return audit
    return None


def run_audit(conn=None):
    """Audit every known account. Returns the list, worst score first."""
    own = conn is None
    conn = conn or db()
    try:
        ensure_schema(conn=conn)
        # Snapshot what the table says BEFORE this run overwrites it — the AI
        # budget is spent on what changed, and nothing can change once the new
        # audit has been written over the old one.
        before = {a["handle"]: a for a in load_audits(conn=conn)}
        # Own-session reads first: everything below wants the numbers, and a
        # TTL means most ticks skip this entirely.
        refresh_profiles(conn)
        corpus = all_recent_comments(conn)
        fleet = fleet_view_median(conn)
        audits = []
        for handle in account_handles(conn):
            try:
                audit = audit_account(handle, conn=conn, corpus=corpus,
                                      fleet_views=fleet)
            except sqlite3.Error:
                raise
            except Exception as exc:
                _log("advisor: %s failed: %s" % (handle, type(exc).__name__))
                continue
            save_audit(audit, conn=conn)
            audits.append(audit)
        conn.commit()
        audits.sort(key=lambda a: a["score"])
        # The AI reads the accounts that need reading, worst first, and only
        # so many per run. Thirty model calls a day for thirty accounts would
        # be the largest single consumer in the system for a screen that is
        # opened once a morning; the healthy tail gets read on later runs.
        if ai_enabled(conn=conn):
            budget = int(get_setting("ai_budget", "6", conn=conn) or 6)
            for audit in audits:
                if budget <= 0:
                    break
                previous = before.get(audit["handle"])
                if not _ai_due(previous, audit):
                    # Nothing changed and the reading is fresh: keep the one
                    # that is already there rather than blanking it.
                    audit["ai"] = (previous or {}).get("ai")
                    save_audit(audit, conn=conn)
                    continue
                review = ai_review(audit, conn=conn)
                if review is None:
                    break   # the model is down; do not spend the rest failing
                audit["ai"] = review
                save_audit(audit, conn=conn)
                budget -= 1
            conn.commit()
        set_setting("last_run_at", _now(), conn=conn)
        conn.commit()
        return audits
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# Speaking — a daily digest, plus the three things that cannot wait
# ---------------------------------------------------------------------------

def _claim(conn, kind, handle, token):
    """Insert-before-send. False when this exact thing was already announced."""
    key = "%s|%s|%s" % (kind, handle or "", token)
    try:
        conn.execute(
            "INSERT INTO x_advisor_sent (dedup_key, handle, kind, sent_at, created_at) "
            "VALUES (?,?,?,?,?)",
            (key, handle, kind, _now(), datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def _notify(kind, payload):
    fn = CTX.get("notify")
    if not callable(fn):
        return None
    try:
        return fn(kind, payload)
    except Exception as exc:
        _log("advisor notify failed: %s" % type(exc).__name__)
        return None


def _digest_day():
    return datetime.fromtimestamp(_now(), TEHRAN_TZ).strftime("%Y-%m-%d")


def digest_due(conn):
    """True once per Tehran day, at or after DIGEST_HOUR."""
    now = datetime.fromtimestamp(_now(), TEHRAN_TZ)
    if now.hour < DIGEST_HOUR:
        return False
    return get_setting("digest_day", "", conn=conn) != _digest_day()


def urgent_findings(audits, conn):
    """Only what changed since the last time it was said, and only if urgent."""
    out = []
    for audit in audits:
        keys = [a["key"] for a in audit["advice"] if a["key"] in URGENT]
        if not keys:
            continue
        token = "%s|%s" % (",".join(sorted(keys)), audit["digest"])
        if _claim(conn, "urgent", audit["handle"], token):
            out.append(audit)
    return out


def tick(conn=None):
    """One advisor beat. Cheap, and does nothing at all most of the time."""
    own = conn is None
    conn = conn or db()
    try:
        ensure_schema(conn=conn)
        if not enabled(conn=conn):
            return {"ran": False}
        due = digest_due(conn)
        last = float(get_setting("last_run_at", "0", conn=conn) or 0)
        # Between digests it re-audits every few hours, which is what makes an
        # urgent finding urgent rather than "noticed tomorrow".
        if not due and (_now() - last) < 4 * 3600:
            return {"ran": False}
        audits = run_audit(conn=conn)
        urgent = urgent_findings(audits, conn)
        for audit in urgent:
            _notify("advice_urgent", {"audit": audit})
        if due:
            if _claim(conn, "digest", "", _digest_day()):
                _notify("advice_digest", {"audits": audits})
                set_setting("digest_day", _digest_day(), conn=conn)
                conn.commit()
        return {"ran": True, "audited": len(audits), "urgent": len(urgent),
                "digest": bool(due)}
    finally:
        if own:
            conn.close()


def _loop():
    while not _stop.is_set():
        try:
            tick()
        except Exception as exc:
            _log("advisor loop: %s" % type(exc).__name__)
        _stop.wait(900)


def start(**kw):
    global _thread
    configure(**kw)
    if not CTX.get("db_path"):
        raise RuntimeError("x_advisor needs db_path")
    ensure_schema()
    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, daemon=True,
                                   name="x-advisor")
        _thread.start()
        return True


def stop():
    _stop.set()


# ---------------------------------------------------------------------------
# Persian rendering
# ---------------------------------------------------------------------------
#
# Same bidi discipline the rest of this app learned the hard way: every line
# starts with a right-to-left mark so a leading digit or a Latin handle cannot
# flip the line, and a handle is wrapped in isolates so «@Ali» does not swap
# ends with the words around it.

_RLM = "‏"
_LRI = "⁦"
_PDI = "⁩"
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

CB = "xa"
PAGE_SIZE = 8


def _rtl(line):
    return _RLM + line


def _fa(value):
    return str(value).translate(_FA_DIGITS)


def _esc(text):
    return (str(text or "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def _handle(handle):
    return _LRI + _esc(str(handle or "")) + _PDI


_RTL_CHARS = re.compile(r"[\u0600-\u06FF]")

#: A number standing on its own, never one inside an identifier. «۳ کامنت»
#: should be Persian; `BBQDuplicateTextRepliesProd` and `bot/6754` must not be
#: touched, or the rule stops being searchable in the repository it names.
_STANDALONE_NUMBER = re.compile(r"(?<![A-Za-z0-9_@./:-])\d+(?![A-Za-z0-9_@./-])")


def _fa_text(text):
    return _STANDALONE_NUMBER.sub(lambda m: _fa(m.group(0)), str(text or ""))


def _ltr(text):
    """Latin inside a Persian line, isolated so it cannot swap ends.

    A rule name like `TimelineHomeRecommendations` put its surrounding bracket
    on the wrong side of the screen without this — the same bidi fault the rest
    of this app has already paid for.

    Text that is ITSELF Persian is escaped and returned unchanged: wrapping a
    Persian phrase in a left-to-right isolate is the same bug pointing the
    other way, and it is what moved «(یکی از ۵۶ قانونِ …)» brackets around.
    """
    value = str(text or "")
    if _RTL_CHARS.search(value):
        return _esc(value)
    return _LRI + _esc(value) + _PDI


#: Five slots, always five, filled left to right of the reader's eye. Block
#: characters (█) were tried first and are worse here for two reasons: they
#: have no empty counterpart, so a 40% bar and a 100% bar are only comparable
#: if you count them, and a bar with no right-hand edge in an RTL line gives
#: the eye nothing to measure against.
def _meter(health):
    try:
        value = max(0.0, min(1.0, float(health)))
    except (TypeError, ValueError):
        value = 0.0
    filled = int(round(value * 5))
    return "%s%s  %s٪" % ("●" * filled, "○" * (5 - filled),
                          _fa(int(round(value * 100))))


def _score_icon(score, gated=False):
    if gated:
        return "⛔️"
    if score >= 85:
        return "🟢"
    if score >= 70:
        return "🟡"
    return "🔴"


def _hours(seconds):
    try:
        return _fa(int(round(float(seconds) / 3600.0)))
    except (TypeError, ValueError):
        return "؟"


def _clock(ts):
    if not ts:
        return "—"
    return _fa(datetime.fromtimestamp(float(ts), TEHRAN_TZ)
               .strftime("%Y/%m/%d %H:%M"))


def home_view(page=0, conn=None):
    """«پیشنهاد ارتقا» — the list, worst account first.

    Worst first on purpose: this screen exists to be acted on, and the account
    that most needs work is the one that should not need scrolling to.
    """
    own = conn is None
    conn = conn or db()
    try:
        ensure_schema(conn=conn)
        audits = load_audits(conn=conn)
        last = float(get_setting("last_run_at", "0", conn=conn) or 0)
        on = enabled(conn=conn)
        lines = [_rtl("📈 <b>پیشنهاد ارتقای اکانت‌ها</b>"), ""]
        lines.append(_rtl("بر پایهٔ الگوریتمِ منتشرشدهٔ خودِ ایکس"))
        lines.append(_rtl("<code>%s</code>" % _ltr("xai-org/x-algorithm")))
        lines.append(_rtl("%s · آخرین بررسی: %s"
                          % ("🟢 روشن" if on else "🔴 خاموش", _clock(last))))
        if not audits:
            lines += ["", _rtl("هنوز بررسی‌ای انجام نشده. «بررسی همه» را بزن.")]
        else:
            blocked = [a for a in audits if a.get("gated")]
            weak = [a for a in audits if not a.get("gated") and a["score"] < 70]
            lines += ["",
                      _rtl("📊 <b>%s اکانت</b>" % _fa(len(audits))),
                      _rtl("⛔️ کامنتشان به کسی نمی‌رسد: <b>%s</b>"
                           % _fa(len(blocked))),
                      _rtl("🔴 نیاز به کار دارند: <b>%s</b>" % _fa(len(weak))),
                      _rtl("🟢 خوب‌اند: <b>%s</b>"
                           % _fa(sum(1 for a in audits if a["score"] >= 85)))]
            with_profile = sum(1 for a in audits
                               if (a["facts"].get("profile") or {}).get("ok"))
            if with_profile < len(audits):
                # Said plainly, because the fix is his to make and nothing
                # else on the screen hints at it: an account with no uploaded
                # session is audited from the outside only.
                lines.append(_rtl("🔑 نشستِ خودِ اکانت برای <b>%s</b> از %s تا "
                                  "هست؛ بقیه فقط از بیرون سنجیده می‌شوند."
                                  % (_fa(with_profile), _fa(len(audits)))))
            counts = {}
            for audit in audits:
                for item in audit["advice"]:
                    counts[item["key"]] = counts.get(item["key"], 0) + 1
            if counts:
                lines += ["", _rtl("🎯 <b>بیشترین کاری که باید بکنی</b>")]
                for key, n in sorted(counts.items(), key=lambda kv: -kv[1])[:3]:
                    title = X.advice_title(key)
                    lines.append(_rtl("• %s — <b>%s</b> اکانت"
                                      % (_esc(title), _fa(n))))

        pages = max(1, (len(audits) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(int(page), pages - 1))
        window = audits[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        if window:
            lines += ["", _rtl("📋 <b>اکانت‌ها — صفحهٔ %s از %s</b>"
                               % (_fa(page + 1), _fa(pages)))]
        for audit in window:
            lines.append(_rtl("%s <b>%s</b> — امتیاز <b>%s</b>"
                              % (_score_icon(audit["score"], audit.get("gated")),
                                 _handle(audit["handle"]), _fa(audit["score"]))))
            review = audit.get("ai") or {}
            if review.get("headline"):
                icon, _v = AI_VERDICT_FA.get(review.get("verdict"), ("🟡", ""))
                lines.append(_rtl("      %s <i>%s</i>"
                                  % (icon, _fa_text(_esc(review["headline"][:120])))))
            else:
                top = audit["advice"][0] if audit["advice"] else None
                if top:
                    lines.append(_rtl("      ↳ <i>%s</i>" % _esc(top["title"])))

        kb = []
        if pages > 1:
            row = []
            if page > 0:
                row.append({"text": "‹ قبلی",
                            "callback_data": "%s:home:%d" % (CB, page - 1)})
            row.append({"text": "%s/%s" % (_fa(page + 1), _fa(pages)),
                        "callback_data": "%s:home:%d" % (CB, page)})
            if page < pages - 1:
                row.append({"text": "بعدی ›",
                            "callback_data": "%s:home:%d" % (CB, page + 1)})
            kb.append(row)
        for audit in window:
            kb.append([{"text": "%s %s · %s"
                                % (_score_icon(audit["score"], audit.get("gated")),
                                   audit["handle"], _fa(audit["score"])),
                        "callback_data": "%s:a:%s" % (CB, audit["handle"])}])
        kb += [
            [{"text": "🔄 بررسی همه همین حالا", "callback_data": "%s:run" % CB}],
            [{"text": "📚 قاعده‌های کلی", "callback_data": "%s:rules" % CB},
             {"text": "⚙️ تنظیمات", "callback_data": "%s:cfg" % CB}],
            [{"text": "بازگشت", "callback_data": "%s:back" % CB}],
        ]
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def account_view(handle, conn=None):
    """One account: what was measured, then what to do about it."""
    own = conn is None
    conn = conn or db()
    try:
        audit = load_audit(handle, conn=conn)
        if audit is None:
            return (_rtl("برای این اکانت هنوز بررسی‌ای ثبت نشده."),
                    [[{"text": "بازگشت", "callback_data": "%s:home:0" % CB}]])
        facts = audit["facts"]
        lines = [_rtl("📈 <b>%s</b>" % _handle(audit["handle"])),
                 _rtl("امتیاز: %s <b>%s</b> از ۱۰۰"
                      % (_score_icon(audit["score"], audit.get("gated")),
                         _fa(audit["score"])))]
        if audit.get("gated"):
            lines.append(_rtl("⛔️ <b>سقفِ امتیاز اعمال شد:</b> تا وقتی ناظر "
                              "بی‌طرف ریپلای‌ها را نبیند، بقیهٔ نمره‌ها اهمیتی "
                              "ندارند."))
        lines.append("")
        for key, part in audit["parts"].items():
            lines.append(_rtl("%s %s: %s%s"
                              % ("•" if part["known"] else "◦",
                                 _esc(part["fa"]),
                                 _meter(part["health"]),
                                 "" if part["known"] else "  <i>(اندازه‌گیری نشده)</i>")))

        review = audit.get("ai") or {}
        if review:
            icon, verdict_fa = AI_VERDICT_FA.get(review.get("verdict"),
                                                 ("🟡", "زیر نظر"))
            lines += ["", _rtl("🤖 <b>نظر هوش مصنوعی</b> — %s %s"
                               % (icon, _esc(verdict_fa)))]
            if review.get("headline"):
                lines.append(_rtl("<i>%s</i>" % _fa_text(_esc(review["headline"]))))
            if review.get("first_action"):
                lines.append(_rtl("▶️ <b>اول این را بکن:</b> %s"
                                  % _fa_text(_esc(review["first_action"]))))
            if review.get("use_for_giveaways") is False:
                lines.append(_rtl("⛔️ می‌گوید فعلاً این اکانت را برای گیواوی "
                                  "استفاده نکن."))
            for item in review.get("insights") or []:
                lines.append("")
                lines.append(_rtl("• <b>%s</b>" % _fa_text(_esc(item["title"]))))
                lines.append(_rtl(_fa_text(_esc(item["body"]))))

        diagnosis = facts.get("diagnosis") or {}
        lines += ["", _rtl("🔍 <b>تشخیص دیده‌شدن</b>"),
                  _rtl("%s" % _esc(X.DIAGNOSIS_FA.get(diagnosis.get("family"),
                                                      "نامشخص")))]
        if diagnosis.get("fa"):
            lines.append(_rtl("<i>%s</i>" % _esc(diagnosis["fa"])))
        if diagnosis.get("rule"):
            lines.append(_rtl("قانون: <code>%s</code>" % _ltr(diagnosis["rule"])))

        profile = facts.get("profile") or {}
        if profile.get("ok"):
            lines += ["", _rtl("👤 <b>خودِ اکانت</b> <i>(از نشست خودش)</i>"),
                      _rtl("فالوئر: <b>%s</b> · فالووینگ: <b>%s</b>"
                           % (_fa(profile.get("followers", 0)),
                              _fa(profile.get("friends", 0)))),
                      _rtl("پست: <b>%s</b> · لایک‌کرده: <b>%s</b>"
                           % (_fa(profile.get("statuses", 0)),
                              _fa(profile.get("favourites", 0))))]
            flags = []
            if profile.get("protected"):
                flags.append("🔒 قفل")
            if profile.get("has_avatar") is False:
                flags.append("بدون عکس")
            if profile.get("has_banner") is False:
                flags.append("بدون کاور")
            if profile.get("pinned_tweet_id"):
                flags.append("📌 پستِ پین‌شده دارد")
            if flags:
                lines.append(_rtl("، ".join(flags)))
        elif facts.get("profile_error"):
            lines += ["", _rtl("👤 <i>نشستِ خودِ این اکانت خوانده نشد: %s</i>"
                               % _esc(str(facts["profile_error"])[:90]))]

        lines += ["", _rtl("📐 <b>اندازه‌گیری‌ها</b>"),
                  _rtl("کامنت‌های بررسی‌شده: <b>%s</b>"
                       % _fa(facts.get("comments", 0))),
                  _rtl("ورود به گیواوی: <b>%s</b> بار" % _fa(facts.get("entries", 0)))]
        if facts.get("lateness") is not None:
            lines.append(_rtl("میانهٔ تأخیر تا کامنت: <b>%s</b> ساعت بعد از پست"
                              % _hours(facts["lateness"])))
        behaviour = facts.get("behaviour") or {}
        if behaviour.get("cadence") is not None:
            lines.append(_rtl("یکنواختیِ فاصلهٔ کارها: <b>%s٪</b>"
                              % _fa(int(round(behaviour["cadence"] * 100)))))
        if behaviour.get("consumption_unknown"):
            lines.append(_rtl("<i>«خواندن» در این سیستم ثبت نمی‌شود، پس سرِ "
                              "«ریپلای‌اسپمِ بدون مصرف» کامل سنجیده نشده.</i>"))
        clusters = facts.get("clusters") or []
        if clusters:
            lines.append(_rtl("⚠️ <b>%s</b> کامنت در خوشهٔ متنِ نزدیک به هم"
                              % _fa(sum(c["size"] for c in clusters))))

        lines += ["", _rtl("✅ <b>کارهایی که باید بکنی</b>")]
        if not audit["advice"]:
            lines.append(_rtl("چیزی برای اصلاح پیدا نشد."))
        # The diagnosis sentence is already printed above under «تشخیص
        # دیده‌شدن». Repeating it verbatim as the reason for the first
        # suggestion filled a third of the card with the same paragraph twice.
        said = (diagnosis.get("fa") or "").strip()
        for n, item in enumerate(audit["advice"], 1):
            lines.append("")
            lines.append(_rtl("<b>%s. %s</b>" % (_fa(n), _esc(item["title"]))))
            why = (item.get("why") or "").strip()
            if why and why != said:
                lines.append(_rtl("چرا برای این اکانت: <i>%s</i>"
                                  % _fa_text(_esc(why))))
            lines.append(_rtl(_fa_text(_esc(item["body"]))))
            lines.append(_rtl("<code>%s</code>" % _ltr(item["source"])))

        kb = [[{"text": "🔄 بررسی دوباره",
                "callback_data": "%s:one:%s" % (CB, audit["handle"])}],
              [{"text": "⬅️ برگشت به فهرست", "callback_data": "%s:home:0" % CB}]]
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def rules_view(conn=None):
    """The principles: true of every account, so said once and not pinned to
    anybody as if it were a finding about them."""
    lines = [_rtl("📚 <b>قاعده‌های کلی</b>"), "",
             _rtl("اینها دربارهٔ همهٔ اکانت‌هاست و از خودِ کدِ منتشرشدهٔ ایکس "
                  "درآمده‌اند، نه از حدس."), ""]
    for item in X.principles():
        lines.append(_rtl("<b>• %s</b>" % _esc(item["fa_title"])))
        lines.append(_rtl(_fa_text(_esc(item["fa_body"]))))
        lines.append(_rtl("<code>%s</code>" % _ltr(item["source"])))
        lines.append("")
    lines.append(_rtl("🏷 <b>برچسب‌هایی که پست را کامل برمی‌دارند</b>"))
    for info in X.labels_with_effect(X.E_GONE):
        lines.append(_rtl("• <code>%s</code> — %s"
                          % (_ltr(info["id"]), _esc(info["fa_effect"]))))
    lines += ["",
              _rtl("🧭 منبع: <code>%s</code>" % _ltr(X.ALGORITHM_SOURCE["repo"])),
              _rtl("کامیت: <code>%s</code> (%s)"
                   % (_ltr(X.ALGORITHM_SOURCE["commit"][:12]),
                      _fa(X.ALGORITHM_SOURCE["commit_date"]))),
              _rtl("تعداد قانون‌های بررسی‌شده: <b>%s</b> برای همه و <b>%s</b> "
                   "برای پیشنهاد به غیرفالوئرها" % tuple(_fa(n) for n in X.rule_count()))]
    return ("\n".join(lines),
            [[{"text": "⬅️ برگشت", "callback_data": "%s:home:0" % CB}]])


def settings_view(conn=None):
    own = conn is None
    conn = conn or db()
    try:
        ensure_schema(conn=conn)
        on = enabled(conn=conn)
        lines = [_rtl("⚙️ <b>تنظیمات پیشنهاد ارتقا</b>"), "",
                 _rtl("وضعیت: %s" % ("🟢 روشن" if on else "🔴 خاموش")),
                 _rtl("گزارش روزانه: هر روز ساعت <b>%s</b> به وقت تهران"
                      % _fa(DIGEST_HOUR)),
                 _rtl("هشدار فوری: فقط برای پنهان‌شدن اکانت، متنِ تکراری و "
                      "لینک در کامنت"), "",
                 _rtl("<i>چرا روزانه و نه ساعتی: کارهایی که این برچسب‌ها را "
                      "می‌سازند خودشان دسته‌ای و روزانه‌اند — agatha کارِ "
                      "دسته‌ایِ آفلاین است، گزارشِ «زیر کاپوت» روزانه جمع "
                      "می‌شود و PageRank هم دوره‌ای. عددی که ساعت ۱۰ عوض "
                      "نمی‌شود، ساعت ۱۱ هم عوض نمی‌شود.</i>")]
        ai_on = ai_enabled(conn=conn)
        lines += ["",
                  _rtl("🤖 نظر هوش مصنوعی: %s" % ("🟢 روشن" if ai_on else "🔴 خاموش")),
                  _rtl("<i>هوش مصنوعی فقط دربارهٔ چیزهایی حرف می‌زند که همین‌جا "
                       "اندازه گرفته شده — هیچ عددی را خودش نمی‌سازد. هر دور، "
                       "حداکثر چند اکانت که وضعشان عوض شده خوانده می‌شوند.</i>")]
        last_error = get_setting("ai_last_error", "", conn=conn)
        if last_error:
            lines.append(_rtl("⚠️ آخرین بار مدل جواب نداد: <code>%s</code>"
                              % _esc(last_error[:90])))
            lines.append(_rtl("<i>یعنی نمرهٔ اکانت‌ها و پیشنهادهای قطعی سر "
                              "جایشان‌اند، فقط بخشِ «نظر هوش مصنوعی» خالی "
                              "می‌ماند تا مدل آزاد شود.</i>"))
        kb = [[{"text": "🔴 خاموش کن" if on else "🟢 روشن کن",
                "callback_data": "%s:toggle" % CB}],
              [{"text": ("🤖 هوش مصنوعی: خاموش کن" if ai_on
                         else "🤖 هوش مصنوعی: روشن کن"),
                "callback_data": "%s:aitoggle" % CB}],
              [{"text": "⬅️ برگشت", "callback_data": "%s:home:0" % CB}]]
        return "\n".join(lines), kb
    finally:
        if own:
            conn.close()


def toggle(key="enabled", conn=None):
    own = conn is None
    conn = conn or db()
    try:
        ensure_schema(conn=conn)
        current = enabled(conn=conn) if key == "enabled" else ai_enabled(conn=conn)
        set_setting(key, "0" if current else "1", conn=conn)
        conn.commit()
    finally:
        if own:
            conn.close()


def notification_text(kind, payload):
    """What the bot posts. Rendered here so the bot never formats a fact."""
    if kind == "advice_urgent":
        audit = payload["audit"]
        lines = [_rtl("⚠️ <b>پیشنهاد فوری — %s</b>" % _handle(audit["handle"])),
                 _rtl("امتیاز: <b>%s</b> از ۱۰۰" % _fa(audit["score"])), ""]
        review = audit.get("ai") or {}
        if review.get("first_action"):
            lines += [_rtl("▶️ <b>اول این را بکن</b>"),
                      _rtl(_fa_text(_esc(review["first_action"]))), ""]
        for item in audit["advice"]:
            if item["key"] not in URGENT:
                continue
            lines.append(_rtl("<b>• %s</b>" % _esc(item["title"])))
            if item.get("why"):
                lines.append(_rtl("<i>%s</i>" % _esc(item["why"])))
            lines.append(_rtl(_esc(item["body"])))
            lines.append("")
        return "\n".join(lines).rstrip()
    if kind == "advice_digest":
        audits = payload["audits"]
        blocked = [a for a in audits if a.get("gated")]
        weak = [a for a in audits if not a.get("gated") and a["score"] < 70]
        lines = [_rtl("📈 <b>گزارش روزانهٔ ارتقای اکانت‌ها</b>"), ""]
        lines.append(_rtl("%s اکانت بررسی شد." % _fa(len(audits))))
        if blocked:
            lines += ["", _rtl("⛔️ <b>کامنتِ این‌ها به کسی نمی‌رسد</b>")]
            for audit in blocked[:5]:
                lines.append(_rtl("• %s" % _handle(audit["handle"])))
        if weak:
            lines += ["", _rtl("🔴 <b>این‌ها کار دارند</b>")]
            for audit in weak[:5]:
                top = audit["advice"][0]["title"] if audit["advice"] else ""
                lines.append(_rtl("• %s — %s"
                                  % (_handle(audit["handle"]),
                                     _fa_text(_esc(top)))))
        counts = {}
        for audit in audits:
            for item in audit["advice"]:
                counts[item["key"]] = counts.get(item["key"], 0) + 1
        if counts:
            lines += ["", _rtl("🎯 <b>بیشترین کارِ مشترک</b>")]
            for key, n in sorted(counts.items(), key=lambda kv: -kv[1])[:3]:
                title = X.advice_title(key)
                lines.append(_rtl("• %s — <b>%s</b> اکانت"
                                  % (_esc(title), _fa(n))))
        if not blocked and not weak:
            lines += ["", _rtl("🟢 امروز هیچ اکانتی زیر خط نیست.")]
        return "\n".join(lines)
    return ""
