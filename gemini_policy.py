"""Fail-closed Gemini policy enforcement and safe admin reporting.

This module never calls Gemini and never stores secrets.  Provider reservations
are made immediately before network I/O and cover every applicable quota scope.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

PAID_TARGET_MICRO_USD = 10_000_000
# Per-operation attempt caps.  These must be at least (routed models + 1):
# the router walks the purpose's model ladder in strict priority order, and a
# cap smaller than the ladder means the operation dies of "attempt budget
# reached" before the lower-priority models get a turn.  That is exactly what
# broke comment writing on 2026-08-04 — `comment` routes to three models, the
# top two were failing (timeout / 503 high-demand), and the cap of 3 was
# consumed by those failures while the healthy third model was answering 200.
# A failed attempt bills nothing, so the cap's job is to bound runaway retry
# load, not to cut failover short.
# `admin` is the deliberate exception: it is a single "Reply with OK" probe
# against ONE named model and key (the key-tester), never a ladder walk, so one
# attempt is the correct cap. Every other purpose here walks a route of 2-3
# models and must be able to reach the end of it.
DEFAULT_BUDGETS = {
    "qa": 12, "comment": 8, "translate": 7, "voice": 7,
    # Every budget must stay at least (models on the ladder + 1). Three models
    # joined the ladders on 2026-09-04 — the two quickest Flash models at the
    # front and gemini-3-flash-preview as depth — so ladders that were exactly
    # at their old limit (relations at 3 for 4 models) would have run out of
    # attempts before they ran out of models. Refunded attempts mean these
    # bound retry LOAD, not cost.
    "transcribe": 8, "relations": 7, "files": 3, "weekly": 7,
    # «طبیعی‌سازی» spends several requests per delivery by design (rewrite,
    # review, and a repair when the guard rejects a version), so a budget of 2
    # would abandon a long text half-rewritten.
    "natural": 8,
    "giveaway": 8, "variant": 5, "music_identify": 5,
    # «خلاصهٔ گیواوی»: three models on its ladder, plus one.
    "giveaway_brief": 4,
    # «عیار AI» walks a ONE-model ladder, so its budget bounds keys tried on
    # that model rather than a walk across models. Four is every free project
    # plus one, which is what «the model is busy right now» costs before the
    # screen says so.
    "gold": 4,
    # «چک رسید عیار» runs in the background and simply retries a busy model
    # later (then hands the receipt to Mohsen), so it walks a normal ladder.
    "ayar_receipt": 6,
    "admin": 1, "unknown": 3,
}
SCOPE_ORDER = ("global", "key", "key_model", "route", "feature")
_MAINTENANCE_GATE = threading.Lock()
_MAINTENANCE_NEXT_MONOTONIC = {}


class PolicyError(RuntimeError):
    def __init__(self, code, message, **meta):
        self.code = code
        self.meta = {k: v for k, v in meta.items() if v is not None}
        super().__init__(message)


class PolicyStorageError(PolicyError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def canonical_timestamp(value, field="timestamp"):
    """Parse explicit-zone RFC3339 and return canonical UTC text."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s must be an RFC3339 timestamp with timezone" % field)
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid %s" % field) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("%s must include timezone" % field)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _policy_model(value):
    if value is None:
        return None
    model = str(value).strip().lower()
    return model or None


def _norm(value, default="unknown"):
    value = str(value or "").strip().lower()
    return value or default


def _conn(path, readonly=False):
    if readonly:
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=15)
    else:
        c = sqlite3.connect(path, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=15000")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def _natural_key(scope_type, scope_key, model, route, feature, effective_from):
    return "|".join(str(x or "") for x in
                     (scope_type, scope_key, model, route, feature, effective_from))


def _add_column(c, table, column, definition):
    names = {r[1] for r in c.execute("PRAGMA table_info(%s)" % table)}
    if column not in names:
        c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, definition))


def _policy_key(row):
    return _natural_key(row["scope_type"], row["scope_key"], row["model"],
                        row["route"], row["feature"], row["effective_from"])


def ensure_schema(db_path):
    """Atomic/idempotent migration and deterministic system-default seeding."""
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_policy_migrations(
            name TEXT PRIMARY KEY, version INTEGER NOT NULL, applied_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_limit_policies(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope_type TEXT NOT NULL CHECK(scope_type IN ('global','key','key_model','route','feature')),
            scope_key TEXT NOT NULL, model TEXT, route TEXT, feature TEXT,
            rpm_limit INTEGER, rpd_limit INTEGER, max_attempts_per_operation INTEGER,
            enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
            enforcement_mode TEXT NOT NULL DEFAULT 'enforce' CHECK(enforcement_mode IN ('enforce','observe_only')),
            effective_from TEXT NOT NULL, effective_to TEXT, source TEXT NOT NULL,
            notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            CHECK(rpm_limit IS NULL OR rpm_limit >= 0), CHECK(rpd_limit IS NULL OR rpd_limit >= 0),
            CHECK(max_attempts_per_operation IS NULL OR max_attempts_per_operation > 0))""")
        _add_column(c, "gemini_limit_policies", "policy_key", "TEXT")
        # Only identical system defaults are safe to collapse.  Administrator
        # history is untouched; effective dates are normalized for this one
        # immutable default so repeated startup cannot create a new natural key.
        c.execute("""DELETE FROM gemini_limit_policies WHERE source='system-default' AND id NOT IN
            (SELECT MIN(id) FROM gemini_limit_policies WHERE source='system-default'
             GROUP BY scope_type,scope_key,COALESCE(model,''),COALESCE(route,''),COALESCE(feature,''),
                      COALESCE(rpm_limit,-1),COALESCE(rpd_limit,-1),COALESCE(max_attempts_per_operation,-1),
                      enforcement_mode)""")
        c.execute("UPDATE gemini_limit_policies SET effective_from='1970-01-01T00:00:00+00:00' WHERE source='system-default'")
        c.execute("""UPDATE gemini_limit_policies SET policy_key=scope_type||'|'||scope_key||'|'||
            COALESCE(model,'')||'|'||COALESCE(route,'')||'|'||COALESCE(feature,'')||'|'||effective_from
            WHERE policy_key IS NULL OR policy_key=''""")
        # Preserve any pre-existing administrator history that happened to
        # share a nullable-field natural key; only the canonical system row
        # uses the strict key below.
        c.execute("""UPDATE gemini_limit_policies SET policy_key=policy_key||'|history:'||id
            WHERE source<>'system-default' AND id IN
            (SELECT p.id FROM gemini_limit_policies p JOIN gemini_limit_policies q
             ON p.policy_key=q.policy_key AND p.id<>q.id WHERE p.source<>'system-default')""")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gemini_policy_natural "
                  "ON gemini_limit_policies(policy_key)")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_quota_counters(
            id INTEGER PRIMARY KEY AUTOINCREMENT, bucket_type TEXT NOT NULL, bucket_key TEXT NOT NULL,
            window_start TEXT NOT NULL, request_count INTEGER NOT NULL DEFAULT 0 CHECK(request_count>=0),
            reserved_count INTEGER NOT NULL DEFAULT 0 CHECK(reserved_count>=0),
            success_count INTEGER NOT NULL DEFAULT 0 CHECK(success_count>=0),
            failure_count INTEGER NOT NULL DEFAULT 0 CHECK(failure_count>=0), updated_at TEXT NOT NULL,
            UNIQUE(bucket_type,bucket_key,window_start))""")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_policy_reservations(
            id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, purpose TEXT NOT NULL DEFAULT 'unknown', model TEXT NOT NULL, key_index INTEGER NOT NULL,
            route TEXT NOT NULL, feature TEXT NOT NULL, bucket_refs_json TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','success','failure','released')),
            created_at TEXT NOT NULL, finished_at TEXT)""")
        _add_column(c, "gemini_policy_reservations", "purpose", "TEXT NOT NULL DEFAULT 'unknown'")
        _add_column(c, "gemini_policy_reservations", "key_tier", "TEXT NOT NULL DEFAULT 'unknown'")
        _add_column(c, "gemini_policy_reservations", "escalated", "INTEGER NOT NULL DEFAULT 0")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_policy_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, event_type TEXT NOT NULL,
            code TEXT NOT NULL, operation_id TEXT, model TEXT, key_index INTEGER, route TEXT, feature TEXT,
            details_json TEXT NOT NULL DEFAULT '{}')""")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_operation_budgets(
            purpose TEXT PRIMARY KEY, max_attempts INTEGER NOT NULL CHECK(max_attempts>0),
            enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN(0,1)), source TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_operation_counters(
            operation_id TEXT PRIMARY KEY, purpose TEXT NOT NULL, max_attempts INTEGER NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count>=0), updated_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_paid_budget_policy(
            id INTEGER PRIMARY KEY CHECK(id=1), annual_target_micro_usd INTEGER NOT NULL CHECK(annual_target_micro_usd>=0),
            daily_warning_micro_usd INTEGER, monthly_warning_micro_usd INTEGER, hard_stop_micro_usd INTEGER,
            mode TEXT NOT NULL CHECK(mode IN('enabled','observe_only','disabled')),
            allowed_paid_routes_json TEXT NOT NULL, kill_switch INTEGER NOT NULL DEFAULT 0 CHECK(kill_switch IN(0,1)),
            actor TEXT, reason TEXT, updated_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_policy_change_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, actor TEXT NOT NULL,
            action TEXT NOT NULL, policy_id INTEGER, natural_key TEXT, before_json TEXT NOT NULL,
            after_json TEXT NOT NULL, reason TEXT, request_source TEXT NOT NULL DEFAULT 'unknown',
            success INTEGER NOT NULL CHECK(success IN(0,1)), error_code TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS gemini_policy_maintenance_state(
            id INTEGER PRIMARY KEY CHECK(id=1), last_run_at TEXT, lease_until TEXT)""")
        c.execute("INSERT OR IGNORE INTO gemini_policy_maintenance_state(id) VALUES(1)")
        c.execute("""CREATE TRIGGER IF NOT EXISTS gemini_policy_change_log_no_update
            BEFORE UPDATE ON gemini_policy_change_log BEGIN
            SELECT RAISE(ABORT, 'gemini policy change log is append-only'); END""")
        c.execute("""CREATE TRIGGER IF NOT EXISTS gemini_policy_change_log_no_delete
            BEFORE DELETE ON gemini_policy_change_log BEGIN
            SELECT RAISE(ABORT, 'gemini policy change log is append-only'); END""")
        _add_column(c, "gemini_paid_budget_policy", "state", "TEXT")
        c.execute("UPDATE gemini_paid_budget_policy SET state=mode WHERE state IS NULL OR state=''" )
        # Escalation is a second, narrower door to the prepaid project.  The
        # ordinary allowlist stays restrictive; a paid reservation is also
        # accepted when the router proves it already exhausted every free
        # option for that request.  Keeping the two paths separate means
        # opening escalation never silently widens routine paid access.
        _add_column(c, "gemini_paid_budget_policy", "escalation_enabled",
                    "INTEGER NOT NULL DEFAULT 1")
        _add_column(c, "gemini_paid_budget_policy", "escalation_routes_json",
                    "TEXT NOT NULL DEFAULT '[\"*\"]'")
        indexes = {
            "idx_gemini_policy_scope": "gemini_limit_policies(scope_type,scope_key,enabled)",
            "idx_gemini_policy_effective": "gemini_limit_policies(effective_from,effective_to)",
            "idx_gemini_quota_bucket": "gemini_quota_counters(bucket_type,bucket_key,window_start)",
            "idx_gemini_quota_window": "gemini_quota_counters(bucket_type,window_start,reserved_count)",
            "idx_gemini_policy_reservation_op": "gemini_policy_reservations(operation_id,created_at)",
            "idx_gemini_policy_reservation_terminal": "gemini_policy_reservations(state,finished_at)",
            "idx_gemini_policy_events_time": "gemini_policy_events(created_at,event_type,code)",
            "idx_gemini_operation_counter_updated": "gemini_operation_counters(updated_at)",
            "idx_gemini_policy_change_time": "gemini_policy_change_log(created_at,action,success)",
        }
        for name, expr in indexes.items():
            c.execute("CREATE INDEX IF NOT EXISTS %s ON %s" % (name, expr))
        now = _now()
        c.execute("""INSERT OR IGNORE INTO gemini_paid_budget_policy
            (id,annual_target_micro_usd,daily_warning_micro_usd,monthly_warning_micro_usd,hard_stop_micro_usd,
             mode,state,allowed_paid_routes_json,kill_switch,actor,reason,updated_at)
            VALUES(1,10000000,NULL,NULL,NULL,'enabled','enabled','["admin"]',0,'system',?,?)""",
                  ("default: monetary hard stop remains disabled until coverage is ready", now))
        for purpose, attempts in DEFAULT_BUDGETS.items():
            c.execute("""INSERT OR IGNORE INTO gemini_operation_budgets
                (purpose,max_attempts,enabled,source,updated_at) VALUES(?,?,?,?,?)""",
                      (purpose, attempts, 1, "current-bounded-router-default", now))
            c.execute("""UPDATE gemini_operation_budgets SET max_attempts=?,updated_at=?
                WHERE purpose=? AND source='current-bounded-router-default'""", (attempts, now, purpose))
        default_effective = "1970-01-01T00:00:00+00:00"
        key = _natural_key("global", "*", None, None, None, default_effective)
        c.execute("""INSERT OR IGNORE INTO gemini_limit_policies
            (scope_type,scope_key,rpm_limit,rpd_limit,max_attempts_per_operation,enabled,enforcement_mode,
             effective_from,source,notes,created_at,updated_at,policy_key)
            VALUES('global','*',NULL,NULL,NULL,1,'enforce',?,'system-default',?, ?, ?, ?)""",
                  (default_effective, "Explicit policy rows override this; legacy model caps are also enforced.", now, now, key))
        c.execute("INSERT OR REPLACE INTO gemini_policy_migrations VALUES('policy-schema-v2',2,?)", (now,))
        c.execute("INSERT OR REPLACE INTO gemini_policy_migrations VALUES('policy-schema-v3',3,?)", (now,))
        c.execute("INSERT OR REPLACE INTO gemini_policy_migrations VALUES('policy-schema-v4',4,?)", (now,))
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
    run_maintenance(db_path, force=True)


def _safe_event(c, code, operation_id, model, key_index, route, feature, details=None):
    c.execute("""INSERT INTO gemini_policy_events
        (created_at,event_type,code,operation_id,model,key_index,route,feature,details_json)
        VALUES(?,?,?,?,?,?,?,?,?)""", (_now(), "local_policy", code, operation_id, model, key_index,
                                        route, feature, json.dumps(details or {}, sort_keys=True)[:2000]))


def _safe_text(value, limit=300):
    text = str(value or "")[:limit]
    text = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "[REDACTED_KEY]", text)
    text = re.sub(r"(?i)(api[_-]?key|authorization|token|secret)\s*[:=]\s*[^,;\s]+",
                  r"\1=[REDACTED]", text)
    return text


def _audit_json(value):
    blocked_keys = {"key", "api_key", "apikey", "authorization", "token",
                    "secret", "password", "prompt", "response", "content",
                    "headers", "private_memory"}
    def sanitize(item, depth=0):
        if depth > 4:
            return "[MAX_DEPTH]"
        if isinstance(item, dict):
            result = {}
            for k, v in list(item.items())[:40]:
                key = str(k)[:80]
                normalized = key.lower().replace("-", "_")
                result[key] = "[REDACTED]" if normalized in blocked_keys else sanitize(v, depth + 1)
            return result
        if isinstance(item, list):
            return [sanitize(v, depth + 1) for v in item[:40]]
        if item is None or isinstance(item, (bool, int, float)):
            return item
        return _safe_text(item, 300)
    result = json.dumps(sanitize(value or {}), sort_keys=True,
                        separators=(",", ":"), ensure_ascii=False)
    if len(result) <= 4000:
        return result
    return json.dumps({"truncated": True, "value_preview": result[:3600]},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _audit(c, actor, action, policy_id, natural_key, before, after, reason,
           request_source, success=True, error_code=None):
    c.execute("""INSERT INTO gemini_policy_change_log
        (created_at,actor,action,policy_id,natural_key,before_json,after_json,reason,request_source,success,error_code)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (_now(), _safe_text(actor, 120), _safe_text(action, 80), policy_id,
        _safe_text(natural_key, 300), _audit_json(before), _audit_json(after), _safe_text(reason, 300),
        _safe_text(request_source, 40), 1 if success else 0, _safe_text(error_code, 120)))


def record_change_failure(db_path, actor, action, reason, error_code, request_source="api", payload=None):
    """Best-effort safe audit for rejected authenticated admin changes."""
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        _audit(c, actor, action, None, None, {}, payload or {}, reason, request_source, False, error_code)
        c.commit()
    except Exception:
        try: c.rollback()
        except Exception: pass
    finally: c.close()


def _policy_interval_status(row, point):
    """Return active/expired/future/malformed without activating bad rows."""
    try:
        start = datetime.fromisoformat(canonical_timestamp(row["effective_from"], "effective_from"))
        end = (datetime.fromisoformat(canonical_timestamp(row["effective_to"], "effective_to"))
               if row["effective_to"] else None)
    except ValueError:
        end_text = row["effective_to"]
        try:
            end = datetime.fromisoformat(canonical_timestamp(end_text, "effective_to")) if end_text else None
        except ValueError:
            end = None
        if end is not None and end <= point:
            return "expired"
        return "malformed"
    if start > point:
        return "future"
    if end is not None and end <= point:
        return "expired"
    return "active"


def _active_rows(c, now):
    try:
        point = datetime.fromisoformat(canonical_timestamp(now, "policy time"))
    except ValueError:
        return []
    return [row for row in c.execute("SELECT * FROM gemini_limit_policies WHERE enabled=1 ORDER BY id").fetchall()
            if _policy_interval_status(row, point) == "active"]


def _enabled_policy_rows(c):
    return c.execute("SELECT * FROM gemini_limit_policies WHERE enabled=1 ORDER BY id").fetchall()


def _scope_matches(row, key_index, model, route, feature):
    scope = str(row["scope_type"] or "")
    key = str(row["scope_key"] or "")
    return ((scope == "global" and key == "*") or
            (scope == "key" and key == str(key_index)) or
            (scope == "key_model" and key in ("*", str(key_index)) and
             _policy_model(row["model"]) == model) or
            (scope == "route" and key == route) or
            (scope == "feature" and key == feature))


def _resolve(c, key_index, model, route, feature, now):
    model, route, feature = _norm(model), _norm(route), _norm(feature)
    point = datetime.fromisoformat(canonical_timestamp(now, "policy time"))
    for legacy_row in _enabled_policy_rows(c):
        status = _policy_interval_status(legacy_row, point)
        if status == "malformed":
            if _scope_matches(legacy_row, key_index, model, route, feature):
                raise PolicyError("malformed_policy_row", "malformed applicable policy is not safely classifiable",
                                  policy_id=legacy_row["id"])
            continue
        if status != "active":
            continue
        try:
            _validate_scope_fields(str(legacy_row["scope_type"]), str(legacy_row["scope_key"] or ""),
                                   legacy_row["model"], legacy_row["route"], legacy_row["feature"])
        except ValueError as exc:
            if _scope_matches(legacy_row, key_index, model, route, feature):
                raise PolicyError("malformed_policy_row", "malformed applicable policy is disabled from resolution",
                                  policy_id=legacy_row["id"]) from exc
            continue
    rows = []
    for row in _active_rows(c, now):
        s = row["scope_type"]
        try:
            _validate_scope_fields(s, str(row["scope_key"] or ""), row["model"],
                                   row["route"], row["feature"])
        except ValueError as exc:
            raise PolicyError("malformed_policy_row", "malformed policy is disabled from resolution",
                              policy_id=row["id"]) from exc
        match = ((s == "global" and row["scope_key"] == "*") or
                 (s == "key" and row["scope_key"] == str(key_index)) or
                 (s == "key_model" and row["scope_key"] in ("*", str(key_index)) and
                  (not row["model"] or row["model"] == model) and
                  (not row["route"] or row["route"] == route) and
                  (not row["feature"] or row["feature"] == feature)) or
                 (s == "route" and row["scope_key"] == route) or
                 (s == "feature" and row["scope_key"] == feature))
        if match:
            rows.append(row)
    # Legacy model caps are represented as an additional key_model scope.
    try:
        legacy = c.execute("SELECT daily_cap_per_key,minute_cap_per_key FROM gemini_models WHERE model=?", (model,)).fetchone()
    except sqlite3.Error:
        legacy = None
    if legacy and (legacy[0] is not None or legacy[1] is not None):
        rows.append({"id": 0, "scope_type": "key_model", "scope_key": str(key_index),
                     "model": model, "route": None, "feature": None,
                     "rpm_limit": legacy[1], "rpd_limit": legacy[0],
                     "max_attempts_per_operation": None, "enforcement_mode": "enforce", "source": "legacy-model-cap"})
    max_attempts = None
    mode = "enforce"
    for row in sorted(rows, key=lambda r: {"global": 0, "feature": 10, "route": 20, "key": 30, "key_model": 40}.get(r["scope_type"], 0), reverse=True):
        if max_attempts is None and row["max_attempts_per_operation"] is not None:
            max_attempts = int(row["max_attempts_per_operation"])
        if row["enforcement_mode"] == "observe_only":
            mode = "observe_only"
    return {"rows": rows, "max_attempts": max_attempts, "enforcement_mode": mode,
            "model": model, "route": route, "feature": feature}


def _route_set(row, column, default=()):
    """Parse one route allowlist column; malformed JSON is never guessed."""
    keys = row.keys()
    if column not in keys or row[column] is None:
        return {_norm(x) for x in default}
    try:
        routes = json.loads(row[column])
        if not isinstance(routes, list) or any(not isinstance(x, str) for x in routes):
            raise ValueError
    except Exception as exc:
        raise PolicyStorageError("paid_policy_invalid", "paid policy is invalid") from exc
    return {_norm(x) for x in routes}


def _paid_state(c):
    row = c.execute("SELECT * FROM gemini_paid_budget_policy WHERE id=1").fetchone()
    if not row:
        raise PolicyStorageError("paid_policy_missing", "paid policy is unavailable")
    state = row["state"] if "state" in row.keys() else row["mode"]
    if state not in ("enabled", "observe_only", "disabled"):
        raise PolicyStorageError("paid_policy_invalid", "paid policy is invalid")
    allowed = _route_set(row, "allowed_paid_routes_json")
    escalation = {
        "enabled": bool(row["escalation_enabled"])
        if "escalation_enabled" in row.keys() and row["escalation_enabled"] is not None
        else True,
        "routes": _route_set(row, "escalation_routes_json", ("*",)),
    }
    return row, allowed, state, escalation


def _paid_access(route, state, allowed, escalation, escalated):
    """Decide how (or whether) the prepaid project may serve this request.

    Returns (allowed, mode) where mode records which door was used, so the
    admin report can separate routine paid traffic from genuine last-resort
    escalation after every free project was exhausted.
    """
    if state == "disabled":
        return False, "paid_disabled"
    if route in allowed or "*" in allowed:
        return True, "allowlist"
    if not escalated:
        return False, "not_escalated"
    if not escalation["enabled"]:
        return False, "escalation_disabled"
    if route in escalation["routes"] or "*" in escalation["routes"]:
        return True, "escalation"
    return False, "route_not_escalatable"


def resolve_key_tier(key_index, key_tier=None):
    """Trust an explicit durable tier; fall back to the legacy index rule.

    Key 0 was historically the only prepaid project.  That positional rule
    breaks as soon as a key is removed and re-added at a new index, so the
    caller should always pass the stored tier when it has one.
    """
    tier = _norm(key_tier, "")
    if tier in ("paid", "free"):
        return tier
    try:
        return "paid" if int(key_index) == 0 else "free"
    except (TypeError, ValueError):
        return "unknown"


def _periods(now):
    dt = datetime.fromtimestamp(float(now), timezone.utc)
    return [("rpm", dt.replace(second=0, microsecond=0).isoformat()), ("rpd", dt.date().isoformat())]


def _counter(c, typ, key, window):
    c.execute("INSERT OR IGNORE INTO gemini_quota_counters(bucket_type,bucket_key,window_start,updated_at) VALUES(?,?,?,?)",
              (typ, key, window, _now()))
    return c.execute("SELECT * FROM gemini_quota_counters WHERE bucket_type=? AND bucket_key=? AND window_start=?",
                     (typ, key, window)).fetchone()


def _scope_bucket(row):
    s = row["scope_type"]
    if s == "global": return "global|*"
    if s == "key": return "key|%s" % row["scope_key"]
    if s == "key_model": return "key_model|%s|%s" % (row["scope_key"], row["model"] or "*")
    return "%s|%s" % (s, row["scope_key"])


def _record_rejection(db_path, code, operation_id, model, key_index, route,
                      feature, details=None):
    """Record one safe local decision after the reservation transaction rolls back."""
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        _safe_event(c, code, operation_id, model, key_index, route, feature, details)
        c.commit()
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
    finally:
        c.close()


def _bucket_rules(rows, periods):
    """Return deduplicated physical buckets or raise on conflicting legacy rows."""
    result = {}
    for typ, _window in periods:
        for row in rows:
            limit = row["rpm_limit"] if typ == "rpm" else row["rpd_limit"]
            if limit is None:
                continue
            key = (typ, _scope_bucket(row))
            rule = (int(limit), str(row["enforcement_mode"] or "enforce"),
                    str(row["scope_type"]), str(row["id"]))
            old = result.get(key)
            if old and old[:2] != rule[:2]:
                raise PolicyError("policy_bucket_conflict",
                                  "conflicting policies share a quota bucket",
                                  bucket="%s|%s" % key)
            result.setdefault(key, rule)
    return result


def reserve(db_path, operation_id, model, key_index, route, feature, attempt_number,
            now=None, purpose=None, key_tier=None, escalated=False):
    try:
        run_maintenance(db_path)
    except Exception:
        # Maintenance is opportunistic; policy reservation remains fail-closed
        # on its own storage and policy checks and never retries the provider.
        pass
    now_ts = time.time() if now is None else float(now)
    model, route, feature = _norm(model), _norm(route), _norm(feature)
    purpose = _norm(purpose, feature)
    operation_id = str(operation_id or uuid.uuid4())[:120]
    token = uuid.uuid4().hex
    try:
        numeric_key = int(key_index)
    except (TypeError, ValueError):
        numeric_key = None
    c = _conn(db_path)
    rejection = None
    try:
        c.execute("BEGIN IMMEDIATE")
        policy_now = datetime.fromtimestamp(now_ts, timezone.utc).isoformat()
        policy = _resolve(c, numeric_key if numeric_key is not None else key_index, model, route, feature, policy_now)
        paid, allowed, state, escalation = _paid_state(c)
        tier = resolve_key_tier(key_index, key_tier)
        escalated = bool(escalated)
        access_mode = "free_tier"
        if tier == "paid":
            permitted, access_mode = _paid_access(route, state, allowed,
                                                  escalation, escalated)
            if not permitted:
                rejection = ("paid_key_route_denied",
                             {"mode": state, "allowlist_enforced": True,
                              "denied_because": access_mode,
                              "escalated": escalated})
                raise PolicyError("paid_key_route_denied",
                                  "paid key is not allowed for this route",
                                  route=route)
        budget = c.execute("SELECT max_attempts,enabled FROM gemini_operation_budgets WHERE purpose=?", (purpose,)).fetchone()
        max_attempts = policy["max_attempts"] or (int(budget["max_attempts"]) if budget and budget["enabled"] else DEFAULT_BUDGETS.get(purpose, DEFAULT_BUDGETS["unknown"]))
        op = c.execute("SELECT * FROM gemini_operation_counters WHERE operation_id=?", (operation_id,)).fetchone()
        current_attempts = int(op["attempt_count"]) if op else 0
        if op and str(op["purpose"]) != purpose:
            raise PolicyError("operation_purpose_conflict", "operation purpose cannot change")
        if op and int(op["max_attempts"]) != int(max_attempts):
            max_attempts = min(int(op["max_attempts"]), int(max_attempts))
        if current_attempts >= max_attempts:
            rejection = ("operation_attempt_budget_exceeded", {"max": max_attempts, "purpose": purpose})
            raise PolicyError("operation_attempt_budget_exceeded", "operation attempt budget reached", route=route)
        periods = _periods(now_ts)
        rules = _bucket_rules(policy["rows"], periods)
        refs = []
        observed = []
        blocked = None
        for (typ, bkey), rule in rules.items():
            limit, mode, scope, _row_id = rule
            window = dict(periods)[typ]
            counter = c.execute("SELECT * FROM gemini_quota_counters WHERE bucket_type=? AND bucket_key=? AND window_start=?",
                                (typ, bkey, window)).fetchone()
            used = int(counter["request_count"]) if counter else 0
            if limit == 0 or used >= limit:
                event = ("%s_limit_exceeded" % typ, {"limit": limit, "used": used, "scope": scope})
                if mode == "observe_only":
                    observed.append(event)
                else:
                    blocked = event
                    break
            refs.append([typ, bkey, window])
        if blocked:
            rejection = blocked
            raise PolicyError(blocked[0], "Gemini local quota reached", route=route)
        # All validation is complete. Only now create/update counters and the
        # operation attempt in this same transaction.
        if not op:
            c.execute("INSERT INTO gemini_operation_counters(operation_id,purpose,max_attempts,attempt_count,updated_at) VALUES(?,?,?,?,?)",
                      (operation_id, purpose, max_attempts, 1, _now()))
        else:
            c.execute("UPDATE gemini_operation_counters SET max_attempts=?,attempt_count=attempt_count+1,updated_at=? WHERE operation_id=?",
                      (max_attempts, _now(), operation_id))
        for (typ, bkey), _rule in rules.items():
            window = dict(periods)[typ]
            _counter(c, typ, bkey, window)
            c.execute("UPDATE gemini_quota_counters SET request_count=request_count+1,reserved_count=reserved_count+1,updated_at=? WHERE bucket_type=? AND bucket_key=? AND window_start=?",
                      (_now(), typ, bkey, window))
        for code, details in observed:
            _safe_event(c, code, operation_id, model, key_index, route, feature, details)
        if access_mode == "escalation":
            # Every last-resort use of the prepaid project is recorded so the
            # admin screen can show exactly why money was spent.
            _safe_event(c, "paid_escalation_granted", operation_id, model,
                        key_index, route, feature, {"purpose": purpose})
        c.execute("INSERT INTO gemini_policy_reservations(id,operation_id,purpose,model,key_index,route,feature,bucket_refs_json,created_at,key_tier,escalated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (token, operation_id, purpose, model, numeric_key if numeric_key is not None else -1, route, feature, json.dumps(refs, separators=(",", ":")), _now(), tier, 1 if escalated else 0))
        c.commit()
        return token
    except PolicyError as exc:
        try: c.rollback()
        except Exception: pass
        code, details = rejection if rejection else (exc.code, exc.meta)
        _record_rejection(db_path, code, operation_id, model, key_index,
                          route, feature, details)
        raise
    except sqlite3.Error as exc:
        try: c.rollback()
        except Exception: pass
        _record_rejection(db_path, "policy_storage_failure", operation_id, model,
                          key_index, route, feature, {"error_class": type(exc).__name__})
        raise PolicyStorageError("policy_storage_failure", "Gemini policy storage unavailable", error_class=type(exc).__name__)
    finally:
        c.close()


def _finish(db_path, token, success, release=False, refund_attempt=False):
    """Close a reservation.

    Three dispositions, because "did the provider do work" and "did the
    provider do BILLABLE work" are different questions:

      * ``release``        — the call never reached the provider (local quota,
        429/403/...).  Refund the quota counters AND the operation attempt.
      * ``refund_attempt`` — the call reached the provider but it returned no
        answer and billed nothing (503 "high demand", a read timeout).  The
        request still counts against Google's RPM/RPD, so the quota counters
        stay; only the operation's attempt budget is refunded, because that
        budget exists to bound cost, not to cut failover short.
      * neither            — a real, repeatable failure (400) or a success.
    """
    if not token: return
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM gemini_policy_reservations WHERE id=? AND state='reserved'", (token,)).fetchone()
        if not row:
            c.rollback(); return
        for typ, key, window in json.loads(row["bucket_refs_json"]):
            if release:
                c.execute("UPDATE gemini_quota_counters SET request_count=MAX(0,request_count-1),reserved_count=MAX(0,reserved_count-1),updated_at=? WHERE bucket_type=? AND bucket_key=? AND window_start=?", (_now(),typ,key,window))
            else:
                c.execute("UPDATE gemini_quota_counters SET reserved_count=MAX(0,reserved_count-1),success_count=success_count+?,failure_count=failure_count+?,updated_at=? WHERE bucket_type=? AND bucket_key=? AND window_start=?", (1 if success else 0,0 if success else 1,_now(),typ,key,window))
        if release or refund_attempt:
            c.execute("UPDATE gemini_operation_counters SET attempt_count=MAX(0,attempt_count-1),updated_at=? WHERE operation_id=?", (_now(),row["operation_id"]))
        c.execute("UPDATE gemini_policy_reservations SET state=?,finished_at=? WHERE id=?", ("released" if release else ("success" if success else "failure"),_now(),token))
        c.commit()
    except Exception as exc:
        try: c.rollback()
        except Exception: pass
        try:
            c.execute("BEGIN IMMEDIATE"); _safe_event(c,"policy_finish_storage_failure",None,None,None,None,None,{"error_class":type(exc).__name__}); c.commit()
        except Exception: pass
    finally: c.close()


def finish(db_path, token, success, refund_attempt=False):
    _finish(db_path, token, success, False, refund_attempt)
def release(db_path, token): _finish(db_path, token, False, True)


def reconcile_stale(db_path, timeout_seconds=300, now=None):
    cutoff = datetime.fromtimestamp((time.time() if now is None else float(now))-timeout_seconds, timezone.utc).isoformat()
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute("SELECT * FROM gemini_policy_reservations WHERE state='reserved' AND created_at<? LIMIT 100", (cutoff,)).fetchall()
        for row in rows:
            for typ,key,window in json.loads(row["bucket_refs_json"]):
                c.execute("UPDATE gemini_quota_counters SET reserved_count=MAX(0,reserved_count-1),failure_count=failure_count+1,updated_at=? WHERE bucket_type=? AND bucket_key=? AND window_start=?", (_now(),typ,key,window))
            c.execute("UPDATE gemini_policy_reservations SET state='failure',finished_at=? WHERE id=?", (_now(),row["id"]))
            _safe_event(c,"stale_reservation_reconciled",row["operation_id"],row["model"],row["key_index"],row["route"],row["feature"],
                        {"outcome_unknown": True})
        c.commit(); return len(rows)
    except Exception:
        c.rollback(); return 0
    finally: c.close()


def reconcile_operation_counters(db_path, retention_days=400, limit=100):
    """Bounded retention: remove only old, inactive operation metadata."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute("""SELECT operation_id FROM gemini_operation_counters
            WHERE updated_at<? AND NOT EXISTS
            (SELECT 1 FROM gemini_policy_reservations r WHERE r.operation_id=gemini_operation_counters.operation_id AND r.state='reserved')
            LIMIT ?""", (cutoff, int(limit))).fetchall()
        for row in rows:
            c.execute("DELETE FROM gemini_operation_counters WHERE operation_id=?", (row[0],))
        c.commit()
        return len(rows)
    except Exception:
        c.rollback()
        return 0
    finally:
        c.close()


def reconcile_completed_reservations(db_path, retention_days=400, limit=100):
    """Bounded retention for terminal reservation metadata; never active rows."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute("""SELECT id FROM gemini_policy_reservations
            WHERE state IN ('success','failure','released') AND finished_at<?
            ORDER BY finished_at LIMIT ?""", (cutoff, int(limit))).fetchall()
        for row in rows:
            c.execute("DELETE FROM gemini_policy_reservations WHERE id=?", (row[0],))
        c.commit()
        return len(rows)
    except Exception:
        c.rollback()
        return 0
    finally:
        c.close()


def reconcile_quota_counters(db_path, rpm_days=30, rpd_days=400, limit=100, now=None):
    """Bounded counter retention; active reservations and current windows survive."""
    point = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(float(now), timezone.utc)
    cutoffs = {"rpm": point - timedelta(days=rpm_days), "rpd": point - timedelta(days=rpd_days)}
    c = _conn(db_path)
    deleted = {"rpm": 0, "rpd": 0}
    try:
        c.execute("BEGIN IMMEDIATE")
        reserved_refs = set()
        for row in c.execute("SELECT bucket_refs_json FROM gemini_policy_reservations WHERE state='reserved'").fetchall():
            try:
                reserved_refs.update(tuple(x) for x in json.loads(row[0]))
            except Exception:
                continue
        rows = c.execute("""SELECT bucket_type,bucket_key,window_start FROM gemini_quota_counters
            WHERE reserved_count=0 ORDER BY window_start LIMIT ?""", (int(limit) * 4,)).fetchall()
        for row in rows:
            typ, key, window = row
            if typ not in cutoffs or (typ, key, window) in reserved_refs:
                continue
            try:
                stamp = datetime.fromisoformat(window if "T" in window else window + "T00:00:00+00:00")
            except ValueError:
                continue
            if stamp >= cutoffs[typ] or deleted[typ] >= int(limit):
                continue
            c.execute("DELETE FROM gemini_quota_counters WHERE bucket_type=? AND bucket_key=? AND window_start=? AND reserved_count=0",
                      (typ, key, window))
            deleted[typ] += c.rowcount
        c.commit()
        return deleted
    except Exception:
        c.rollback()
        return deleted
    finally:
        c.close()


def reconcile_policy_events(db_path, retention_days=400, limit=100):
    """Bounded retention for local operational events; change history is untouched."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        rows = c.execute("SELECT id FROM gemini_policy_events WHERE created_at<? ORDER BY created_at LIMIT ?",
                         (cutoff, int(limit))).fetchall()
        for row in rows:
            c.execute("DELETE FROM gemini_policy_events WHERE id=?", (row[0],))
        c.commit()
        return len(rows)
    except Exception:
        c.rollback()
        return 0
    finally:
        c.close()


def run_maintenance(db_path, force=False, now=None):
    """Acquire an hourly lease and run bounded local policy maintenance."""
    # Avoid opening a SQLite write transaction on every provider request.  The
    # database lease remains the cross-process authority; this is only a cheap
    # in-process throttle and never changes fail-closed policy resolution.
    gate_now = time.monotonic()
    lock_acquired = _MAINTENANCE_GATE.acquire(blocking=bool(force))
    if not lock_acquired:
        return {"acquired": False, "fast_path": True}
    try:
        if not force and gate_now < _MAINTENANCE_NEXT_MONOTONIC.get(db_path, 0.0):
            return {"acquired": False, "fast_path": True}
        point = (datetime.now(timezone.utc) if now is None else
                 datetime.fromtimestamp(float(now), timezone.utc))
        point_text = point.isoformat()
        lease_until = (point + timedelta(minutes=5)).isoformat()
        c = None
        acquired = False
        try:
            c = _conn(db_path)
            c.execute("BEGIN IMMEDIATE")
            state = c.execute("SELECT last_run_at,lease_until FROM gemini_policy_maintenance_state WHERE id=1").fetchone()
            active_lease = False
            if state and state[1]:
                try: active_lease = datetime.fromisoformat(state[1]) > point
                except ValueError: active_lease = True
            recent = False
            if state and state[0]:
                try: recent = datetime.fromisoformat(state[0]) + timedelta(hours=1) > point
                except ValueError: recent = False
            if active_lease or (recent and not force):
                c.rollback()
                _MAINTENANCE_NEXT_MONOTONIC[db_path] = time.monotonic() + 300.0
                return {"acquired": False}
            c.execute("UPDATE gemini_policy_maintenance_state SET lease_until=? WHERE id=1", (lease_until,))
            c.commit(); acquired = True
        except Exception:
            try:
                if c is not None: c.rollback()
            except Exception: pass
            _MAINTENANCE_NEXT_MONOTONIC[db_path] = time.monotonic() + 60.0
            return {"acquired": False, "error": True}
        finally:
            if c is not None: c.close()
        if not acquired:
            return {"acquired": False}
        result = {"acquired": True}
        try:
            result["stale_reservations"] = reconcile_stale(db_path)
            result["operation_counters"] = reconcile_operation_counters(db_path)
            result["completed_reservations"] = reconcile_completed_reservations(db_path)
            result["quota_counters"] = reconcile_quota_counters(db_path)
            result["policy_events"] = reconcile_policy_events(db_path)
        finally:
            c = None
            try:
                c = _conn(db_path)
                c.execute("BEGIN IMMEDIATE")
                c.execute("UPDATE gemini_policy_maintenance_state SET last_run_at=?,lease_until=NULL WHERE id=1", (point_text,))
                c.commit()
            except Exception:
                try:
                    if c is not None: c.rollback()
                except Exception: pass
            finally:
                if c is not None: c.close()
            _MAINTENANCE_NEXT_MONOTONIC[db_path] = time.monotonic() + 3600.0
        return result
    finally:
        if lock_acquired:
            _MAINTENANCE_GATE.release()


def _active_pricing_version(c):
    try:
        rows = c.execute("SELECT DISTINCT pricing_version FROM gemini_price_catalog WHERE active=1 ORDER BY pricing_version").fetchall()
    except sqlite3.Error:
        return None
    return rows[0][0] if len(rows) == 1 else None


def _catalog_matches_model(c, version, model):
    if not version or not model:
        return False
    try:
        import gemini_pricing
        row, _reason = gemini_pricing.match_catalog(c, {
            "model_actual": model, "model_requested": None,
            "traffic_type": "standard", "prompt_token_count": 0,
            "created_at": _now()}, version)
        return row is not None
    except Exception:
        return False


def readiness(db_path, window_days=30):
    c = _conn(db_path, readonly=True); reasons=[]
    try:
        since=(datetime.now(timezone.utc)-timedelta(days=window_days)).isoformat()
        try:
            version = _active_pricing_version(c)
        except sqlite3.Error:
            version = None
        if not version:
            try:
                active_versions = [r[0] for r in c.execute("SELECT DISTINCT pricing_version FROM gemini_price_catalog WHERE active=1").fetchall()]
            except sqlite3.Error:
                active_versions = []
            reasons.append("no_unambiguous_active_pricing_version" if active_versions else "no_active_pricing_version")
        try:
            paid = c.execute("SELECT COUNT(*) FROM gemini_usage_events WHERE key_tier='paid' AND created_at>=?",(since,)).fetchone()[0]
            recent_models = {r[0] for r in c.execute("SELECT DISTINCT COALESCE(model_actual,model_requested) FROM gemini_usage_events WHERE created_at>=?",(since,)).fetchall() if r[0]}
        except sqlite3.Error:
            return {"ready": False, "reasons": ["usage_telemetry_unavailable"], "window_days": window_days,
                    "pricing_version": version, "paid_events": 0, "priced_paid_events": 0,
                    "coverage_source": "recent_events_and_active_router"}
        router_models = set()
        try:
            route_cols = {r[1] for r in c.execute("PRAGMA table_info(gemini_routes)")}
            active_clause = " AND enabled=1" if "enabled" in route_cols else ""
            router_models = {r[0] for r in c.execute("SELECT DISTINCT model FROM gemini_routes WHERE model IS NOT NULL" + active_clause).fetchall()}
        except sqlite3.Error:
            pass
        active_models = recent_models | router_models
        if not paid:
            reasons.append("no_recent_paid_traffic")
        coverage = {"total": paid, "fully_priced": 0, "partial": 0,
                    "unpriced": 0, "missing_current_version": 0,
                    "duplicate_current_version": 0}
        if paid and version:
            paid_rows = c.execute("SELECT id FROM gemini_usage_events WHERE key_tier='paid' AND created_at>=?", (since,)).fetchall()
            for event in paid_rows:
                costs = c.execute("SELECT pricing_status FROM gemini_usage_costs WHERE usage_event_id=? AND pricing_version=?",
                                  (event[0], version)).fetchall()
                if not costs:
                    coverage["missing_current_version"] += 1
                elif len(costs) > 1:
                    coverage["duplicate_current_version"] += 1
                elif costs[0][0] == "priced":
                    coverage["fully_priced"] += 1
                elif costs[0][0] == "partial":
                    coverage["partial"] += 1
                else:
                    coverage["unpriced"] += 1
            if coverage["fully_priced"] != paid:
                reasons.append("paid_traffic_has_incomplete_pricing")
            if coverage["missing_current_version"]:
                reasons.append("paid_events_missing_current_cost")
            if coverage["duplicate_current_version"]:
                reasons.append("duplicate_current_cost_rows")
        metadata_count = c.execute("""SELECT COUNT(*) FROM gemini_usage_events
            WHERE key_tier='paid' AND created_at>=? AND usage_present=1""", (since,)).fetchone()[0]
        metadata_coverage = (metadata_count / paid) if paid else 0
        if paid and metadata_coverage < 1.0:
            reasons.append("paid_metadata_coverage_below_100_percent")
        for model in sorted(active_models):
            if not _catalog_matches_model(c, version, model):
                reasons.append("active_model_unpriced:%s" % model)
        if active_models:
            placeholders = ",".join("?" for _ in active_models)
            missing_metadata = c.execute("""SELECT COUNT(*) FROM gemini_usage_events
                WHERE created_at>=? AND COALESCE(model_actual,model_requested) IN (""" + placeholders + ") AND usage_present=0", (since, *sorted(active_models))).fetchone()[0]
            if missing_metadata: reasons.append("active_model_metadata_incomplete")
        if not paid:
            metadata_coverage = 0
        if coverage["total"] != sum(coverage[k] for k in ("fully_priced", "partial", "unpriced", "missing_current_version", "duplicate_current_version")):
            reasons.append("coverage_classification_invariant_failed")
        return {"ready":not reasons,"reasons":sorted(set(reasons)),"window_days":window_days,"pricing_version":version,
                "paid_events":paid,"priced_paid_events":coverage["fully_priced"],
                "partial_paid_events":coverage["partial"],"unpriced_paid_events":coverage["unpriced"],
                "missing_current_version_rows":coverage["missing_current_version"],
                "duplicate_current_version_rows":coverage["duplicate_current_version"],
                "coverage":coverage,
                "paid_metadata_coverage":metadata_coverage,"active_models":sorted(active_models),
                "coverage_source":"recent_events_and_active_router"}
    finally: c.close()


def _current_cost_cte():
    return """WITH current_cost AS (
        SELECT c.* FROM gemini_usage_costs c
        JOIN (SELECT usage_event_id,MAX(id) id FROM gemini_usage_costs
              WHERE pricing_version=? GROUP BY usage_event_id) one ON one.id=c.id
    )"""


def _money_summary(c, start, end, version):
    if not version:
        return {"n": 0, "equivalent_cost_micro_usd": None, "actual_paid_estimated_micro_usd": None,
                "free_savings_micro_usd": None, "priced": 0, "partial": 0, "unpriced": 0,
                "unknown_cost_rows": 0}
    row = c.execute(_current_cost_cte() + """ SELECT COUNT(e.id) n,
        SUM(c.equivalent_cost_micro_usd) equivalent_cost_micro_usd,
        SUM(c.actual_paid_estimated_micro_usd) actual_paid_estimated_micro_usd,
        SUM(c.free_savings_micro_usd) free_savings_micro_usd,
        SUM(CASE WHEN c.pricing_status='priced' THEN 1 ELSE 0 END) priced,
        SUM(CASE WHEN c.pricing_status='partial' THEN 1 ELSE 0 END) partial,
        SUM(CASE WHEN c.id IS NULL OR c.pricing_status='unpriced' THEN 1 ELSE 0 END) unpriced,
        SUM(CASE WHEN c.id IS NULL OR c.equivalent_cost_micro_usd IS NULL THEN 1 ELSE 0 END) unknown_cost_rows
        FROM gemini_usage_events e LEFT JOIN current_cost c ON c.usage_event_id=e.id
        WHERE e.created_at>=? AND e.created_at<?""", (version, start, end)).fetchone()
    return dict(row)


def report(db_path):
    c=_conn(db_path,readonly=True)
    try:
        rows=[dict(r) for r in c.execute("SELECT scope_type,scope_key,model,route,feature,rpm_limit,rpd_limit,max_attempts_per_operation,enabled,enforcement_mode,effective_from,source FROM gemini_limit_policies ORDER BY id").fetchall()]
        malformed=[]
        for row in rows:
            try:
                _validate_scope_fields(row["scope_type"], str(row["scope_key"] or ""), row["model"], row["route"], row["feature"])
            except ValueError as exc:
                malformed.append({"scope_type": row["scope_type"], "scope_key": row["scope_key"],
                                  "reason": str(exc)[:160]})
        counters=[dict(r) for r in c.execute("SELECT bucket_type,COUNT(*) buckets,SUM(request_count) requests,SUM(success_count) successes,SUM(failure_count) failures FROM gemini_quota_counters GROUP BY bucket_type").fetchall()]
        blocks=[dict(r) for r in c.execute("SELECT code,COUNT(*) count FROM gemini_policy_events WHERE created_at>=? GROUP BY code ORDER BY count DESC LIMIT 20",((datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),)).fetchall()]
        try:
            changes=[dict(r) for r in c.execute("""SELECT created_at,actor,action,policy_id,natural_key,reason,request_source,success,error_code
                FROM gemini_policy_change_log ORDER BY id DESC LIMIT 20""").fetchall()]
        except sqlite3.Error:
            changes=[]
        paid=c.execute("SELECT * FROM gemini_paid_budget_policy WHERE id=1").fetchone(); state=dict(paid) if paid else {}
        if state:
            state["state"]=state.get("state") or state.get("mode")
            state["allowed_paid_routes"]=json.loads(state.pop("allowed_paid_routes_json"))
            state.pop("kill_switch",None)
            try:
                state["escalation_routes"]=json.loads(state.pop("escalation_routes_json", None) or '["*"]')
            except (TypeError, ValueError):
                state["escalation_routes"]=[]
            state["escalation_enabled"]=bool(state.get("escalation_enabled", 1))
        try:
            paid_usage=[dict(r) for r in c.execute("""SELECT key_tier,escalated,COUNT(*) reservations,
                SUM(CASE WHEN state='success' THEN 1 ELSE 0 END) successes
                FROM gemini_policy_reservations GROUP BY key_tier,escalated""").fetchall()]
        except sqlite3.Error:
            paid_usage=[]
        version=_active_pricing_version(c)
        now=datetime.now(timezone.utc); year=now.replace(month=1,day=1,hour=0,minute=0,second=0,microsecond=0).isoformat()
        money=_money_summary(c,year,now.isoformat(),version); actual=money.get("actual_paid_estimated_micro_usd")
        target=(paid["annual_target_micro_usd"] if paid else PAID_TARGET_MICRO_USD)
        percent=(Decimal(actual*100) / Decimal(target)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if actual is not None and target else None
        over_target = max(Decimal(0), Decimal(actual) - Decimal(target)) if actual is not None else None
        remaining = max(0, target - actual) if actual is not None else None
        progress={"target_micro_usd":target,"ytd_actual_micro_usd":actual,"remaining_micro_usd":remaining,
                  "over_target_micro_usd":int(over_target) if over_target is not None else None,
                  "percent_used":str(percent) if percent is not None else None,"hard_stop_enabled":False}
        budgets=[dict(r) for r in c.execute("SELECT purpose,max_attempts,enabled,source FROM gemini_operation_budgets ORDER BY purpose").fetchall()]
        return {"policies":rows,"malformed_policies":malformed,"counters":counters,"local_blocks_24h":blocks,"policy_changes":changes,
                "operation_budgets":budgets,"paid_policy":state,"pricing_version":version,
                "reservations_by_tier":paid_usage,
                "costs_ytd":money,"annual_progress":progress,"monetary_readiness":readiness(db_path)}
    finally: c.close()


def set_paid_mode(db_path, mode, actor, reason, request_source="unknown"):
    if mode not in ("enabled","observe_only","disabled") or not str(reason or "").strip() or len(str(reason))>300: raise ValueError("invalid paid policy update")
    c=_conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        old = c.execute("SELECT * FROM gemini_paid_budget_policy WHERE id=1").fetchone()
        if not old:
            raise PolicyStorageError("paid_policy_missing", "paid policy is unavailable")
        before = dict(old)
        current_state = old["state"] if "state" in old.keys() and old["state"] else old["mode"]
        if mode == current_state and str(reason).strip() == str(old["reason"] or "").strip():
            _audit(c, actor, "no_change", 1, "paid-policy", before, before,
                   reason, request_source)
            c.commit()
            return False
        now = _now()
        c.execute("UPDATE gemini_paid_budget_policy SET mode=?,state=?,actor=?,reason=?,updated_at=? WHERE id=1",(mode,mode,str(actor or "admin")[:120],str(reason)[:300],now))
        after = dict(c.execute("SELECT * FROM gemini_paid_budget_policy WHERE id=1").fetchone())
        _audit(c, actor, "set_paid_mode", 1, "paid-policy", before, after, reason, request_source)
        c.commit()
        return True
    except Exception: c.rollback(); raise
    finally: c.close()


def set_paid_escalation(db_path, enabled, routes, actor, reason,
                        request_source="unknown"):
    """Control last-resort paid access, separately from the plain allowlist.

    Escalation only ever applies to a reservation the router has already
    marked as escalated, i.e. one where no free project could serve the
    request.  Routes are validated here so a malformed list can never be
    stored and later fail closed at reservation time.
    """
    if not str(reason or "").strip() or len(str(reason)) > 300:
        raise ValueError("reason is required")
    cleaned = []
    for value in routes if isinstance(routes, (list, tuple)) else []:
        route = _norm(value, "")
        if route and route not in cleaned:
            cleaned.append(route)
    if not cleaned:
        raise ValueError("at least one escalation route is required")
    if len(cleaned) > 40:
        raise ValueError("too many escalation routes")
    payload = json.dumps(cleaned, separators=(",", ":"), sort_keys=True)
    c = _conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        old = c.execute("SELECT * FROM gemini_paid_budget_policy WHERE id=1").fetchone()
        if not old:
            raise PolicyStorageError("paid_policy_missing", "paid policy is unavailable")
        before = dict(old)
        c.execute("""UPDATE gemini_paid_budget_policy
            SET escalation_enabled=?,escalation_routes_json=?,actor=?,reason=?,updated_at=?
            WHERE id=1""", (1 if enabled else 0, payload, str(actor or "admin")[:120],
                            str(reason)[:300], _now()))
        after = dict(c.execute("SELECT * FROM gemini_paid_budget_policy WHERE id=1").fetchone())
        _audit(c, actor, "set_paid_escalation", 1, "paid-policy", before, after,
               reason, request_source)
        c.commit()
        return True
    except Exception: c.rollback(); raise
    finally: c.close()


def _limit(value, name):
    if value is None or value == "": return None
    try: value=int(value)
    except (TypeError,ValueError): raise ValueError("%s must be an integer or null" % name)
    if value<0 or value>10_000_000: raise ValueError("invalid %s" % name)
    return value


def _validate_scope_fields(scope, key, model, route, feature):
    if scope == "global":
        if key != "*" or any(x is not None for x in (model, route, feature)):
            raise ValueError("global scope accepts only scope_key='*'")
    elif scope == "key":
        if key == "*" or not key.isdigit() or int(key) < 0 or any(x is not None for x in (model, route, feature)):
            raise ValueError("key scope requires numeric key and no filters")
    elif scope == "key_model":
        if key != "*" and (not key.isdigit() or int(key) < 0):
            raise ValueError("key_model scope requires numeric key or '*'")
        if not model or route is not None or feature is not None:
            raise ValueError("key_model scope requires model and no route/feature")
    elif scope == "route":
        if not key or model is not None or feature is not None:
            raise ValueError("route scope accepts only a route key")
    elif scope == "feature":
        if not key or model is not None or route is not None:
            raise ValueError("feature scope accepts only a feature key")


def upsert_policy(db_path, payload, actor, request_source="unknown"):
    allowed={"global","key","key_model","route","feature"}; scope=str(payload.get("scope_type") or "")
    if scope not in allowed: raise ValueError("invalid scope_type")
    key=str(payload.get("scope_key") or "").strip().lower()
    if scope=="global" and key!="*": raise ValueError("global scope_key must be *")
    if scope in ("key","key_model") and key not in ("*",) and (not key.isdigit() or int(key)<0): raise ValueError("invalid key scope")
    if scope in ("route","feature") and not key: raise ValueError("scope_key required")
    rpm=_limit(payload.get("rpm_limit"),"rpm_limit"); rpd=_limit(payload.get("rpd_limit"),"rpd_limit")
    attempts=_limit(payload.get("max_attempts_per_operation"),"max_attempts_per_operation")
    if attempts==0: raise ValueError("max attempts must be positive")
    mode=payload.get("enforcement_mode") or "enforce"
    if mode not in ("enforce","observe_only"): raise ValueError("invalid enforcement_mode")
    effective=canonical_timestamp(payload.get("effective_from") or _now(), "effective_from")
    effective_to=canonical_timestamp(payload["effective_to"], "effective_to") if payload.get("effective_to") else None
    if effective_to and datetime.fromisoformat(effective_to) <= datetime.fromisoformat(effective):
        raise ValueError("invalid effective range")
    reason=str(payload.get("reason") or "").strip()
    if not reason or len(reason)>300: raise ValueError("reason is required")
    model=_policy_model(payload.get("model")); route=_policy_model(payload.get("route")); feature=_policy_model(payload.get("feature"))
    _validate_scope_fields(scope, key, model, route, feature)
    pkey=_natural_key(scope,key,model,route,feature,effective); c=_conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        existing=c.execute("SELECT * FROM gemini_limit_policies WHERE policy_key=?",(pkey,)).fetchone()
        if not existing and payload.get("id"): existing=c.execute("SELECT * FROM gemini_limit_policies WHERE id=?",(int(payload["id"]),)).fetchone()
        candidates=c.execute("""SELECT * FROM gemini_limit_policies WHERE enabled=1
            AND scope_type=? AND scope_key=? AND COALESCE(model,'')=COALESCE(?, '')
            AND COALESCE(route,'')=COALESCE(?, '') AND COALESCE(feature,'')=COALESCE(?, '')
            AND id<>?""",(scope,key,model,route,feature,existing[0] if existing else -1)).fetchall()
        for overlap in candidates:
            if (overlap["source"] == "system-default" and overlap["rpm_limit"] is None
                    and overlap["rpd_limit"] is None and overlap["max_attempts_per_operation"] is None):
                continue
            try:
                old_start = datetime.fromisoformat(canonical_timestamp(overlap["effective_from"], "effective_from"))
                old_end = (datetime.fromisoformat(canonical_timestamp(overlap["effective_to"], "effective_to"))
                           if overlap["effective_to"] else None)
            except ValueError as exc:
                raise ValueError("malformed existing policy") from exc
            new_start = datetime.fromisoformat(effective)
            new_end = datetime.fromisoformat(effective_to) if effective_to else None
            intervals_overlap = (old_start < (new_end or datetime.max.replace(tzinfo=timezone.utc))
                                  and (old_end is None or old_end > new_start))
            if intervals_overlap:
                raise ValueError("overlapping active policy")
        now=_now(); vals=(scope,key,model,route,feature,rpm,rpd,attempts,1,mode,effective,effective_to,"admin",reason,now,now,pkey)
        before = dict(existing) if existing else {}
        if existing:
            c.execute("""UPDATE gemini_limit_policies SET scope_type=?,scope_key=?,model=?,route=?,feature=?,rpm_limit=?,rpd_limit=?,max_attempts_per_operation=?,enabled=?,enforcement_mode=?,effective_from=?,effective_to=?,source=?,notes=?,updated_at=?,policy_key=? WHERE id=?""", vals[:14] + (vals[15], vals[16], existing[0]))
        else:
            c.execute("""INSERT INTO gemini_limit_policies(scope_type,scope_key,model,route,feature,rpm_limit,rpd_limit,max_attempts_per_operation,enabled,enforcement_mode,effective_from,effective_to,source,notes,created_at,updated_at,policy_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",vals)
        policy_id = existing["id"] if existing else c.execute("SELECT last_insert_rowid()").fetchone()[0]
        after = dict(c.execute("SELECT * FROM gemini_limit_policies WHERE id=?", (policy_id,)).fetchone())
        _audit(c, actor, "upsert_policy", policy_id, pkey, before, after, reason, request_source)
        c.commit(); return True
    except Exception:
        c.rollback(); raise
    finally: c.close()


def disable_policy(db_path, policy_id, actor, reason, request_source="unknown"):
    if not reason or len(str(reason))>300: raise ValueError("reason is required")
    c=_conn(db_path)
    try:
        c.execute("BEGIN IMMEDIATE")
        old = c.execute("SELECT * FROM gemini_limit_policies WHERE id=?", (int(policy_id),)).fetchone()
        if not old: raise ValueError("unknown policy")
        before = dict(old)
        c.execute("UPDATE gemini_limit_policies SET enabled=0,source='admin',notes=?,updated_at=? WHERE id=?",(str(reason),_now(),int(policy_id)))
        after = dict(c.execute("SELECT * FROM gemini_limit_policies WHERE id=?", (int(policy_id),)).fetchone())
        _audit(c, actor, "disable_policy", int(policy_id), after.get("policy_key"), before, after, reason, request_source)
        c.commit()
    except Exception: c.rollback(); raise
    finally: c.close()
