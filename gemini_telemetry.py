"""Safe, additive Gemini request telemetry and read-only reporting.

Detailed events are intentionally retained for at least 400 days. This release
does not purge or aggregate them automatically; a future maintenance release
must add an explicit, audited archive/retention action.
"""
import json
import math
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

TELEMETRY_SCHEMA_VERSION = "usage-v1"
USAGE_FIELDS = (
    "promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount",
    "cachedContentTokenCount", "toolUsePromptTokenCount", "totalTokenCount",
)
_BLOCKED_KEYS = {
    "key", "apikey", "apikeyvalue", "authorization", "headers", "secret",
    "access_token", "accesstoken", "token", "prompt", "response", "contents",
    "content", "text", "data", "file", "filename", "uri",
}
_KNOWN_USAGE_KEYS = {name.lower() for name in USAGE_FIELDS} | {
    "traffictype",
}
MAX_TOKEN_COUNT = 10**12


def ensure_schema(db_path):
    """Create telemetry tables atomically and idempotently."""
    conn = sqlite3.connect(db_path, timeout=15)
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS gemini_usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            request_started_at TEXT,
            request_finished_at TEXT,
            latency_ms INTEGER,
            request_id TEXT NOT NULL UNIQUE,
            parent_operation_id TEXT NOT NULL,
            route TEXT NOT NULL DEFAULT 'unknown',
            purpose TEXT NOT NULL DEFAULT 'unknown',
            feature TEXT NOT NULL DEFAULT 'unknown',
            model_requested TEXT,
            model_actual TEXT,
            key_index INTEGER,
            key_fingerprint TEXT,
            key_tier TEXT NOT NULL DEFAULT 'unknown',
            attempt_number INTEGER,
            max_attempts INTEGER,
            http_status INTEGER,
            provider_status TEXT,
            success INTEGER NOT NULL DEFAULT 0,
            error_class TEXT,
            error_code TEXT,
            finish_reason TEXT,
            prompt_token_count INTEGER,
            candidates_token_count INTEGER,
            thoughts_token_count INTEGER,
            cached_content_token_count INTEGER,
            tool_use_prompt_token_count INTEGER,
            total_token_count INTEGER,
            traffic_type TEXT,
            raw_usage_json TEXT,
            usage_present INTEGER NOT NULL DEFAULT 0,
            response_schema_version TEXT,
            provider TEXT NOT NULL DEFAULT 'gemini',
            metadata_version TEXT NOT NULL DEFAULT 'usage-v1',
            CHECK (success IN (0, 1)),
            CHECK (usage_present IN (0, 1)),
            CHECK (key_tier IN ('paid', 'free', 'unknown')),
            CHECK (prompt_token_count IS NULL OR prompt_token_count >= 0),
            CHECK (candidates_token_count IS NULL OR candidates_token_count >= 0),
            CHECK (thoughts_token_count IS NULL OR thoughts_token_count >= 0),
            CHECK (cached_content_token_count IS NULL OR cached_content_token_count >= 0),
            CHECK (tool_use_prompt_token_count IS NULL OR tool_use_prompt_token_count >= 0),
            CHECK (total_token_count IS NULL OR total_token_count >= 0)
        )""")
        # Additive columns for deployments created before capability routing.
        existing = {row[1] for row in conn.execute(
            "PRAGMA table_info(gemini_usage_events)")}
        for column, definition in (
            ("task_kind", "TEXT"),
            ("paid_escalated", "INTEGER NOT NULL DEFAULT 0"),
            ("selected_reason", "TEXT"),
            ("shard_index", "INTEGER"),
            ("shard_count", "INTEGER"),
            # Google Search grounding is billed per grounded request, not per
            # token, so it is counted separately from usageMetadata.
            ("grounding_requests", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in existing:
                conn.execute("ALTER TABLE gemini_usage_events ADD COLUMN %s %s"
                             % (column, definition))
        indexes = {
            "idx_gemini_usage_events_created": "created_at",
            "idx_gemini_usage_events_task_kind": "task_kind",
            "idx_gemini_usage_events_model": "model_requested",
            "idx_gemini_usage_events_key": "key_index",
            "idx_gemini_usage_events_route": "route",
            "idx_gemini_usage_events_feature": "feature",
            "idx_gemini_usage_events_success": "success",
            "idx_gemini_usage_events_operation": "parent_operation_id",
        }
        for name, column in indexes.items():
            conn.execute("CREATE INDEX IF NOT EXISTS %s ON gemini_usage_events(%s)" %
                         (name, column))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def new_operation_id():
    return "op-" + uuid.uuid4().hex


def new_request_id():
    return "req-" + uuid.uuid4().hex


def key_tier(key_index, explicit=None):
    """Durable tier when the caller knows it, else the legacy index rule.

    Index 0 was historically the only prepaid project, but a key that is
    removed and re-added lands on a new index, so an explicit stored tier
    always wins.  Getting this wrong silently reports paid spend as free.
    """
    tier = str(explicit or "").strip().lower()
    if tier in ("paid", "free"):
        return tier
    try:
        index = int(key_index)
    except (TypeError, ValueError):
        return "unknown"
    if index == 0:
        return "paid"
    if index >= 1:
        return "free"
    return "unknown"


#: Feature labels this telemetry will store. The list is an allowlist on
#: purpose: anything outside it becomes "unknown", which keeps the column's
#: cardinality bounded and guarantees no caller can write free text into it.
#:
#: Keeping it by hand has a cost, and the system paid it. «مانیتورینگ کار»,
#: «موزیک» and «طبیعی‌سازی» were all added to the router's attribution map
#: without being added here, so every one of their requests was filed as
#: feature=unknown — 1,540 rows over three days on 2026-09-02..05, the single
#: largest consumer in the system among them. The usage panel therefore
#: reported the AI's busiest feature as nothing at all. Both the purpose name
#: and its policy feature name are listed, because either can arrive here.
_FEATURES = {
    "qa", "translate", "voice", "transcribe", "comment", "relations", "weekly",
    "files", "admin", "unknown", "general_chat", "comment_generation",
    "translation", "transcription", "relationship_memory", "file_analysis",
    "admin_probe", "search", "web_search", "agentic", "server_ops",
    "reasoning", "deep_research", "code", "vision", "summarize", "bulk",
    "giveaway", "giveaway_screening", "giveaway_brief",
    "music_identify", "song_recognition",
    "natural", "naturalization",
    "variant", "text_variant",
    "gold", "gold_assistant",
    # «پیشنهاد ارتقا» — the per-account advice pass. Stored by NAME, so the
    # label has to be listed here or it files itself as feature=unknown.
    "x_advice", "account_advice",
}


def feature_for(purpose):
    value = str(purpose or "unknown").strip().lower()
    return value if value in _FEATURES else "unknown"


def _safe_key(name):
    return str(name).strip().lower().replace("-", "_")


def _safe_json(value, depth=0):
    if depth > 4:
        return "[truncated]"
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = str(key)
            normalized = _safe_key(name)
            # Preserve legitimate provider fields such as promptTokenCount and
            # cachedContentTokenCount.  Block exact secret-bearing fields and
            # obvious prompt/response fields, while retaining bounded unknown
            # numeric/status metadata for forward compatibility.
            if normalized in _BLOCKED_KEYS:
                continue
            if normalized not in _KNOWN_USAGE_KEYS and any(
                    word in normalized for word in ("prompt", "response", "content")):
                continue
            result[name[:80]] = _safe_json(item, depth + 1)
        return result
    if isinstance(value, list):
        return [_safe_json(item, depth + 1) for item in value[:100]]
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, str):
            return value[:500]
        return value
    return str(value)[:200]


def parse_usage(response):
    """Parse provider metadata without estimating or deriving categories."""
    metadata = response.get("usageMetadata") if isinstance(response, dict) else None
    present = isinstance(metadata, dict)
    values = {name: None for name in USAGE_FIELDS}
    parse_error = None
    traffic = None
    sanitized = None
    if present:
        sanitized = _safe_json(metadata)
        traffic = metadata.get("trafficType")
        if traffic is not None and not isinstance(traffic, str):
            parse_error = "malformed_usage_metadata"
            traffic = None
        for name in USAGE_FIELDS:
            if name not in metadata:
                continue
            value = metadata[name]
            if (isinstance(value, bool) or not isinstance(value, int)
                    or value < 0 or value > MAX_TOKEN_COUNT):
                parse_error = "malformed_usage_metadata"
                continue
            values[name] = value
    elif metadata is not None:
        parse_error = "malformed_usage_metadata"
        sanitized = _safe_json(metadata)
    return {
        **values,
        "traffic_type": traffic[:80] if traffic is not None else None,
        "usage_present": 1 if present else 0,
        "raw_usage_json": json.dumps(sanitized, ensure_ascii=False, sort_keys=True)
        if sanitized is not None else None,
        "parse_error": parse_error,
    }


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat() if epoch else None


def record_event(db_path, event):
    """Best-effort event write. Callers must never retry provider work on failure."""
    usage = event.get("usage") or parse_usage({})
    now = time.time()
    values = {
        "created_at": event.get("created_at") or datetime.now(timezone.utc).isoformat(),
        "request_started_at": event.get("request_started_at") or _iso(now),
        "request_finished_at": event.get("request_finished_at") or _iso(now),
        "latency_ms": int(max(0, event.get("latency_ms") or 0)),
        "request_id": event.get("request_id") or new_request_id(),
        "parent_operation_id": event.get("parent_operation_id") or new_operation_id(),
        "route": str(event.get("route") or event.get("purpose") or "unknown")[:80],
        "purpose": str(event.get("purpose") or "unknown")[:80],
        "feature": feature_for(event.get("feature") or event.get("purpose")),
        "model_requested": str(event.get("model_requested") or "")[:160] or None,
        "model_actual": str(event.get("model_actual") or "")[:160] or None,
        "key_index": event.get("key_index"),
        "key_fingerprint": str(event.get("key_fingerprint") or "")[:128] or None,
        "key_tier": key_tier(event.get("key_index"), event.get("key_tier")),
        "attempt_number": event.get("attempt_number"),
        "max_attempts": event.get("max_attempts"),
        "http_status": event.get("http_status"),
        "provider_status": str(event.get("provider_status") or "")[:120] or None,
        "success": 1 if event.get("success") else 0,
        "error_class": str(event.get("error_class") or usage.get("parse_error") or "")[:120] or None,
        "error_code": str(event.get("error_code") or "")[:120] or None,
        "finish_reason": str(event.get("finish_reason") or "")[:120] or None,
        "prompt_token_count": usage.get("promptTokenCount"),
        "candidates_token_count": usage.get("candidatesTokenCount"),
        "thoughts_token_count": usage.get("thoughtsTokenCount"),
        "cached_content_token_count": usage.get("cachedContentTokenCount"),
        "tool_use_prompt_token_count": usage.get("toolUsePromptTokenCount"),
        "total_token_count": usage.get("totalTokenCount"),
        "traffic_type": usage.get("traffic_type"),
        "raw_usage_json": usage.get("raw_usage_json"),
        "usage_present": usage.get("usage_present", 0),
        "response_schema_version": str(event.get("response_schema_version") or "")[:80] or None,
        "provider": "gemini",
        "metadata_version": TELEMETRY_SCHEMA_VERSION,
        "task_kind": str(event.get("task_kind") or "")[:40] or None,
        "paid_escalated": 1 if event.get("paid_escalated") else 0,
        "selected_reason": str(event.get("selected_reason") or "")[:120] or None,
        "shard_index": event.get("shard_index"),
        "shard_count": event.get("shard_count"),
        "grounding_requests": int(event.get("grounding_requests") or 0),
    }
    columns = list(values)
    placeholders = ",".join("?" for _ in columns)
    conn = sqlite3.connect(db_path, timeout=15)
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("INSERT INTO gemini_usage_events(%s) VALUES(%s)" %
                     (",".join(columns), placeholders), [values[c] for c in columns])
        event_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        # Cost accounting is deliberately best-effort and post-commit.  A
        # pricing bug or locked cost table can never affect provider results.
        try:
            import gemini_pricing
            gemini_pricing.price_event_best_effort(db_path, event_id)
        except Exception:
            pass
    finally:
        conn.close()


def period_bounds(period, now=None):
    now = now or datetime.now(timezone.utc)
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "7d":
        start = now - timedelta(days=7)
    elif period == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == "year":
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == "all":
        # Everything ever recorded.  An epoch floor keeps this a pure function
        # of `period` like the others — the report itself reports the real
        # first event, so "since day one" never has to be guessed here.
        start = datetime(1970, 1, 1, tzinfo=timezone.utc)
    else:
        raise ValueError("unknown period")
    # Reporting periods are UTC calendar periods.  The API exposes this
    # explicitly so a Persian UI never silently presents local-calendar data.
    return start.isoformat(), now.isoformat()


def size_report(db_path):
    """Read-only metadata/count report; never purges or vacuums."""
    paths = [db_path, db_path + "-wal", db_path + "-shm"]
    total_bytes = sum(os.path.getsize(path) for path in paths if os.path.exists(path))
    conn = sqlite3.connect(db_path, timeout=15)
    try:
        row = conn.execute(
            "SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM gemini_usage_events"
        ).fetchone()
        return {
            "db_bytes": total_bytes,
            "row_count": row[0],
            "oldest_event": row[1],
            "newest_event": row[2],
            "retention_days": 400,
            "timezone": "UTC",
        }
    finally:
        conn.close()


def report(db_path, period="today", now=None):
    start, end = period_bounds(period, now)
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        where = "created_at>=? AND created_at<?"
        total = conn.execute(
            "SELECT COUNT(*) n, SUM(success) ok, SUM(CASE WHEN success=0 THEN 1 ELSE 0 END) fail, "
            "SUM(usage_present) usage_n, AVG(latency_ms) avg_ms FROM gemini_usage_events WHERE " + where,
            (start, end)).fetchone()
        p95_row = conn.execute(
            "WITH ordered AS (SELECT latency_ms, ROW_NUMBER() OVER (ORDER BY latency_ms) rn, "
            "COUNT(*) OVER () n FROM gemini_usage_events WHERE " + where + " AND latency_ms IS NOT NULL) "
            "SELECT latency_ms FROM ordered WHERE rn >= CAST((n * 95 + 99) / 100 AS INTEGER) "
            "ORDER BY rn LIMIT 1", (start, end)).fetchone()
        total = dict(total)
        total["p95_ms"] = p95_row[0] if p95_row else None
        # How much real calendar the period actually covers.  "You spent $X"
        # only means something next to "over N days of actual use".
        span = conn.execute(
            "SELECT COUNT(DISTINCT substr(created_at,1,10)) active_days, "
            "MIN(created_at) first_event, MAX(created_at) last_event "
            "FROM gemini_usage_events WHERE " + where, (start, end)).fetchone()
        total["active_days"] = span["active_days"] or 0
        total["first_event"] = span["first_event"]
        total["last_event"] = span["last_event"]
        sums = conn.execute(
            "SELECT SUM(prompt_token_count) prompt, SUM(candidates_token_count) candidates, "
            "SUM(thoughts_token_count) thoughts, SUM(cached_content_token_count) cached, "
            "SUM(tool_use_prompt_token_count) tool, SUM(total_token_count) total "
            "FROM gemini_usage_events WHERE " + where, (start, end)).fetchone()
        tier = conn.execute(
            "SELECT key_tier, COUNT(*) requests, SUM(usage_present) usage_present_count, "
            "SUM(total_token_count) total_tokens, "
            "SUM(CASE WHEN total_token_count IS NULL THEN 1 ELSE 0 END) unknown_token_rows "
            "FROM gemini_usage_events WHERE " + where + " GROUP BY key_tier", (start, end)).fetchall()
        by_model = conn.execute(
            "SELECT model_requested model, COUNT(*) requests, SUM(success) success, "
            "SUM(usage_present) usage_present_count, SUM(total_token_count) total_tokens, "
            "SUM(CASE WHEN total_token_count IS NULL THEN 1 ELSE 0 END) unknown_token_rows "
            "FROM gemini_usage_events WHERE " + where +
            " GROUP BY model_requested ORDER BY requests DESC LIMIT 20", (start, end)).fetchall()
        by_key = conn.execute(
            "SELECT key_index, key_tier, COUNT(*) requests, SUM(usage_present) usage_present_count, "
            "SUM(total_token_count) total_tokens, "
            "SUM(CASE WHEN total_token_count IS NULL THEN 1 ELSE 0 END) unknown_token_rows "
            "FROM gemini_usage_events WHERE " + where + " GROUP BY key_index,key_tier ORDER BY requests DESC LIMIT 20",
            (start, end)).fetchall()
        by_route = conn.execute(
            "SELECT route, feature, COUNT(*) requests, SUM(usage_present) usage_present_count, "
            "SUM(total_token_count) total_tokens, "
            "SUM(CASE WHEN total_token_count IS NULL THEN 1 ELSE 0 END) unknown_token_rows "
            "FROM gemini_usage_events WHERE " + where + " GROUP BY route,feature ORDER BY requests DESC LIMIT 20",
            (start, end)).fetchall()
        errors = conn.execute(
            "SELECT COALESCE(error_class,'unknown') error_class, COUNT(*) n FROM gemini_usage_events "
            "WHERE " + where + " AND success=0 GROUP BY error_class ORDER BY n DESC LIMIT 10", (start, end)).fetchall()
        # Capability routing: what kind of work ran, and how often the single
        # prepaid project actually had to be used.
        try:
            by_task = conn.execute(
                "SELECT COALESCE(task_kind,'unclassified') task_kind, key_tier, "
                "COUNT(*) requests, SUM(total_token_count) total_tokens, "
                "SUM(paid_escalated) escalations FROM gemini_usage_events "
                "WHERE " + where + " GROUP BY task_kind,key_tier "
                "ORDER BY requests DESC LIMIT 20", (start, end)).fetchall()
            escalations = conn.execute(
                "SELECT COUNT(*) FROM gemini_usage_events WHERE " + where +
                " AND paid_escalated=1", (start, end)).fetchone()[0]
        except sqlite3.OperationalError:
            by_task, escalations = [], 0
        token_data = dict(sums)
        token_data["known_total_rows"] = conn.execute(
            "SELECT COUNT(total_token_count) FROM gemini_usage_events WHERE " + where,
            (start, end)).fetchone()[0]
        token_data["unknown_total_rows"] = total["n"] - token_data["known_total_rows"]
        try:
            import gemini_pricing
            costs = gemini_pricing.cost_report(db_path, period, now)
        except Exception:
            costs = {"pricing_version": None, "summary": None, "error": "cost_report_unavailable"}
        return {"period": period, "timezone": "UTC", "start": start, "end": end,
                "summary": total, "tokens": token_data, "costs": costs,
                "storage": size_report(db_path), "tiers": [dict(r) for r in tier],
                "models": [dict(r) for r in by_model], "keys": [dict(r) for r in by_key],
                "routes": [dict(r) for r in by_route], "errors": [dict(r) for r in errors],
                "tasks": [dict(r) for r in by_task], "paid_escalations": escalations}
    finally:
        conn.close()
