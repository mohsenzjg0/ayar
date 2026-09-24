"""Versioned, Decimal-safe Gemini pricing and cost accounting.

Prices are paid-list equivalents.  Key 0 is the only paid key; keys 1+ have
zero actual paid cost and therefore report the equivalent amount as savings.
Unknown models, tiers, traffic modes, and missing required usage remain
unpriced instead of being guessed.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

PRICING_VERSION = "google-gemini-2026-07-31-v2"
TARGET_USD_MICRO = 10_000_000
MICRO_PER_MILLION = 1_000_000
CATALOG_PATH = Path(__file__).with_name("pricing_catalog") / "gemini_pricing_v2.json"

# Google Search grounding is billed per grounded request (not per token): a
# free daily allowance per project, then a flat marginal rate.  These are the
# provider's list figures.  Under this bot's volume grounding stays within the
# free allowance (cost 0), but every grounded request is still counted and the
# marginal cost of any overage is reported so search cost is never invisible.
SEARCH_GROUNDING_FREE_PER_DAY = 1_500
SEARCH_GROUNDING_PER_THOUSAND_MICRO_USD = 35_000_000  # $35 per 1000 requests


def _now():
    return datetime.now(timezone.utc).isoformat()


def _micro(value):
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value)) * Decimal(1_000_000)
    except (InvalidOperation, ValueError):
        raise ValueError("invalid price")
    if amount < 0 or amount != amount.to_integral_value():
        raise ValueError("price must be a non-negative decimal with micro precision")
    return int(amount)


def _money(tokens, micro_per_million):
    if tokens is None or micro_per_million is None:
        return None
    value = (Decimal(int(tokens)) * Decimal(int(micro_per_million)) /
             Decimal(MICRO_PER_MILLION))
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def key_tier(key_index, explicit=None):
    """Prefer the tier recorded on the usage event over the index heuristic."""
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


def event_tier(event):
    """Tier for one stored usage row, tolerating older rows without it."""
    try:
        stored = event["key_tier"]
    except (IndexError, KeyError, TypeError):
        stored = None
    return key_tier(event["key_index"], stored)


def ensure_tables(db_path):
    """Create the pricing tables and indexes without importing any catalog.

    Repricing history needs the tables to exist but must never change which
    price list is active, so it uses this instead of ensure_schema.
    """
    conn = sqlite3.connect(db_path, timeout=20)
    try:
        conn.execute("PRAGMA busy_timeout=20000")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS gemini_price_catalog (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pricing_version TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            provider TEXT NOT NULL DEFAULT 'gemini',
            model_pattern TEXT NOT NULL,
            model_canonical TEXT NOT NULL,
            traffic_type TEXT NOT NULL DEFAULT 'standard',
            context_min_tokens INTEGER NOT NULL DEFAULT 0,
            context_max_tokens INTEGER,
            input_micro_usd_per_million INTEGER,
            output_micro_usd_per_million INTEGER,
            cached_input_micro_usd_per_million INTEGER,
            thinking_micro_usd_per_million INTEGER,
            tool_use_micro_usd_per_million INTEGER,
            currency TEXT NOT NULL DEFAULT 'USD',
            source_name TEXT NOT NULL,
            source_reference TEXT NOT NULL,
            source_verified_at TEXT NOT NULL,
            notes TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE(pricing_version, model_pattern, traffic_type, context_min_tokens)
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS gemini_usage_costs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usage_event_id INTEGER NOT NULL,
            pricing_catalog_id INTEGER,
            model_canonical TEXT,
            pricing_version TEXT NOT NULL,
            priced_at TEXT NOT NULL,
            pricing_status TEXT NOT NULL,
            unpriced_reason TEXT,
            equivalent_cost_micro_usd INTEGER,
            actual_paid_estimated_micro_usd INTEGER,
            free_savings_micro_usd INTEGER,
            input_cost_micro_usd INTEGER,
            output_cost_micro_usd INTEGER,
            cached_cost_micro_usd INTEGER,
            thinking_cost_micro_usd INTEGER,
            tool_use_cost_micro_usd INTEGER,
            calculation_json TEXT NOT NULL,
            metadata_version TEXT NOT NULL DEFAULT 'cost-v1',
            UNIQUE(usage_event_id, pricing_version),
            FOREIGN KEY(usage_event_id) REFERENCES gemini_usage_events(id),
            CHECK (pricing_status IN ('priced','partial','unpriced')),
            CHECK (equivalent_cost_micro_usd IS NULL OR equivalent_cost_micro_usd >= 0),
            CHECK (actual_paid_estimated_micro_usd IS NULL OR actual_paid_estimated_micro_usd >= 0),
            CHECK (free_savings_micro_usd IS NULL OR free_savings_micro_usd >= 0)
        )""")
        existing_cost_columns = {row[1] for row in conn.execute("PRAGMA table_info(gemini_usage_costs)")}
        if "model_canonical" not in existing_cost_columns:
            conn.execute("ALTER TABLE gemini_usage_costs ADD COLUMN model_canonical TEXT")
        indexes = {
            "idx_gemini_price_catalog_lookup": "model_canonical, traffic_type, effective_from",
            "idx_gemini_price_catalog_version": "pricing_version",
            "idx_gemini_usage_costs_event": "usage_event_id",
            "idx_gemini_usage_costs_version": "pricing_version",
            "idx_gemini_usage_costs_status": "pricing_status",
            "idx_gemini_usage_costs_priced_at": "priced_at",
            "idx_gemini_usage_costs_model": "model_canonical",
        }
        for name, expression in indexes.items():
            conn.execute("CREATE INDEX IF NOT EXISTS %s ON %s(%s)" %
                         (name, "gemini_price_catalog" if "catalog" in name else "gemini_usage_costs", expression))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_schema(db_path, catalog_path=None):
    """Create pricing tables and import the repository catalog atomically.

    The imported catalog becomes the single active price list.
    """
    catalog_path = Path(catalog_path or CATALOG_PATH)
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    validate_catalog(catalog)
    ensure_tables(db_path)
    conn = sqlite3.connect(db_path, timeout=20)
    try:
        conn.execute("PRAGMA busy_timeout=20000")
        conn.execute("BEGIN IMMEDIATE")
        for item in catalog["prices"]:
            conn.execute("""
            INSERT OR IGNORE INTO gemini_price_catalog(
              pricing_version,effective_from,effective_to,provider,model_pattern,
              model_canonical,traffic_type,context_min_tokens,context_max_tokens,
              input_micro_usd_per_million,output_micro_usd_per_million,
              cached_input_micro_usd_per_million,thinking_micro_usd_per_million,
              tool_use_micro_usd_per_million,currency,source_name,source_reference,
              source_verified_at,notes,active,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                catalog["pricing_version"], item["effective_from"], item.get("effective_to"),
                "gemini", item["model_pattern"], item["model_canonical"],
                item.get("traffic_type", "standard"), item.get("context_min_tokens", 0),
                item.get("context_max_tokens"), _micro(item.get("input_usd_per_million")),
                _micro(item.get("output_usd_per_million")), _micro(item.get("cached_input_usd_per_million")),
                _micro(item.get("thinking_usd_per_million")), _micro(item.get("tool_use_usd_per_million")),
                "USD", catalog["source_name"], catalog["source_reference"],
                catalog["source_verified_at"], item.get("notes", ""), 1, _now()))
        # Exactly one price list may be active: active_pricing_version
        # deliberately refuses to guess between two, and an ambiguous catalog
        # would silently mark all traffic unpriced.  Superseded versions stay
        # in the table so historical cost rows remain explainable.
        conn.execute("UPDATE gemini_price_catalog SET active=0 WHERE pricing_version<>?",
                     (catalog["pricing_version"],))
        conn.execute("UPDATE gemini_price_catalog SET active=1 WHERE pricing_version=?",
                     (catalog["pricing_version"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def validate_catalog(catalog):
    required = {"pricing_version", "source_name", "source_reference", "source_verified_at", "prices"}
    if not required.issubset(catalog):
        raise ValueError("pricing catalog missing metadata")
    seen = set()
    ranges = []
    for item in catalog["prices"]:
        for field in ("model_pattern", "model_canonical", "effective_from"):
            if not item.get(field):
                raise ValueError("pricing catalog missing %s" % field)
        key = (item["model_pattern"], item.get("traffic_type", "standard"), item.get("context_min_tokens", 0))
        if key in seen:
            raise ValueError("duplicate pricing rule %r" % (key,))
        seen.add(key)
        lo, hi = item.get("context_min_tokens", 0), item.get("context_max_tokens")
        if lo < 0 or (hi is not None and hi <= lo):
            raise ValueError("invalid context threshold")
        for field in ("input_usd_per_million", "output_usd_per_million", "cached_input_usd_per_million", "thinking_usd_per_million", "tool_use_usd_per_million"):
            if item.get(field) is not None:
                _micro(item[field])
        try:
            start = datetime.fromisoformat(item["effective_from"].replace("Z", "+00:00"))
            end = (datetime.fromisoformat(item["effective_to"].replace("Z", "+00:00"))
                   if item.get("effective_to") else None)
        except (TypeError, ValueError):
            raise ValueError("invalid effective pricing date")
        if end is not None and end <= start:
            raise ValueError("invalid effective pricing range")
        ranges.append((item["model_pattern"], item.get("traffic_type", "standard"),
                       lo, hi, start, end))
    for index, left in enumerate(ranges):
        for right in ranges[index + 1:]:
            if left[:4] != right[:4]:
                continue
            left_end, right_end = left[5] or datetime.max.replace(tzinfo=left[4].tzinfo), right[5] or datetime.max.replace(tzinfo=right[4].tzinfo)
            if left[4] < right_end and right[4] < left_end:
                raise ValueError("overlapping effective pricing ranges")
    return True


def validate_catalog_file(path=None):
    catalog = json.loads(Path(path or CATALOG_PATH).read_text(encoding="utf-8"))
    validate_catalog(catalog)
    return {"pricing_version": catalog["pricing_version"], "rules": len(catalog["prices"]), "valid": True}


def _event_time(event):
    return event["created_at"] or "9999-12-31T23:59:59+00:00"


def active_pricing_version(conn):
    """Return exactly one active version; ambiguity is never guessed."""
    rows = conn.execute("SELECT DISTINCT pricing_version FROM gemini_price_catalog WHERE active=1 ORDER BY pricing_version").fetchall()
    return rows[0][0] if len(rows) == 1 else None


def match_catalog(conn, event, pricing_version=PRICING_VERSION):
    candidates = [event["model_actual"], event["model_requested"]]
    model = next((x for x in candidates if x), None)
    if not model:
        return None, "missing_model"
    traffic = event["traffic_type"] or "standard"
    prompt = event["prompt_token_count"]
    rows = conn.execute("""
      SELECT * FROM gemini_price_catalog
      WHERE pricing_version=? AND active=1 AND model_pattern=? AND traffic_type=?
        AND effective_from<=? AND (effective_to IS NULL OR effective_to>?)
      ORDER BY context_min_tokens DESC""", (pricing_version, model, traffic, _event_time(event), _event_time(event))).fetchall()
    if not rows and event["model_actual"] and event["model_actual"] != event["model_requested"]:
        return match_catalog(conn, {**dict(event), "model_actual": None}, pricing_version)
    for row in rows:
        if prompt is None or prompt >= row["context_min_tokens"]:
            if row["context_max_tokens"] is None or prompt is None or prompt <= row["context_max_tokens"]:
                return row, "exact_model"
    return (rows[0], "missing_prompt_for_threshold") if rows else (None, "unknown_model_or_traffic")


def calculate_cost(event, catalog_row):
    tier = event_tier(event)
    if not catalog_row:
        return {"status": "unpriced", "reason": "unknown_model_or_traffic", "tier": tier, "model_canonical": None}
    if (catalog_row["input_micro_usd_per_million"] is None and
            catalog_row["output_micro_usd_per_million"] is None):
        return {"status": "unpriced", "reason": "model_rate_unavailable", "tier": tier,
                "pricing_catalog_id": catalog_row["id"], "model_canonical": catalog_row["model_canonical"]}
    prompt = event["prompt_token_count"]
    candidates = event["candidates_token_count"]
    thoughts = event["thoughts_token_count"]
    cached = event["cached_content_token_count"]
    # Gemini omits cachedContentTokenCount from usageMetadata entirely when no
    # context cache was read.  Treating that absence as "unknown" made every
    # ordinary request unpriceable, which is why cost reporting was empty.
    # Absence means zero.  In the worst case this bills would-be cached tokens
    # at the full input rate, which over-states spend rather than hiding it.
    # When usageMetadata is missing altogether the required checks below still
    # refuse to price the event.
    if cached is None and event["usage_present"]:
        cached = 0
    required = []
    if prompt is None:
        required.append("missing_prompt_tokens")
    if candidates is None:
        required.append("missing_output_tokens")
    if cached is not None and catalog_row["cached_input_micro_usd_per_million"] is None and cached:
        required.append("cached_price_unavailable")
    if cached is not None and prompt is not None and cached > prompt:
        required.append("cached_tokens_exceed_prompt_tokens")
    if (event["tool_use_prompt_token_count"] or 0) > 0 and catalog_row["tool_use_micro_usd_per_million"] is None:
        required.append("tool_use_price_unavailable")
    if required:
        return {"status": "partial", "reason": ",".join(required), "tier": tier,
                "pricing_catalog_id": catalog_row["id"], "model_canonical": catalog_row["model_canonical"]}
    billable_prompt = prompt - (cached or 0)
    input_cost = _money(billable_prompt, catalog_row["input_micro_usd_per_million"])
    cached_cost = _money(cached, catalog_row["cached_input_micro_usd_per_million"]) if cached else 0
    # Official catalog notes for supported models state that output prices include thinking.
    output_tokens = candidates + (thoughts or 0)
    output_cost = _money(output_tokens, catalog_row["output_micro_usd_per_million"])
    if input_cost is None or output_cost is None:
        return {"status": "partial", "reason": "required_rate_unavailable", "tier": tier,
                "pricing_catalog_id": catalog_row["id"], "model_canonical": catalog_row["model_canonical"]}
    equivalent = input_cost + (cached_cost or 0) + output_cost
    actual = equivalent if tier == "paid" else 0 if tier == "free" else None
    savings = equivalent - actual if actual is not None else None
    status = "priced" if actual is not None else "partial"
    return {"status": status, "reason": None if status == "priced" else "unknown_key_tier",
            "tier": tier, "pricing_catalog_id": catalog_row["id"], "model_canonical": catalog_row["model_canonical"],
            "equivalent": equivalent, "actual": actual, "savings": savings,
            "input": input_cost, "output": output_cost, "cached": cached_cost or 0,
            "thinking": 0, "tool": 0,
            "formula": {"prompt_billable_tokens": billable_prompt, "cached_tokens": cached or 0,
                        "output_tokens_including_thinking": output_tokens}}


def quote(db_path, model, tier, usage, pricing_version=None):
    """Paid-list equivalent cost for one already-completed call.

    Used for the per-answer footer.  Returns None when the model is not
    priced rather than showing a guessed number, and never writes anything:
    the authoritative accounting stays in gemini_usage_costs.
    """
    if not isinstance(usage, dict):
        return None
    def count(name):
        value = usage.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) \
            and value >= 0 else None
    conn = sqlite3.connect("file:%s?mode=ro" % Path(db_path).resolve(),
                           uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        version = pricing_version or active_pricing_version(conn)
        if not version:
            return None
        event = {
            "model_actual": model, "model_requested": model,
            "traffic_type": usage.get("trafficType") or "standard",
            "prompt_token_count": count("promptTokenCount"),
            "candidates_token_count": count("candidatesTokenCount"),
            "thoughts_token_count": count("thoughtsTokenCount"),
            # The provider omits these fields entirely when they are zero.
            # For a display-only quote that absence means "none used"; the
            # authoritative accounting path keeps treating it as missing.
            "cached_content_token_count": count("cachedContentTokenCount") or 0,
            "tool_use_prompt_token_count": count("toolUsePromptTokenCount") or 0,
            "usage_present": 1, "key_index": None, "key_tier": tier,
            "created_at": _now(),
        }
        row, _reason = match_catalog(conn, event, version)
        result = calculate_cost(event, row)
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if result.get("status") != "priced":
        return None
    return {"equivalent_micro_usd": result.get("equivalent"),
            "actual_micro_usd": result.get("actual"),
            "model_canonical": result.get("model_canonical")}


def estimate_max_cost(db_path, model, tier, prompt_tokens, output_tokens=8000,
                      pricing_version=None):
    """Upper-bound paid cost of one call, for the consent prompt.

    Uses the active catalog with estimated token counts and no cache benefit
    so it over-states rather than under-states.  Returns micro-USD, or None
    when the model is not priced (the caller then refuses rather than guessing
    a spend the owner cannot see).
    """
    prompt = max(0, int(prompt_tokens or 0))
    output = max(0, int(output_tokens or 0))
    usage = {"promptTokenCount": prompt, "candidatesTokenCount": output,
             "totalTokenCount": prompt + output}
    priced = quote(db_path, model, tier, usage, pricing_version)
    if not priced:
        return None
    return (priced.get("actual_micro_usd") if tier == "paid"
            else priced.get("equivalent_micro_usd"))


def annual_paid_spent(db_path, now=None):
    """Prepaid credit spent so far this calendar year, in micro-USD."""
    try:
        return cost_report(db_path, "year", now)["budget"]["ytd_actual_micro_usd"]
    except Exception:
        return None


def annual_budget_remaining(db_path, now=None):
    """Remaining prepaid annual budget in micro-USD, or None if unknown.

    Fails closed for the consent flow: when the spend cannot be read the
    caller must not spend, so this returns None rather than a hopeful figure.
    """
    try:
        return cost_report(db_path, "year", now)["budget"]["remaining_micro_usd"]
    except Exception:
        return None


def format_micro_usd(micro):
    """Compact USD text for small per-answer amounts."""
    if micro is None:
        return None
    amount = Decimal(int(micro)) / Decimal(1_000_000)
    if amount == 0:
        return "$0"
    if amount < Decimal("0.01"):
        return "$" + str(amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
    return "$" + str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def price_event(db_path, event_id, pricing_version=PRICING_VERSION):
    conn = sqlite3.connect(db_path, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        event = conn.execute("SELECT * FROM gemini_usage_events WHERE id=?", (event_id,)).fetchone()
        if not event:
            return None
        row, match_reason = match_catalog(conn, event, pricing_version)
        result = calculate_cost(event, row)
        result["match_reason"] = match_reason
        calculation = {k: v for k, v in result.items() if k not in {"status", "reason"}}
        conn.execute("""
          INSERT OR IGNORE INTO gemini_usage_costs(
            usage_event_id,pricing_catalog_id,model_canonical,pricing_version,priced_at,pricing_status,
            unpriced_reason,equivalent_cost_micro_usd,actual_paid_estimated_micro_usd,
            free_savings_micro_usd,input_cost_micro_usd,output_cost_micro_usd,
            cached_cost_micro_usd,thinking_cost_micro_usd,tool_use_cost_micro_usd,
            calculation_json)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            event_id, result.get("pricing_catalog_id"), result.get("model_canonical"), pricing_version, _now(), result["status"],
            result.get("reason"), result.get("equivalent"), result.get("actual"), result.get("savings"),
            result.get("input"), result.get("output"), result.get("cached"), result.get("thinking"), result.get("tool"),
            json.dumps(calculation, sort_keys=True, separators=(",", ":"))))
        conn.commit()
        return result
    finally:
        conn.close()


def price_event_best_effort(db_path, event_id):
    try:
        price_event(db_path, event_id)
    except Exception:
        return False
    return True


def backfill(db_path, pricing_version=PRICING_VERSION, batch_size=100, apply=False):
    if apply:
        # Only the tables are guaranteed here.  Re-importing the repository
        # catalog would silently change which price list is active, which is
        # not something repricing history is allowed to do.
        ensure_tables(db_path)
        conn = sqlite3.connect(db_path, timeout=20)
    else:
        conn = sqlite3.connect("file:%s?mode=ro" % Path(db_path).resolve(), uri=True, timeout=20)
    conn.row_factory = sqlite3.Row
    counts = {"events": 0, "priced": 0, "partial": 0, "unpriced": 0, "inserted": 0}
    try:
        last = 0
        while True:
            rows = conn.execute("SELECT * FROM gemini_usage_events WHERE id>? ORDER BY id LIMIT ?", (last, batch_size)).fetchall()
            if not rows:
                break
            results = []
            for event in rows:
                last = event["id"]
                exists = conn.execute("SELECT 1 FROM gemini_usage_costs WHERE usage_event_id=? AND pricing_version=?", (event["id"], pricing_version)).fetchone()
                if exists:
                    continue
                row, reason = match_catalog(conn, event, pricing_version)
                result = calculate_cost(event, row); result["match_reason"] = reason
                counts["events"] += 1; counts[result["status"]] += 1
                results.append((event["id"], result))
            if apply and results:
                conn.execute("BEGIN")
                for eid, result in results:
                    calc = {k: v for k, v in result.items() if k not in {"status", "reason"}}
                    cursor = conn.execute("""INSERT OR IGNORE INTO gemini_usage_costs(
                      usage_event_id,pricing_catalog_id,model_canonical,pricing_version,priced_at,pricing_status,
                      unpriced_reason,equivalent_cost_micro_usd,actual_paid_estimated_micro_usd,
                      free_savings_micro_usd,input_cost_micro_usd,output_cost_micro_usd,cached_cost_micro_usd,
                      thinking_cost_micro_usd,tool_use_cost_micro_usd,calculation_json)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                      eid,result.get("pricing_catalog_id"),result.get("model_canonical"),pricing_version,_now(),result["status"],result.get("reason"),
                      result.get("equivalent"),result.get("actual"),result.get("savings"),result.get("input"),
                      result.get("output"),result.get("cached"),result.get("thinking"),result.get("tool"),
                      json.dumps(calc, sort_keys=True, separators=(",", ":"))))
                    counts["inserted"] += max(0, cursor.rowcount)
                conn.commit()
        return counts
    finally:
        conn.close()


def _grounding_cost(conn, where, start, end):
    """Google Search grounding requests and their billable overage cost.

    Grounding is billed per request beyond a free daily allowance per project.
    Free projects are simply rate-limited at the allowance, so only the paid
    project's overage is real spend; the count is always reported so search
    cost is never invisible even when it is within the free allowance.
    """
    try:
        total = conn.execute(
            "SELECT COALESCE(SUM(grounding_requests),0) FROM gemini_usage_events e "
            "WHERE " + where, (start, end)).fetchone()[0]
        per_day = conn.execute(
            "SELECT date(e.created_at) d, COALESCE(SUM(e.grounding_requests),0) g "
            "FROM gemini_usage_events e WHERE " + where + " AND e.key_tier='paid' "
            "GROUP BY d", (start, end)).fetchall()
    except sqlite3.Error:
        return {"grounded_requests": 0, "free_daily_allowance_per_project":
                SEARCH_GROUNDING_FREE_PER_DAY, "billable_requests": 0,
                "grounding_cost_micro_usd": 0}
    billable = sum(max(0, int(r[1]) - SEARCH_GROUNDING_FREE_PER_DAY)
                   for r in per_day)
    cost = int(Decimal(billable) *
               Decimal(SEARCH_GROUNDING_PER_THOUSAND_MICRO_USD) / Decimal(1000))
    return {"grounded_requests": int(total),
            "free_daily_allowance_per_project": SEARCH_GROUNDING_FREE_PER_DAY,
            "billable_requests": billable, "grounding_cost_micro_usd": cost}


def cost_report(db_path, period="today", now=None):
    from gemini_telemetry import period_bounds
    start, end = period_bounds(period, now)
    conn = sqlite3.connect(db_path, timeout=20); conn.row_factory = sqlite3.Row
    try:
        active_version = active_pricing_version(conn)
        pricing_version = active_version or ""
        where = "e.created_at>=? AND e.created_at<?"
        row = conn.execute("""SELECT COUNT(e.id) requests, SUM(e.usage_present) usage_present,
          COUNT(c.id) cost_rows, SUM(CASE WHEN c.pricing_status='priced' THEN 1 ELSE 0 END) priced,
          SUM(CASE WHEN c.pricing_status='partial' THEN 1 ELSE 0 END) partial,
          SUM(CASE WHEN c.pricing_status='unpriced' OR c.id IS NULL THEN 1 ELSE 0 END) unpriced,
          SUM(c.equivalent_cost_micro_usd) equivalent, SUM(c.actual_paid_estimated_micro_usd) actual,
          SUM(c.free_savings_micro_usd) savings, AVG(e.latency_ms) avg_ms,
          SUM(e.prompt_token_count) prompt_tokens,SUM(e.candidates_token_count) output_tokens,
          SUM(e.thoughts_token_count) thinking_tokens,SUM(e.cached_content_token_count) cached_tokens,
          SUM(e.tool_use_prompt_token_count) tool_tokens,SUM(e.total_token_count) total_tokens
          FROM gemini_usage_events e LEFT JOIN gemini_usage_costs c
          ON c.usage_event_id=e.id AND c.pricing_version=? WHERE """ + where,
          (pricing_version,start,end)).fetchone()
        paid = conn.execute("""SELECT COUNT(e.id) requests, SUM(c.actual_paid_estimated_micro_usd) actual,
          SUM(e.total_token_count) total_tokens FROM gemini_usage_events e JOIN gemini_usage_costs c
          ON c.usage_event_id=e.id AND c.pricing_version=? WHERE """ + where + " AND e.key_tier='paid'", (pricing_version,start,end)).fetchone()
        free = conn.execute("""SELECT COUNT(e.id) requests, SUM(e.total_token_count) total_tokens,
          SUM(c.free_savings_micro_usd) savings FROM gemini_usage_events e JOIN gemini_usage_costs c
          ON c.usage_event_id=e.id AND c.pricing_version=? WHERE """ + where + " AND e.key_tier='free'", (pricing_version,start,end)).fetchone()
        by_model = conn.execute("""SELECT COALESCE(e.model_actual,e.model_requested,'unknown') model,
          COUNT(e.id) requests,SUM(c.equivalent_cost_micro_usd) equivalent,SUM(c.actual_paid_estimated_micro_usd) actual,
          SUM(c.free_savings_micro_usd) savings,SUM(CASE WHEN c.pricing_status='unpriced' OR c.id IS NULL THEN 1 ELSE 0 END) unpriced
          FROM gemini_usage_events e LEFT JOIN gemini_usage_costs c ON c.usage_event_id=e.id AND c.pricing_version=?
          WHERE """ + where + " GROUP BY model ORDER BY requests DESC LIMIT 20", (pricing_version,start,end)).fetchall()
        by_route = conn.execute("""SELECT e.route,e.feature,COUNT(e.id) requests,
          SUM(c.equivalent_cost_micro_usd) equivalent,SUM(c.actual_paid_estimated_micro_usd) actual,
          SUM(c.free_savings_micro_usd) savings,SUM(CASE WHEN c.id IS NULL OR c.pricing_status<>'priced' THEN 1 ELSE 0 END) unpriced
          FROM gemini_usage_events e LEFT JOIN gemini_usage_costs c ON c.usage_event_id=e.id AND c.pricing_version=?
          WHERE """ + where + " GROUP BY e.route,e.feature ORDER BY requests DESC LIMIT 20", (pricing_version,start,end)).fetchall()
        reasons = conn.execute("""SELECT COALESCE(c.unpriced_reason,'missing_cost') reason,COUNT(*) n
          FROM gemini_usage_events e LEFT JOIN gemini_usage_costs c ON c.usage_event_id=e.id AND c.pricing_version=?
          WHERE """ + where + " AND (c.id IS NULL OR c.pricing_status<>'priced') GROUP BY reason ORDER BY n DESC LIMIT 10", (pricing_version,start,end)).fetchall()
        p95_sql = ("""WITH ordered AS (SELECT e.latency_ms,ROW_NUMBER() OVER (ORDER BY e.latency_ms) rn,
          COUNT(*) OVER () n FROM gemini_usage_events e WHERE """ + where + " AND e.latency_ms IS NOT NULL) """
          "SELECT latency_ms FROM ordered WHERE rn>=CAST((n*95+99)/100 AS INTEGER) ORDER BY rn LIMIT 1")
        p95 = conn.execute(p95_sql, (start, end)).fetchone()
        year_start, year_end = period_bounds("year", now)
        token_budget = conn.execute("SELECT COALESCE(SUM(actual_paid_estimated_micro_usd),0) FROM gemini_usage_costs c JOIN gemini_usage_events e ON e.id=c.usage_event_id WHERE c.pricing_version=? AND c.pricing_status='priced' AND e.created_at>=? AND e.created_at<?", (pricing_version,year_start,year_end)).fetchone()[0]
        # Google Search grounding cost, counted separately from token cost.
        period_search = _grounding_cost(conn, where, start, end)
        year_search = _grounding_cost(conn, where, year_start, year_end)
        budget = token_budget + year_search["grounding_cost_micro_usd"]
        summary = dict(row); summary["p95_ms"] = p95[0] if p95 else None
        summary["grounding_requests"] = period_search["grounded_requests"]
        report_now = now or datetime.now(timezone.utc)
        elapsed_days = max(1, (report_now.date() - datetime.fromisoformat(year_start).date()).days + 1)
        projected = int(Decimal(budget) * Decimal(365) / Decimal(elapsed_days)) if elapsed_days >= 7 else None
        warning = ("100%" if budget >= TARGET_USD_MICRO else "90%" if budget >= TARGET_USD_MICRO * 0.9
                   else "75%" if budget >= TARGET_USD_MICRO * 0.75 else "50%" if budget >= TARGET_USD_MICRO * 0.5 else None)
        return {"period":period,"timezone":"UTC","pricing_version":active_version,"pricing_ready":active_version is not None,"summary":summary,"paid":dict(paid),"free":dict(free),"models":[dict(x) for x in by_model],"routes":[dict(x) for x in by_route],"unpriced_reasons":[dict(x) for x in reasons],"search":period_search,"budget":{"target_micro_usd":TARGET_USD_MICRO,"ytd_actual_micro_usd":budget,"ytd_token_micro_usd":token_budget,"ytd_grounding_micro_usd":year_search["grounding_cost_micro_usd"],"remaining_micro_usd":max(0,TARGET_USD_MICRO-budget),"percent_used":(budget*100/TARGET_USD_MICRO) if TARGET_USD_MICRO else None,"projected_annual_micro_usd":projected,"sample_days":elapsed_days,"warning":warning}}
    finally:
        conn.close()
