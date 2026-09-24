"""«خرید عیار پرو» — how a shop pays for عیار, in its own file and its own DB.

Everything about money that a shop hands US lives here: the admin's prices,
the card number, each shop's toman credit, every invoice and every receipt.
None of it lives in the ledger (`data/gold-shop.sqlite`), for two reasons that
are each enough on their own:

  • every published customer build bakes the ledger's schema fingerprint in
    and refuses to start when it changes — a billing table added there would
    take ayardevelop.com down on the next restart;
  • a ledger is the shop's own books. What the shop paid us is a different
    book, kept by a different party, and it must be possible to back it up,
    audit it or throw it away without touching a single gram of anybody's gold.

Two processes read and write this file: the customer site (`ayar_web.py`,
which has no bot, no wallet and no AI) and the main container (which has all
three). So the customer site only ever WRITES A REQUEST — an invoice to be
given an address, a receipt to be read — and `ayar_billing_worker` in the main
container does the work that needs keys. Nothing here imports the bot.

The one thing this module changes in the ledger is an account's plan, and it
does that only through `gold_shop.extend_plan_for_purchase` /
`revoke_plan_purchase`, whose returned record makes every purchase idempotent
and reversible.
"""
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from ayar_lock import LedgerLock
import gold_shop
from gold_shop import GoldError, _i, _s, now_iso, tehran_today, TEHRAN_TZ

# ── the product ─────────────────────────────────────────────────────────────
PLANS = ("monthly", "yearly", "lifetime")
PLAN_FA = {"monthly": "ماهانه", "yearly": "سالانه", "lifetime": "دائمی"}
PLAN_DAYS = dict(gold_shop.PURCHASE_DAYS)

# Every asset a shop may pay with, in the order the app offers them. The two
# stablecoins lead and are marked «پیشنهادی»: a dollar is a dollar on them, so
# nothing moves between the quote and the transfer. Bitcoin and tether-on-Tron
# are deliberately absent (Mohsen, 2026-09-13).
#
#   wallet_chain  what the bot mints (an EVM wallet is ONE address on every
#                 EVM network — the bot calls that chain «evm»)
#   chain/token   the concrete network + token the invoice is priced in
#   shown         decimals the amount is rounded UP to, so the buyer never
#                 pays a fraction of a unit short
ASSETS = [
    {"key": "usdt_bep20", "symbol": "USDT", "title": "تتر", "network": "BEP20",
     "network_fa": "BNB Smart Chain (BEP20)", "wallet_chain": "evm",
     "chain": "bsc", "token": "usdt", "decimals": 18, "shown": 2,
     "stable": True, "recommended": True, "confirm_fa": "۱ تأیید"},
    {"key": "usdc_bep20", "symbol": "USDC", "title": "یو‌اس‌دی‌سی",
     "network": "BEP20", "network_fa": "BNB Smart Chain (BEP20)",
     "wallet_chain": "evm", "chain": "bsc", "token": "usdc", "decimals": 18,
     "shown": 2, "stable": True, "recommended": True, "confirm_fa": "۱ تأیید"},
    {"key": "ltc", "symbol": "LTC", "title": "لایت‌کوین", "network": "Litecoin",
     "network_fa": "شبکهٔ لایت‌کوین", "wallet_chain": "litecoin",
     "chain": "litecoin", "token": None, "decimals": 8, "shown": 5,
     "stable": False, "recommended": False, "confirm_fa": "۱ تأیید"},
    {"key": "sol", "symbol": "SOL", "title": "سولانا", "network": "Solana",
     "network_fa": "شبکهٔ سولانا", "wallet_chain": "solana", "chain": "solana",
     "token": None, "decimals": 9, "shown": 4, "stable": False,
     "recommended": False, "confirm_fa": "۱ تأیید"},
    {"key": "ton", "symbol": "TON", "title": "تون‌کوین", "network": "TON",
     "network_fa": "شبکهٔ TON", "wallet_chain": "ton", "chain": "ton",
     "token": None, "decimals": 9, "shown": 3, "stable": False,
     "recommended": False, "confirm_fa": "۱ تأیید"},
    {"key": "trx", "symbol": "TRX", "title": "ترون", "network": "TRON",
     "network_fa": "شبکهٔ ترون (TRX)", "wallet_chain": "tron", "chain": "tron",
     "token": None, "decimals": 6, "shown": 2, "stable": False,
     "recommended": False, "confirm_fa": "۱ تأیید"},
]
ASSET = {a["key"]: a for a in ASSETS}

#: The stablecoins that count as ONE dollar each, wherever they arrive.
STABLE_SYMBOLS = ("USDT", "USDC")

# ── the ceilings (Mohsen's numbers) ─────────────────────────────────────────
OPEN_MAX = 2                  # invoices a shop may have open at once
INVOICE_DAILY_MAX = 5         # invoice requests per Tehran day
RECEIPT_DAILY_MAX = 5         # receipt photos per Tehran day
RECEIPT_MAX_BYTES = 10 * 1024 * 1024
RECEIPT_MIN_BYTES = 2048
CRYPTO_TTL = 30 * 60          # the dollar price holds for thirty minutes
CARD_TTL = 24 * 3600          # a card invoice (and its unique amount) a day
WATCH_SECONDS = 7 * 24 * 3600  # an address is watched a week past its invoice
CONFIRM_GRACE = 3 * 3600      # money SEEN inside the window may confirm later
CREATE_TIMEOUT = 120          # no address after this → the invoice failed
RECEIPT_KEEP_DAYS = 90        # the photo; fingerprints are kept forever
AI_PATIENCE = 15 * 60         # then a receipt goes to Mohsen's own queue
REVOKES_BLOCK_CARD = 2        # the second revoke closes card-to-card
MIN_CARD_TOMAN = 10000        # below this a unique amount has no room
DEFAULT_IBAN = "IR270560611828005118670601"

OPEN_STATES = ("creating", "open", "confirming", "reviewing")
#: The states a payment may be applied FROM. `approved` is a credit purchase
#: (or a manual approval) that has not been handed to the ledger yet.
PAYABLE_STATES = ("open", "confirming", "reviewing", "approved")
#: An `applying` row younger than this belongs to a live caller, not a crash.
RECOVER_AFTER = 120

# ── the file ────────────────────────────────────────────────────────────────


def _base():
    return os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))


def db_path():
    return os.path.join(_base(), "data", "ayar-billing.sqlite")


def receipts_dir():
    return os.path.join(_base(), "data", "ayar-billing", "receipts")


_LOCK = LedgerLock(lambda: db_path() + ".process-lock")
_TLS = threading.local()
_SCHEMA_READY = {}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bl_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL);

/* The toman credit ledger. Balance = SUM(amount); a row is never edited.
   `ukey` makes every credit idempotent: the scan that credits an overpayment
   can run twice and still credit it once. */
CREATE TABLE IF NOT EXISTS bl_credit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    kind TEXT NOT NULL,
    invoice_id INTEGER,
    note TEXT NOT NULL DEFAULT '',
    ukey TEXT UNIQUE,
    actor TEXT NOT NULL DEFAULT 'system',
    created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_bl_credit_user ON bl_credit(user_id);

CREATE TABLE IF NOT EXISTS bl_invoice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    method TEXT NOT NULL,
    status TEXT NOT NULL,
    price_toman INTEGER NOT NULL,
    credit_used INTEGER NOT NULL DEFAULT 0,
    due_toman INTEGER NOT NULL,
    pay_toman INTEGER NOT NULL DEFAULT 0,
    asset TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    wallet_id INTEGER,
    rate_toman REAL NOT NULL DEFAULT 0,
    asset_usd REAL NOT NULL DEFAULT 0,
    due_usd TEXT NOT NULL DEFAULT '',
    due_amount TEXT NOT NULL DEFAULT '',
    due_raw TEXT NOT NULL DEFAULT '',
    chain_json TEXT NOT NULL DEFAULT '{}',
    card_json TEXT NOT NULL DEFAULT '{}',
    applied_json TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    source_invoice INTEGER,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_ts REAL NOT NULL,
    quoted_ts REAL NOT NULL DEFAULT 0,
    expires_ts REAL NOT NULL DEFAULT 0,
    watch_until_ts REAL NOT NULL DEFAULT 0,
    next_scan_ts REAL NOT NULL DEFAULT 0,
    claimed_ts REAL NOT NULL DEFAULT 0,
    paid_at TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_bl_invoice_user ON bl_invoice(user_id, status);
CREATE INDEX IF NOT EXISTS ix_bl_invoice_status ON bl_invoice(status);
CREATE INDEX IF NOT EXISTS ix_bl_invoice_watch ON bl_invoice(method, watch_until_ts);

CREATE TABLE IF NOT EXISTS bl_receipt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    file TEXT NOT NULL DEFAULT '',
    mime TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    dhash TEXT NOT NULL DEFAULT '',
    ai_json TEXT NOT NULL DEFAULT '',
    ai_model TEXT NOT NULL DEFAULT '',
    ai_attempts INTEGER NOT NULL DEFAULT 0,
    ai_next_ts REAL NOT NULL DEFAULT 0,
    verdict_json TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    tracking TEXT NOT NULL DEFAULT '',
    amount_seen INTEGER NOT NULL DEFAULT 0,
    day TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_ts REAL NOT NULL,
    decided_at TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    credit_done INTEGER NOT NULL DEFAULT 0,
    image_gone INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_bl_receipt_status ON bl_receipt(status);
CREATE INDEX IF NOT EXISTS ix_bl_receipt_user ON bl_receipt(user_id, day);

/* «نباید اسکرین‌شات تکراری رو قبول بکنه». Kept forever, long after the photo
   itself is deleted: a file hash, a coarse picture hash, and every tracking
   number a receipt ever carried. */
CREATE TABLE IF NOT EXISTS bl_fingerprint (
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    receipt_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, value));

/* What happened, in order. Also the queue of things Mohsen must hear about in
   the bot: `tg` is 'pending' until the worker has sent it. */
CREATE TABLE IF NOT EXISTS bl_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    user_id INTEGER,
    invoice_id INTEGER,
    receipt_id INTEGER,
    detail TEXT NOT NULL DEFAULT '{}',
    tg TEXT NOT NULL DEFAULT 'skip',
    tg_message INTEGER,
    created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_bl_event_tg ON bl_event(tg);

/* Once-only notices (the expiry reminders) keyed by what they were about. */
CREATE TABLE IF NOT EXISTS bl_notice (
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, kind, ref));

CREATE TABLE IF NOT EXISTS bl_user (
    user_id INTEGER PRIMARY KEY,
    revokes INTEGER NOT NULL DEFAULT 0,
    card_blocked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL);
"""


def db():
    path = db_path()
    conn = getattr(_TLS, "conn", None)
    if conn is not None and getattr(_TLS, "path", None) == path:
        return conn
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=30000")
    if not _SCHEMA_READY.get(path):
        with _LOCK:
            conn.executescript(_SCHEMA)
            _add_columns(conn)
            conn.commit()
        _SCHEMA_READY[path] = True
    _TLS.conn, _TLS.path = conn, path
    return conn


#: Columns added after the first release. Only ever ADDED, never renamed: the
#: published build and every candidate open this same file, and each of them
#: reads rows by column name, so a column it has never heard of is invisible
#: to it. (This file is not the ledger — no build bakes its schema in.)
_LATE_COLUMNS = (
    # «آفر ویژه»: the offer an invoice was priced under — the original price,
    # the percentage and the name, so the invoice can still say «با آفر» long
    # after the offer itself has ended. '' = a full-price invoice.
    ("bl_invoice", "offer_json", "TEXT NOT NULL DEFAULT ''"),
)


def _add_columns(conn):
    for table, column, decl in _LATE_COLUMNS:
        have = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        if column in have:
            continue
        try:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))
        except sqlite3.OperationalError as e:
            # Another process added it between the look and the ALTER.
            if "duplicate column" not in str(e).lower():
                raise


class _Tx:
    """`with _tx() as c:` — the process lock, BEGIN IMMEDIATE, commit/rollback."""

    def __enter__(self):
        _LOCK.__enter__()
        try:
            self.c = db()
            self.c.execute("BEGIN IMMEDIATE")
        except BaseException:
            _LOCK.__exit__(None, None, None)
            raise
        return self.c

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.c.commit()
            else:
                self.c.rollback()
        finally:
            _LOCK.__exit__(None, None, None)
        return False


def _tx():
    return _Tx()


def _j(raw, default=None):
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        value = None
    return default if value is None else value


def _now():
    return time.time()


def _fa(n):
    return gold_shop._fa_int(int(n or 0))


def jalali_text(iso_day):
    """«۱۴۰۵/۰۷/۲۰» for an ISO day — the date a shopkeeper reads."""
    try:
        d = datetime.strptime(str(iso_day)[:10], "%Y-%m-%d")
    except ValueError:
        return str(iso_day or "")
    jy, jm, jd = gold_shop._g2j(d.year, d.month, d.day)
    text = "%04d/%02d/%02d" % (jy, jm, jd)
    return text.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def feature_on(session=None):
    return gold_shop.release_on("pro_billing", session)


def badge_on(session=None):
    return gold_shop.release_on("pro_badge", session)


# ── settings the admin owns ─────────────────────────────────────────────────


def meta_get(key, default=None):
    row = db().execute("SELECT value FROM bl_meta WHERE key=?", (key,)).fetchone()
    return _j(row["value"], default) if row else default


def meta_put(key, value, c=None):
    sql = ("INSERT INTO bl_meta(key,value,updated_at) VALUES(?,?,?) "
           "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
           "updated_at=excluded.updated_at")
    args = (key, json.dumps(value, ensure_ascii=False), now_iso())
    if c is not None:
        c.execute(sql, args)
        return
    with _tx() as cx:
        cx.execute(sql, args)


def prices():
    raw = meta_get("prices", {}) or {}
    out = {}
    for plan in PLANS:
        n = raw.get(plan)
        out[plan] = int(n) if isinstance(n, (int, float)) and n >= 1000 else None
    return out


def _parse_toman(value):
    raw = re.sub(r"[^\d۰-۹٠-٩]", "", str(value if value is not None else ""))
    raw = raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
                                      "01234567890123456789"))
    return int(raw) if raw else None


def _parse_prices(body, current):
    out = dict(current)
    for plan in PLANS:
        if plan not in (body or {}):
            continue
        n = _parse_toman(body.get(plan))
        if n is None:
            out[plan] = None
            continue
        if n < 10000 or n > 10_000_000_000:
            raise GoldError("قیمت پلن %s باید بین ۱۰ هزار و ۱۰ میلیارد تومان باشد."
                            % PLAN_FA[plan])
        out[plan] = n
    return out


def set_prices(body):
    """The three toman prices. Empty means «not for sale yet».

    `body["offers"]`, when present, is checked against the NEW prices and
    written in the same transaction: an offer is only ever «X instead of the
    price», so the two cannot be saved half and half."""
    body = body or {}
    current = prices()
    out = _parse_prices(body, current)
    offers_before = offers_raw()
    offers_after = _parse_offers(body["offers"], out, offers_before) \
        if isinstance(body.get("offers"), dict) else None
    with _tx() as c:
        meta_put("prices", out, c)
        _event(c, "prices", detail={"before": current, "after": out})
        if offers_after is not None:
            meta_put(OFFERS_KEY, offers_after, c)
            _event(c, "offers", detail={"before": offers_before, "after": offers_after})
    return out


# ── «آفر ویژه» ──────────────────────────────────────────────────────────────
#
# Mohsen, 2026-09-14: «یه تیکی باشه … قیمت اصلی فلان قدر هست که با آفر میشه
# فلان قدر. یک زمان‌بندی هم براش … من هم بتونم زمان آفر رو قابل نمایش بذارم
# هم نگذارم.» One optional offer per plan, starting the moment it is saved
# and ending at a Tehran date and minute. An offer is never a second price
# list: it is always «this, instead of the plan's price», so it stops applying
# by itself the moment the price under it stops being higher.
#
# Where it applies: only in a process that runs `pro_hub` — the build that can
# SHOW it. The published build before that update draws no offer, so it must
# not charge one either; the buyer pays what the page said.
#
# What it costs after it ends: nothing changes for an invoice made during it.
# The price is locked into the invoice when it is made (a crypto quote for its
# thirty minutes, a card invoice for its day), exactly like any other price.

OFFERS_KEY = "offers"
OFFER_TITLE_MAX = 40
OFFER_MAX_DAYS = 366
OFFER_BROADCAST_KEY = "offer_broadcast"
OFFER_AUDIENCE = "billing:offer"


def offers_raw():
    raw = meta_get(OFFERS_KEY, {}) or {}
    return raw if isinstance(raw, dict) else {}


def _offer_end_ts(date_text, time_text):
    """«2026-09-20» + «23:30», Tehran → server seconds. None if unreadable."""
    try:
        day = datetime.strptime(str(date_text or "")[:10], "%Y-%m-%d").date()
        hh, mm = (int(x) for x in str(time_text or "").strip()[:5].split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        return datetime(day.year, day.month, day.day, hh, mm, tzinfo=TEHRAN_TZ).timestamp()
    except (TypeError, ValueError):
        return None


def _parse_offers(body, base_prices, before, now=None):
    now = _now() if now is None else now
    out = {}
    for plan in PLANS:
        prev = before.get(plan) if isinstance(before.get(plan), dict) else {}
        o = body.get(plan) if isinstance(body.get(plan), dict) else None
        if o is None:
            if prev:
                out[plan] = prev
            continue
        on = bool(o.get("on"))
        price = _parse_toman(o.get("price"))
        title = re.sub(r"\s+", " ", _s(o.get("title"), 120)).strip()[:OFFER_TITLE_MAX]
        ends = _offer_end_ts(o.get("end_date"), o.get("end_time"))
        rec = {"on": on, "price": price, "title": title, "timer": bool(o.get("timer")),
               "ends_ts": ends or 0,
               "end_date": _s(o.get("end_date"), 10) if ends else "",
               "end_time": _s(o.get("end_time"), 5) if ends else "",
               "saved_at": now_iso()}
        if on:
            fa = PLAN_FA[plan]
            base = base_prices.get(plan)
            if not base:
                raise GoldError("برای آفر پلن %s، اول قیمت اصلی همین پلن را بنویس." % fa)
            if price is None:
                raise GoldError("قیمت آفر پلن %s را بنویس." % fa)
            if price < 10000:
                raise GoldError("قیمت آفر پلن %s دست‌کم ۱۰ هزار تومان است." % fa)
            if price >= base:
                raise GoldError("قیمت آفر پلن %s باید کمتر از قیمت اصلی آن باشد." % fa)
            if not ends:
                raise GoldError("تاریخ و ساعت پایان آفر پلن %s را انتخاب کن." % fa)
            if ends <= now + 60:
                raise GoldError("زمان پایان آفر پلن %s گذشته است؛ یک زمان در آینده انتخاب کن." % fa)
            if ends > now + OFFER_MAX_DAYS * 86400:
                raise GoldError("آفر پلن %s حداکثر یک سال می‌تواند باز بماند." % fa)
            if not (prev.get("on") and prev.get("price") == price
                    and float(prev.get("ends_ts") or 0) == ends):
                rec["started_at"] = now_iso()
            else:
                rec["started_at"] = prev.get("started_at") or now_iso()
        out[plan] = rec
    return out


def _offer_pct(base, price):
    return max(1, int(round((base - price) * 100.0 / base)))


def offers_admin(now=None):
    """Every plan's offer as the console shows it — including the ones that
    are off, ended, or no longer below a price that has since changed."""
    now = _now() if now is None else now
    base, raw = prices(), offers_raw()
    out = {}
    for plan in PLANS:
        o = raw.get(plan)
        o = dict(o) if isinstance(o, dict) else {}
        b, price, ends = base.get(plan), o.get("price"), float(o.get("ends_ts") or 0)
        if not o.get("on"):
            status = "off"
        elif not b or not price or price >= b:
            status = "invalid"
        elif ends <= now:
            status = "ended"
        else:
            status = "active"
        o.update({"status": status, "was": b,
                  "pct": _offer_pct(b, price) if b and price and price < b else 0,
                  "seconds_left": max(0, int(ends - now)) if ends else 0})
        out[plan] = o
    return out


def active_offers(now=None):
    return {plan: {"price": o["price"], "was": o["was"], "pct": o["pct"],
                   "save": o["was"] - o["price"], "ends_ts": o["ends_ts"],
                   "timer": bool(o.get("timer")), "title": o.get("title") or ""}
            for plan, o in offers_admin(now).items() if o["status"] == "active"}


def offers_live(session=None, now=None):
    """The offers THIS process may show and charge — none before `pro_hub`."""
    if not gold_shop.release_on("pro_hub", session):
        return {}
    return active_offers(now)


def price_now(plan, session=None, now=None):
    """(what a buyer pays for `plan` this second, the offer behind it or None)."""
    offer = offers_live(session, now).get(plan)
    if offer:
        return offer["price"], offer
    return prices().get(plan), None


JMONTH_FA = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
             "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")


def _offer_end_fa(ts):
    """«۲۵ شهریور ساعت ۲۳:۰۰» — the way a shopkeeper says a deadline."""
    local = datetime.fromtimestamp(float(ts), TEHRAN_TZ)
    _jy, jm, jd = gold_shop._g2j(local.year, local.month, local.day)
    text = "%d %s ساعت %02d:%02d" % (jd, JMONTH_FA[jm - 1], local.hour, local.minute)
    return text.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _offer_run(active):
    """One name for «this set of offers»: the same offers re-saved are the same
    run, a new price or a new end is a new one — and may be announced again."""
    return "|".join("%s:%s:%d" % (plan, o["price"], int(o["ends_ts"]))
                    for plan, o in sorted(active.items()))


def offer_recipients():
    """Every open account that could still buy: everyone but a lifetime one."""
    out = []
    for row in gold_shop.db().execute(
            "SELECT id, plan, plan_until, active FROM gs_user").fetchall():
        if "active" in row.keys() and not row["active"]:
            continue
        if _is_lifetime(row):
            continue
        out.append(int(row["id"]))
    return out


def offer_broadcast_draft(now=None):
    """What «ارسال اعلان آفر» would send right now, or None with no offer."""
    active = active_offers(now)
    if not active:
        return None
    plans = [p for p in PLANS if p in active]
    names = [PLAN_FA[p] for p in plans]
    top = max(o["pct"] for o in active.values())
    title = next((active[p]["title"] for p in plans if active[p]["title"]), "") \
        or "آفر ویژهٔ عیار پرو"
    if len(plans) == 1:
        what = "پلن %s با %s٪ تخفیف" % (names[0], _fa(top))
    else:
        what = "پلن‌های %s و %s تا %s٪ تخفیف" % ("، ".join(names[:-1]), names[-1], _fa(top))
    if all(active[p]["timer"] for p in plans):
        when = "فقط تا " + _offer_end_fa(min(active[p]["ends_ts"] for p in plans))
    else:
        when = "فرصت محدود"
    sent = meta_get(OFFER_BROADCAST_KEY, {}) or {}
    run = _offer_run(active)
    return {"run": run, "title": "🔥 " + title, "body": "%s؛ %s" % (what, when),
            "count": len(offer_recipients()),
            "sent": sent if sent.get("run") == run and sent.get("done") else None}


def offer_broadcast(body, actor="admin"):
    """Announce the running offer to every shop that could buy it — once per run.

    One notice with many recipients, pushed like any other notice (each
    person's own switch respected). Written «sending» before a single row goes
    out, so a second tap — or a second admin — cannot send it twice."""
    body = body or {}
    draft = offer_broadcast_draft()
    if not draft:
        raise GoldError("هیچ آفر فعالی نیست که اعلانش فرستاده شود.")
    if _s(body.get("run"), 400) != draft["run"]:
        raise GoldError("آفرها همین حالا عوض شده‌اند؛ صفحه را ببین و دوباره بفرست.")
    title = re.sub(r"\s+", " ", _s(body.get("title"), 120)).strip() or draft["title"]
    text = str(body.get("body") or "").strip()[:600] or draft["body"]
    with _tx() as c:
        prev = meta_get(OFFER_BROADCAST_KEY, {}) or {}
        if prev.get("run") == draft["run"] and (prev.get("done") or
                                                _now() - float(prev.get("at") or 0) < 120):
            raise GoldError("اعلان همین آفر قبلاً فرستاده شده است.")
        meta_put(OFFER_BROADCAST_KEY, {"run": draft["run"], "at": _now(), "done": False}, c)
    try:
        users = offer_recipients()
        nid = gold_shop.offer_notification(users, title, text, OFFER_AUDIENCE)
    except Exception:
        meta_put(OFFER_BROADCAST_KEY, prev)
        raise
    record = {"run": draft["run"], "at": _now(), "done": True, "count": len(users),
              "notification": nid, "title": title, "body": text, "actor": actor,
              "sent_at": now_iso()}
    with _tx() as c:
        meta_put(OFFER_BROADCAST_KEY, record, c)
        _event(c, "offer_broadcast", detail=record)
    return record


def effective_prices(session=None, now=None, live=None):
    out = prices()
    for plan, offer in (offers_live(session, now) if live is None else live).items():
        out[plan] = offer["price"]
    return out


def _digits(value):
    return re.sub(r"\D", "", str(value or "").translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")))


def card_valid(number):
    """A 16-digit Iranian card number that passes the Luhn check."""
    n = _digits(number)
    if len(n) != 16:
        return False
    total = 0
    for i, ch in enumerate(n):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _iban(value):
    """Canonical Iranian IBAN stored beside the card in the same JSON."""
    raw = str(value or "").translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).upper()
    compact = re.sub(r"[^A-Z0-9]", "", raw)
    digits = _digits(compact)
    if not digits:
        return ""
    prefix = re.match(r"[A-Z]{2}", compact)
    return (prefix.group(0) if prefix else "IR") + digits


def iban_valid(value):
    """An Iranian 26-character IBAN with a valid ISO 13616 checksum."""
    value = _iban(value)
    if len(value) != 26 or not value.startswith("IR"):
        return False
    rearranged = value[4:] + "1827" + value[2:4]  # I=18, R=27
    return int(rearranged) % 97 == 1


def card():
    raw = meta_get("card", {}) or {}
    number = _digits(raw.get("number"))
    # Old settings have no `iban` key. They receive the initial configured
    # IBAN; once the console explicitly saves an empty one, it stays empty.
    iban = _iban(raw.get("iban") if "iban" in raw else DEFAULT_IBAN)
    holder = _s(raw.get("holder"), 80)
    card_ready = bool(number and card_valid(number))
    iban_ready = bool(iban and iban_valid(iban))
    return {"number": number, "iban": iban,
            "iban_grouped": " ".join(iban[i:i + 4] for i in range(0, len(iban), 4)),
            "holder": holder, "bank": _s(raw.get("bank"), 40),
            "card_ready": card_ready, "iban_ready": iban_ready,
            "ready": bool(holder and (card_ready or iban_ready)),
            "updated_at": raw.get("updated_at") or ""}


def set_card(body):
    body = body or {}
    before = card()
    number = _digits(body.get("number") if "number" in body else before["number"])
    iban = _iban(body.get("iban") if "iban" in body else before["iban"])
    holder = _s(body.get("holder"), 80).strip()
    bank = _s(body.get("bank"), 40).strip()
    if number and not card_valid(number):
        raise GoldError("شمارهٔ کارت درست نیست؛ ۱۶ رقم و معتبر.")
    if iban and not iban_valid(iban):
        raise GoldError("شمارهٔ شبا درست نیست؛ IR و ۲۴ رقم معتبر.")
    if (number or iban) and not holder:
        raise GoldError("نام صاحب حساب را هم بنویس؛ خریدار باید ببیند به چه کسی می‌پردازد.")
    value = {"number": number, "iban": iban, "holder": holder, "bank": bank,
             "updated_at": now_iso()}
    with _tx() as c:
        meta_put("card", value, c)
        _event(c, "card", detail={"last4": number[-4:] if number else "",
                                  "iban_last4": iban[-4:] if iban else ""})
    return card()


def card_public(snapshot):
    number = _digits((snapshot or {}).get("number"))
    iban = _iban((snapshot or {}).get("iban"))
    return {"number": number,
            "grouped": " ".join(number[i:i + 4] for i in range(0, len(number), 4)),
            "iban": iban,
            "iban_grouped": " ".join(iban[i:i + 4] for i in range(0, len(iban), 4)),
            "holder": (snapshot or {}).get("holder") or "",
            "bank": (snapshot or {}).get("bank") or ""}


# ── credit ──────────────────────────────────────────────────────────────────


def credit_balance(user_id, c=None):
    c = c or db()
    row = c.execute("SELECT COALESCE(SUM(amount),0) s FROM bl_credit WHERE user_id=?",
                    (int(user_id),)).fetchone()
    return int(row["s"] or 0)


def credit_held(user_id, c=None):
    """Credit promised to invoices still open — not spendable twice."""
    c = c or db()
    marks = ",".join("?" * len(OPEN_STATES))
    row = c.execute(
        "SELECT COALESCE(SUM(credit_used),0) s FROM bl_invoice WHERE user_id=? "
        "AND status IN (%s)" % marks, (int(user_id),) + OPEN_STATES).fetchone()
    return int(row["s"] or 0)


def credit_available(user_id, c=None):
    return max(0, credit_balance(user_id, c) - credit_held(user_id, c))


def add_credit(c, user_id, amount, kind, invoice_id=None, note="", ukey=None,
               actor="system"):
    """Write one credit row inside the caller's transaction. Idempotent on ukey."""
    amount = int(amount)
    if amount == 0:
        return False
    try:
        c.execute(
            "INSERT INTO bl_credit(user_id,amount,kind,invoice_id,note,ukey,actor,"
            "created_at) VALUES(?,?,?,?,?,?,?,?)",
            (int(user_id), amount, kind, invoice_id, _s(note, 200), ukey,
             actor, now_iso()))
    except sqlite3.IntegrityError:
        return False
    return True


def admin_adjust_credit(user_id, body, actor="admin"):
    """A manual correction by the admin, signed and explained."""
    raw = str((body or {}).get("amount") or "").strip()
    sign = -1 if raw.startswith(("-", "−")) else 1
    amount = sign * int(_digits(raw) or 0)
    if not amount:
        raise GoldError("مبلغ اعتبار را بنویس.")
    if abs(amount) > 10_000_000_000:
        raise GoldError("این مبلغ از سقف مجاز بیشتر است.")
    if not gold_shop.user_row(user_id):
        raise GoldError("این حساب پیدا نشد.")
    note = _s((body or {}).get("note"), 200)
    with _tx() as c:
        if amount < 0 and credit_available(user_id, c) + amount < 0:
            raise GoldError("اعتبار قابل‌برداشت این حساب کمتر از این مبلغ است.")
        add_credit(c, user_id, amount, "manual", note=note, actor=actor)
        _event(c, "credit_manual", user_id=user_id,
               detail={"amount": amount, "note": note})
    return credit_available(user_id)


# ── events & notices ────────────────────────────────────────────────────────

#: Which events Mohsen hears about in the bot.
TG_EVENTS = {"crypto_paid", "receipt_auto", "receipt_queued", "receipt_rejected",
             "wrong_asset", "lifetime_extra", "invoice_failed",
             "auto_activated", "late_credit"}


def _event(c, kind, user_id=None, invoice_id=None, receipt_id=None, detail=None):
    c.execute(
        "INSERT INTO bl_event(kind,user_id,invoice_id,receipt_id,detail,tg,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (kind, user_id, invoice_id, receipt_id,
         json.dumps(detail or {}, ensure_ascii=False),
         "pending" if kind in TG_EVENTS else "skip", now_iso()))


def _notify(user_id, title, body, invoice_id=None):
    """A notice for the buyer. Never allowed to break the money path."""
    try:
        gold_shop.billing_notification(
            user_id, title, body,
            ref=("inv:%d" % invoice_id) if invoice_id else "")
    except Exception:
        pass


def _once(c, user_id, kind, ref):
    try:
        c.execute("INSERT INTO bl_notice(user_id,kind,ref,created_at) VALUES(?,?,?,?)",
                  (int(user_id), kind, str(ref), now_iso()))
        return True
    except sqlite3.IntegrityError:
        return False


# ── who may buy ─────────────────────────────────────────────────────────────


def _buyer(session):
    s = session or {}
    if s.get("admin") or s.get("viewing"):
        raise GoldError("خرید اشتراک فقط از حساب خودِ مغازه‌دار ممکن است.")
    uid = int(s.get("owner") or 0)
    if uid <= 0:
        raise GoldError("اول وارد حساب شو.")
    row = gold_shop.user_row(uid)
    if not row:
        raise GoldError("این حساب پیدا نشد.")
    if "active" in row.keys() and not row["active"]:
        raise GoldError("دسترسی این حساب بسته است.")
    return uid, row


def _is_lifetime(row):
    return ((row["plan"] or "").lower() == "pro") and not (row["plan_until"] or "")


def _user_flags(user_id, c=None):
    c = c or db()
    row = c.execute("SELECT * FROM bl_user WHERE user_id=?", (int(user_id),)).fetchone()
    return {"revokes": int(row["revokes"]) if row else 0,
            "card_blocked": bool(row["card_blocked"]) if row else False}


# ── invoices ────────────────────────────────────────────────────────────────


def _day():
    return tehran_today().isoformat()


def _requests_today(c, user_id):
    return int(c.execute(
        "SELECT COUNT(*) n FROM bl_invoice WHERE user_id=? AND day=? "
        "AND method IN ('crypto','card')", (int(user_id), _day())).fetchone()["n"])


def _open_count(c, user_id):
    marks = ",".join("?" * len(OPEN_STATES))
    return int(c.execute(
        "SELECT COUNT(*) n FROM bl_invoice WHERE user_id=? AND status IN (%s)" % marks,
        (int(user_id),) + OPEN_STATES).fetchone()["n"])


def _unique_amount(c, due):
    """«سه رقم آخر مبلغ هر فاکتور تصادفی شود» — always DOWN from the price.

    Unique among card invoices that are still open, so the admin's bank SMS
    points at exactly one of them."""
    marks = ",".join("?" * len(OPEN_STATES))
    taken = {int(r["pay_toman"]) for r in c.execute(
        "SELECT pay_toman FROM bl_invoice WHERE method='card' AND status IN (%s)"
        % marks, OPEN_STATES)}
    room = max(1, min(999, due - 1))
    for _ in range(60):
        candidate = due - (secrets.randbelow(room) + 1)
        if candidate not in taken and candidate > 0:
            return candidate
    raise GoldError("همین حالا نمی‌شود مبلغ یکتا ساخت؛ چند دقیقهٔ دیگر دوباره امتحان کن.")


def create_invoice(session, body):
    """One purchase request. Crypto waits for the worker; card and credit don't."""
    uid, row = _buyer(session)
    body = body or {}
    plan = _s(body.get("plan"), 16)
    method = _s(body.get("method"), 16)
    if plan not in PLANS:
        raise GoldError("پلن را انتخاب کن.")
    if _is_lifetime(row):
        raise GoldError("حساب تو همین حالا عیار پرو دائمی است؛ خریدی لازم نیست.")
    price, offer = price_now(plan, session)
    if not price:
        raise GoldError("قیمت این پلن هنوز اعلام نشده است.")
    if method not in ("crypto", "card", "credit"):
        raise GoldError("روش پرداخت را انتخاب کن.")
    asset = None
    if method == "crypto":
        asset = ASSET.get(_s(body.get("asset"), 20))
        if not asset:
            raise GoldError("ارز و شبکه را انتخاب کن.")
    snapshot = None
    if method == "card":
        snapshot = card()
        if not snapshot["ready"]:
            raise GoldError("پرداخت کارت به کارت و شبا هنوز راه‌اندازی نشده است.")
    now = _now()
    stamp = now_iso()
    with _tx() as c:
        if method == "card" and _user_flags(uid, c)["card_blocked"]:
            raise GoldError("پرداخت کارت و شبا برای این حساب بسته است؛ "
                            "با رمزارز پرداخت کن.")
        available = credit_available(uid, c)
        use = min(available, price)
        due = price - use
        if method == "credit":
            if due > 0:
                raise GoldError("اعتبار تو برای این پلن کافی نیست.")
        elif due <= 0:
            raise GoldError("اعتبار تو کل قیمت را می‌پوشاند؛ «فعال‌سازی با اعتبار» را بزن.")
        if method in ("crypto", "card"):
            if _open_count(c, uid) >= OPEN_MAX:
                raise GoldError("دو فاکتور باز داری؛ اول یکی را تمام یا لغو کن.")
            if _requests_today(c, uid) >= INVOICE_DAILY_MAX:
                raise GoldError("امروز %s فاکتور ساخته‌ای؛ فردا دوباره امتحان کن."
                                % _fa(INVOICE_DAILY_MAX))
        pay = 0
        status = "creating"
        expires = 0.0
        if method == "card":
            if due < MIN_CARD_TOMAN:
                raise GoldError("مبلغ باقی کمتر از ۱۰ هزار تومان است؛ با رمزارز پرداخت کن.")
            pay = _unique_amount(c, due)
            status, expires = "open", now + CARD_TTL
        elif method == "credit":
            status = "approved"
        cur = c.execute(
            "INSERT INTO bl_invoice(user_id,plan,method,status,price_toman,credit_used,"
            "due_toman,pay_toman,asset,card_json,day,created_at,created_ts,expires_ts,"
            "updated_at,offer_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, plan, method, status, price, use, due, pay,
             asset["key"] if asset else "",
             json.dumps(snapshot or {}, ensure_ascii=False), _day(), stamp, now,
             expires, stamp,
             json.dumps({"was": offer["was"], "pct": offer["pct"],
                         "title": offer["title"], "ends_ts": offer["ends_ts"]},
                        ensure_ascii=False) if offer else ""))
        inv_id = cur.lastrowid
        _event(c, "invoice_created", user_id=uid, invoice_id=inv_id,
               detail={"plan": plan, "method": method, "price": price,
                       "credit": use, "asset": asset["key"] if asset else "",
                       "offer": bool(offer)})
    if method == "card":
        _notify(uid, "فاکتور کارت و شبا آماده است", PENDING_NOTICE, inv_id)
    if method == "credit":
        apply_payment(inv_id, source="credit")
    _kick_worker()
    return invoice_view(session, inv_id)


def cancel_invoice(session, invoice_id):
    uid, _row = _buyer(session)
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=? AND user_id=?",
                        (int(invoice_id), uid)).fetchone()
        if not inv:
            raise GoldError("این فاکتور پیدا نشد.")
        if inv["status"] == "reviewing":
            raise GoldError("رسید این فاکتور در حال بررسی است؛ تا روشن شدنش صبر کن.")
        if inv["status"] == "confirming":
            raise GoldError("واریز شما دریافت شده و در حال تأیید است؛ این فاکتور لغو نمی‌شود.")
        if inv["status"] not in ("creating", "open"):
            raise GoldError("این فاکتور دیگر باز نیست.")
        chain = _j(inv["chain_json"], {})
        if inv["method"] == "crypto" and any(int(v or 0) for v in
                                            (chain.get("window") or {}).values()):
            raise GoldError("واریزی روی این فاکتور دیده شده؛ لغو نمی‌شود.")
        c.execute("UPDATE bl_invoice SET status='cancelled', closed_at=?, updated_at=? "
                  "WHERE id=?", (now_iso(), now_iso(), inv["id"]))
        _event(c, "invoice_cancelled", user_id=uid, invoice_id=inv["id"])
    return invoice_view(session, invoice_id)


STATUS_FA = {
    "creating": "در حال ساخت آدرس",
    "open": "در انتظار پرداخت",
    "confirming": "در حال بررسی نهایی",
    "reviewing": "در حال بررسی نهایی",
    "applying": "در حال فعال‌سازی",
    "paid": "پرداخت‌شده",
    "expired": "منقضی",
    "cancelled": "لغوشده",
    "failed": "ناموفق",
    "revoked": "باطل‌شده",
    "held": "در حال بررسی",
}

# Mohsen's labels (the console, error messages to him). The buyer gets
# RECEIPT_PUBLIC below: which road a receipt took is not theirs to see.
RECEIPT_FA = {
    "pending_ai": "در حال بررسی",
    "queued": "در صف بررسی مدیر",
    "auto_approved": "تأیید شد",
    "approved": "تأیید شد",
    "rejected": "تأیید نشد",
    "revoked": "باطل شد",
}

RECEIPT_PUBLIC = {
    "pending_ai": ("reviewing", "در حال بررسی"),
    "queued": ("reviewing", "در حال بررسی"),
    "auto_approved": ("approved", "تأیید شد"),
    "approved": ("approved", "تأیید شد"),
    "rejected": ("rejected", "رسید شما تأیید نشد"),
    "revoked": ("revoked", "باطل شد"),
}

PENDING_NOTICE = "شما یک پرداخت معلق دارید!"
ACTIVATED_TITLE = "تبریک! 🥳 عیار پرو شما فعال شد"
ACTIVATED_BODY = "عیار در دست شماست؛ همهٔ امکانات پرو از همین حالا باز است."


def activated_body(plan, new_until=""):
    """The push/bell line, with the date the days now run to."""
    if plan == "lifetime" or not new_until:
        return "عیار در دست شماست؛ همهٔ امکانات پرو برای همیشه باز است."
    return ("عیار در دست شماست؛ همهٔ امکانات پرو تا %s باز است."
            % jalali_text(new_until))
RECEIPT_REJECTED_TITLE = "رسید شما تأیید نشد"


def _dec_str(value, places):
    q = Decimal(1).scaleb(-places)
    text = format(Decimal(value).quantize(q), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _raw_to_units(raw, decimals):
    return Decimal(int(raw or 0)).scaleb(-int(decimals))


def invoice_public(inv, c=None):
    c = c or db()
    now = _now()
    status = inv["status"]
    out = {
        "id": inv["id"], "plan": inv["plan"], "plan_fa": PLAN_FA.get(inv["plan"], ""),
        "method": inv["method"], "status": status,
        "price_toman": inv["price_toman"], "credit_used": inv["credit_used"],
        "due_toman": inv["due_toman"], "created_at": inv["created_at"],
        "paid_at": inv["paid_at"],
        # `error` doubles as Mohsen's note on a held invoice («حساب از قبل
        # دائمی بود»); only a failed invoice's error is written for the buyer.
        "error": inv["error"] if status == "failed" else "",
        "server_ts": now,
    }
    if inv["expires_ts"]:
        out["expires_ts"] = inv["expires_ts"]
        out["seconds_left"] = max(0, int(inv["expires_ts"] - now))
        # How long the whole window is, so a clock can be drawn as a fraction.
        out["window_seconds"] = CARD_TTL if inv["method"] == "card" else CRYPTO_TTL
    if status in ("open", "creating") and inv["expires_ts"] and now > inv["expires_ts"]:
        # Not written yet by a sweep; the buyer is still told the truth.
        status = out["status"] = "expired" if inv["method"] == "card" else status
    if (status == "creating" and now - float(inv["created_ts"]) > CREATE_TIMEOUT
            and not inv["claimed_ts"]):
        # Nobody picked it up — the main container may be down, and the sweep
        # that would say so runs there too. The customer site says it itself.
        status = out["status"] = "failed"
        out["error"] = ("ساخت آدرس پرداخت همین حالا ممکن نشد؛ کمی بعد دوباره امتحان کن "
                        "یا با کارت و شبا پرداخت کن.")
    out["status_fa"] = STATUS_FA.get(status, status)
    offer = _j(inv["offer_json"], {}) if "offer_json" in inv.keys() else {}
    if offer.get("was"):
        out["offer"] = {"was": int(offer["was"]), "pct": int(offer.get("pct") or 0),
                        "title": offer.get("title") or ""}
    applied = _j(inv["applied_json"], {})
    if applied:
        out["new_until"] = applied.get("new_until", "")
        if applied.get("days"):
            out["days_added"] = int(applied["days"])
    if inv["method"] == "crypto":
        a = ASSET.get(inv["asset"]) or {}
        chain = _j(inv["chain_json"], {})
        out.update({
            "asset": inv["asset"], "symbol": a.get("symbol", ""),
            "asset_title": a.get("title", ""), "network": a.get("network", ""),
            "network_fa": a.get("network_fa", ""), "confirm_fa": a.get("confirm_fa", ""),
            "address": inv["address"], "amount": inv["due_amount"],
            "usd": inv["due_usd"], "rate_toman": inv["rate_toman"],
        })
        if inv["due_raw"] and a:
            due = int(inv["due_raw"])
            got = int(chain.get("progress_raw") or 0)
            seen = int(chain.get("seen_raw") or 0)
            out["received"] = _dec_str(_raw_to_units(min(got, due) if status != "paid"
                                                     else got, a["decimals"]), a["shown"])
            out["remaining"] = _dec_str(_raw_to_units(max(0, due - got), a["decimals"]),
                                        a["shown"])
            out["pending"] = seen > got
            # All of it is on its way (not just a part): the buyer can stop
            # watching the clock and be told the account will extend itself.
            out["pending_full"] = seen > got and seen >= due
            # Part of the price has CONFIRMED and the rest has not been sent.
            out["partial"] = status == "open" and 0 < got < due and seen <= got
            if status == "open" and out["pending"]:
                # «در انتظار پرداخت» for an invoice that has been paid read as
                # «it did not arrive»; it is waiting for its confirmation.
                out["status_fa"] = STATUS_FA["confirming"]
            elif out["partial"]:
                out["status_fa"] = "در انتظار باقی مبلغ"
    if inv["method"] == "card":
        out["pay_toman"] = inv["pay_toman"]
        out["card"] = card_public(_j(inv["card_json"], {}))
        # Outcome only. `reason` carries the model's findings, a retry's
        # exception text and «مدیر … تأیید نکرد» — all of it Mohsen's.
        out["receipts"] = [
            {"id": r["id"],
             "status": RECEIPT_PUBLIC.get(r["status"], ("reviewing", ""))[0],
             "status_fa": RECEIPT_PUBLIC.get(r["status"], ("", "در حال بررسی"))[1],
             "created_at": r["created_at"]}
            for r in c.execute("SELECT id, status, created_at FROM bl_receipt "
                               "WHERE invoice_id=? ORDER BY id DESC", (inv["id"],))]
    return out


def invoice_view(session, invoice_id):
    s = session or {}
    uid = int(s.get("owner") or -1)
    row = db().execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
    if not row or (row["user_id"] != uid and not s.get("admin")):
        raise GoldError("این فاکتور پیدا نشد.")
    return invoice_public(row)


def client_state(session):
    """What the app needs to draw the plan card and the checkout. Cheap."""
    s = session or {}
    live = offers_live(s)
    if s.get("admin") or s.get("viewing"):
        return {"enabled": True, "buyer": False, "prices": effective_prices(s, live=live),
                "offers": live, "assets": _assets_public(),
                "card_ready": card()["ready"], "server_ts": _now()}
    uid = int(s.get("owner") or 0)
    c = db()
    marks = ",".join("?" * len(OPEN_STATES))
    open_rows = c.execute(
        "SELECT * FROM bl_invoice WHERE user_id=? AND status IN (%s) ORDER BY id DESC"
        % marks, (uid,) + OPEN_STATES).fetchall()
    history = c.execute(
        "SELECT * FROM bl_invoice WHERE user_id=? AND status IN "
        "('paid','revoked','held') ORDER BY id DESC LIMIT 12", (uid,)).fetchall()
    last = c.execute(
        "SELECT plan, paid_at FROM bl_invoice WHERE user_id=? AND status='paid' "
        "ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    flags = _user_flags(uid, c)
    requests = _requests_today(c, uid)
    receipts = int(c.execute("SELECT COUNT(*) n FROM bl_receipt WHERE user_id=? AND day=?",
                             (uid, _day())).fetchone()["n"])
    return {
        "enabled": True, "buyer": True,
        # What a buyer pays this second: an active «آفر ویژه» is already in
        # here, and `offers` says which plans it touched and what they were.
        "prices": effective_prices(s, live=live), "offers": live,
        "assets": _assets_public(),
        "card_ready": card()["ready"] and not flags["card_blocked"],
        "card_blocked": flags["card_blocked"],
        "credit": credit_available(uid, c),
        "open": [invoice_public(r, c) for r in open_rows],
        "history": [invoice_public(r, c) for r in history],
        "plan_key": last["plan"] if last else "",
        "last_paid_at": last["paid_at"] if last else "",
        "limits": {"open_left": max(0, OPEN_MAX - len(open_rows)),
                   "invoices_left": max(0, INVOICE_DAILY_MAX - requests),
                   "receipts_left": max(0, RECEIPT_DAILY_MAX - receipts)},
        "server_ts": _now(),
    }


def plan_summary(user_id):
    """The badge card's «پلن سالانه» — only knowable if it was bought here."""
    row = db().execute(
        "SELECT plan, paid_at FROM bl_invoice WHERE user_id=? AND status='paid' "
        "ORDER BY id DESC LIMIT 1", (int(user_id),)).fetchone()
    return {"plan_key": row["plan"] if row else "",
            "plan_fa": PLAN_FA.get(row["plan"], "") if row else "",
            "last_paid_at": row["paid_at"] if row else ""}


def _assets_public():
    return [{k: a[k] for k in ("key", "symbol", "title", "network", "network_fa",
                               "stable", "recommended", "confirm_fa")}
            for a in ASSETS]


# ── applying a payment ──────────────────────────────────────────────────────


def _later_purchases(c, user_id, invoice_id):
    return int(c.execute(
        "SELECT COUNT(*) n FROM bl_invoice WHERE user_id=? AND status='paid' AND id>?",
        (int(user_id), int(invoice_id))).fetchone()["n"])


def apply_payment(invoice_id, source="", receipt_id=None, detail=None):
    """Mark an invoice paid and give the shop its days. Safe to call twice.

    Two files are written — this DB and the ledger — so the order is what
    keeps it honest: the invoice is first marked `applying` together with the
    account as it stood, THEN the ledger is extended, THEN the invoice is
    marked `paid` with the record of what was done. A crash in the middle
    leaves an `applying` row that `recover_applying` can finish without ever
    extending an account twice.
    """
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
        if not inv:
            return None
        if inv["status"] not in PAYABLE_STATES:
            # `applying` included: somebody else is already on it, and the
            # crash path belongs to `recover_applying`, never to a second
            # caller racing the first.
            return inv["status"]
        user = gold_shop.user_row(inv["user_id"])
        if not user:
            c.execute("UPDATE bl_invoice SET status='held', error=?, updated_at=? WHERE id=?",
                      ("حساب خریدار پیدا نشد", now_iso(), inv["id"]))
            return "held"
        if _is_lifetime(user):
            # Paid for time on an account that already has all of it. The
            # money is real, so it is not thrown away and not guessed at:
            # Mohsen decides (Q5).
            c.execute("UPDATE bl_invoice SET status='held', error=?, updated_at=?, "
                      "paid_at=? WHERE id=?",
                      ("حساب از قبل دائمی بود", now_iso(), now_iso(), inv["id"]))
            _event(c, "lifetime_extra", user_id=inv["user_id"], invoice_id=inv["id"],
                   detail={"plan": inv["plan"], "price": inv["price_toman"],
                           "source": source})
            return "held"
        expect = {"prev_plan": (user["plan"] or "demo").lower(),
                  "prev_until": user["plan_until"] or "", "source": source,
                  "receipt_id": receipt_id}
        c.execute("UPDATE bl_invoice SET status='applying', applied_json=?, updated_at=? "
                  "WHERE id=?", (json.dumps({"expect": expect}), now_iso(), inv["id"]))
    applied = gold_shop.extend_plan_for_purchase(inv["user_id"], inv["plan"])
    applied.update({"source": source, "receipt_id": receipt_id})
    return _finish_paid(inv["id"], applied, detail)


def _finish_paid(invoice_id, applied, detail=None):
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
        c.execute("UPDATE bl_invoice SET status='paid', applied_json=?, paid_at=?, "
                  "closed_at=?, updated_at=? WHERE id=?",
                  (json.dumps(applied, ensure_ascii=False), now_iso(), now_iso(),
                   now_iso(), inv["id"]))
        if inv["credit_used"]:
            add_credit(c, inv["user_id"], -int(inv["credit_used"]), "spend",
                       invoice_id=inv["id"], note="خرید پلن %s" % PLAN_FA[inv["plan"]],
                       ukey="inv:%d:spend" % inv["id"])
        info = {"plan": inv["plan"], "method": inv["method"],
                "price": inv["price_toman"], "credit": inv["credit_used"],
                "new_until": applied.get("new_until", ""),
                "prev_until": applied.get("prev_until", "")}
        info.update(detail or {})
        same = c.execute(
            "SELECT COUNT(*) n FROM bl_invoice WHERE user_id=? AND plan=? AND status='paid' "
            "AND id<>? AND created_ts > ?",
            (inv["user_id"], inv["plan"], inv["id"], inv["created_ts"] - CARD_TTL)).fetchone()
        if same["n"]:
            info["second_for_plan"] = True
        _event(c, "paid", user_id=inv["user_id"], invoice_id=inv["id"], detail=info)
        if inv["method"] == "crypto":
            _event(c, "crypto_paid", user_id=inv["user_id"], invoice_id=inv["id"],
                   detail=info)
        if inv["source_invoice"]:
            _event(c, "auto_activated", user_id=inv["user_id"], invoice_id=inv["id"],
                   detail=dict(info, source_invoice=inv["source_invoice"]))
    _notify(inv["user_id"], ACTIVATED_TITLE,
            activated_body(inv["plan"], applied.get("new_until", "")), inv["id"])
    _mail_activated(inv, applied)
    return "paid"


def _mail_activated(inv, applied):
    """«عیار پرو فعال شد» to the buyer's inbox — once per invoice, off the
    money path (its own thread; a slow provider never holds a purchase)."""
    with _tx() as c:
        if not _once(c, inv["user_id"], "pro_mail", inv["id"]):
            return False

    def run():
        try:
            gold_shop.send_pro_activated_email(
                inv["user_id"], inv["plan"], applied.get("new_until", ""),
                int(inv["price_toman"] or 0), inv["id"])
        except Exception:
            pass
    threading.Thread(target=run, name="ayar-pro-mail", daemon=True).start()
    return True


def recover_applying():
    """Finish any purchase a crash left between the two files."""
    cutoff = datetime.fromtimestamp(_now() - RECOVER_AFTER, timezone.utc)
    rows = db().execute("SELECT * FROM bl_invoice WHERE status='applying'").fetchall()
    done = 0
    for inv in rows:
        try:
            if datetime.fromisoformat(inv["updated_at"]) > cutoff:
                continue
        except (TypeError, ValueError):
            continue
        state = _j(inv["applied_json"], {})
        expect = state.get("expect")
        if not expect:
            continue
        user = gold_shop.user_row(inv["user_id"])
        if not user:
            continue
        unchanged = ((user["plan"] or "demo").lower() == expect.get("prev_plan")
                     and (user["plan_until"] or "") == expect.get("prev_until"))
        if unchanged:
            applied = gold_shop.extend_plan_for_purchase(inv["user_id"], inv["plan"])
        else:
            applied = {"uid": inv["user_id"], "plan_key": inv["plan"],
                       "days": PLAN_DAYS.get(inv["plan"]),
                       "prev_plan": expect.get("prev_plan"),
                       "prev_until": expect.get("prev_until"),
                       "new_plan": "pro", "new_until": user["plan_until"] or "",
                       "applied_at": now_iso(), "recovered": True}
        applied.update({"source": expect.get("source"),
                        "receipt_id": expect.get("receipt_id")})
        _finish_paid(inv["id"], applied)
        done += 1
    return done


def revoke_invoice(invoice_id, actor="admin", reason=""):
    """«ابطال»: take back exactly this purchase's days; count it against the shop."""
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
        if not inv or inv["status"] != "paid":
            raise GoldError("فقط خریدی که فعال شده باطل می‌شود.")
        applied = _j(inv["applied_json"], {})
        later = _later_purchases(c, inv["user_id"], inv["id"])
        others = int(c.execute(
            "SELECT COUNT(*) n FROM bl_invoice WHERE user_id=? AND status='paid' AND id<>?",
            (inv["user_id"], inv["id"])).fetchone()["n"])
        first = c.execute(
            "SELECT applied_json FROM bl_invoice WHERE user_id=? AND status IN "
            "('paid','revoked') AND applied_json<>'' ORDER BY id LIMIT 1",
            (inv["user_id"],)).fetchone()
        origin = (_j(first["applied_json"], {}) if first else applied).get("prev_plan")
        back_to_demo = others == 0 and (origin or applied.get("prev_plan")) == "demo"
        c.execute("UPDATE bl_invoice SET status='revoked', note=?, updated_at=? WHERE id=?",
                  (_s(reason, 200), now_iso(), inv["id"]))
        if inv["credit_used"]:
            # The credit it spent comes back — it was the shop's own money.
            add_credit(c, inv["user_id"], int(inv["credit_used"]), "refund",
                       invoice_id=inv["id"], note="بازگشت اعتبار خرید باطل‌شده",
                       ukey="inv:%d:refund" % inv["id"])
        flags = c.execute("SELECT * FROM bl_user WHERE user_id=?",
                          (inv["user_id"],)).fetchone()
        revokes = (int(flags["revokes"]) if flags else 0) + 1
        blocked = 1 if revokes >= REVOKES_BLOCK_CARD else 0
        c.execute("INSERT INTO bl_user(user_id,revokes,card_blocked,updated_at) "
                  "VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                  "revokes=excluded.revokes, card_blocked=MAX(card_blocked, "
                  "excluded.card_blocked), updated_at=excluded.updated_at",
                  (inv["user_id"], revokes, blocked, now_iso()))
        _event(c, "revoked", user_id=inv["user_id"], invoice_id=inv["id"],
               detail={"actor": actor, "reason": reason, "revokes": revokes,
                       "card_blocked": bool(blocked)})
    result = gold_shop.revoke_plan_purchase(inv["user_id"], applied, later, back_to_demo)
    _notify(inv["user_id"], "خرید عیار پرو باطل شد",
            "رسید پرداخت این خرید تأیید نشد و روزهای آن از اشتراکت برداشته شد."
            + (" پرداخت کارت و شبا برای این حساب بسته شد؛ با رمزارز پرداخت کن."
               if blocked else ""), inv["id"])
    return {"revokes": revokes, "card_blocked": bool(blocked), "plan": result}


# ── crypto: the pure accounting (the worker only fetches) ───────────────────


def _primary_ids(asset):
    """The asset ids on the invoice's address that PAY it (not credit)."""
    if asset["stable"] and asset["chain"] == "bsc":
        return ["bsc:usdt", "bsc:usdc"]
    return ["%s:%s" % (asset["chain"], asset["token"] or "native")]


def quote_invoice(invoice_id, address, wallet_id, rate_toman, asset_usd):
    """Freeze the price: toman → dollars → units of the chosen asset. 30 minutes."""
    now = _now()
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
        if not inv or inv["status"] != "creating":
            return None
        asset = ASSET[inv["asset"]]
        rate = Decimal(str(rate_toman))
        usd = (Decimal(inv["due_toman"]) / rate).quantize(Decimal("0.01"),
                                                          rounding=ROUND_CEILING)
        if asset["stable"]:
            price = Decimal(1)
            units = usd
        else:
            price = Decimal(str(asset_usd))
            units = (usd / price).quantize(Decimal(1).scaleb(-asset["shown"]),
                                           rounding=ROUND_CEILING)
        raw = int(units.scaleb(asset["decimals"]))
        c.execute(
            "UPDATE bl_invoice SET status='open', address=?, wallet_id=?, rate_toman=?, "
            "asset_usd=?, due_usd=?, due_amount=?, due_raw=?, quoted_ts=?, expires_ts=?, "
            "watch_until_ts=?, next_scan_ts=?, updated_at=? WHERE id=?",
            (address, wallet_id, float(rate), float(price), _dec_str(usd, 2),
             _dec_str(units, asset["shown"]), str(raw), now, now + CRYPTO_TTL,
             now + CRYPTO_TTL + WATCH_SECONDS, now, now_iso(), inv["id"]))
        _event(c, "quoted", user_id=inv["user_id"], invoice_id=inv["id"],
               detail={"address": address, "usd": _dec_str(usd, 2),
                       "amount": _dec_str(units, asset["shown"]), "rate": float(rate)})
    _notify(inv["user_id"], "فاکتور رمزارزی آماده است", PENDING_NOTICE, inv["id"])
    return True


def claim_invoice(invoice_id):
    """The worker says «I am minting this one». False if it is not waiting."""
    with _tx() as c:
        cur = c.execute("UPDATE bl_invoice SET claimed_ts=? WHERE id=? AND status='creating'",
                        (_now(), int(invoice_id)))
        return cur.rowcount == 1


def fail_invoice(invoice_id, reason):
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
        if not inv or inv["status"] != "creating":
            return False
        c.execute("UPDATE bl_invoice SET status='failed', error=?, closed_at=?, "
                  "updated_at=? WHERE id=?",
                  ("ساخت آدرس پرداخت همین حالا ممکن نشد؛ کمی بعد دوباره امتحان کن "
                   "یا با کارت و شبا پرداخت کن.", now_iso(), now_iso(), inv["id"]))
        _event(c, "invoice_failed", user_id=inv["user_id"], invoice_id=inv["id"],
               detail={"reason": _s(reason, 300)})
    return True


def _toman(usd, rate):
    if usd is None or not rate:
        return 0
    return int((Decimal(usd) * Decimal(str(rate))).to_integral_value(rounding=ROUND_FLOOR))


def crypto_observe(invoice_id, latest, confirmed, meta, prices_now, toman_now, now=None):
    """Advance one crypto invoice by one scan. Pure bookkeeping; no network.

    `latest` / `confirmed`: {asset_id: raw} read at the chain tip and at the
    confirmation depth. `meta`: {asset_id: {"symbol", "decimals"}} for every
    recognised asset on the address. `prices_now`: {symbol: usd} right now;
    `toman_now`: toman per USDT right now.

    The rules, all of them Mohsen's:
      • money SEEN at the tip while the invoice is open belongs to the invoice
        and is valued at the locked quote, even when it confirms after the 30
        minutes (for up to CONFIRM_GRACE);
      • when confirmed in-window money reaches the price the invoice is paid,
        and whatever is above the price is toman credit at the locked quote;
      • at expiry, in-window money that fell short is credit at the locked quote;
      • anything confirmed beyond that — late money, or ANY other asset — is
        credit at the price of the moment it is noticed, plus a message to
        Mohsen; and when an unpaid invoice's credit reaches its plan's price,
        that plan is bought with it automatically.
    Every amount is accounted by raw level per asset, so running the same scan
    twice credits nothing twice.
    """
    now = now or _now()
    notices = []
    credits = []
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
        if (not inv or inv["method"] != "crypto" or not inv["due_raw"]
                or inv["status"] in ("applying", "creating")):
            return []
        asset = ASSET[inv["asset"]]
        chain = _j(inv["chain_json"], {})
        window = {k: int(v) for k, v in (chain.get("window") or {}).items()}
        taken = {k: int(v) for k, v in (chain.get("taken") or {}).items()}
        beyond = {k: int(v) for k, v in (chain.get("beyond") or {}).items()}
        prim = _primary_ids(asset)
        due = int(inv["due_raw"])
        status = inv["status"]
        progress = int(chain.get("progress_raw") or 0)
        expires = float(inv["expires_ts"])
        rate_locked = inv["rate_toman"]
        price_locked = Decimal(str(inv["asset_usd"] or 1))
        uid = inv["user_id"]

        def locked_toman(raw):
            units = _raw_to_units(raw, asset["decimals"])
            return _toman(units * price_locked, rate_locked)

        def now_toman(aid, raw):
            info = meta.get(aid) or {}
            symbol = info.get("symbol", "")
            units = _raw_to_units(raw, info.get("decimals", 0))
            if symbol in STABLE_SYMBOLS:
                usd = units
            elif prices_now.get(symbol):
                usd = units * Decimal(str(prices_now[symbol]))
            else:
                return None
            return _toman(usd, toman_now)

        def credit(kind, amount, aid, raw_level, fresh_raw):
            if amount <= 0:
                return
            info = meta.get(aid) or {"symbol": asset["symbol"], "decimals": asset["decimals"]}
            label = {"overpay": "اضافه‌پرداخت", "partial": "واریز ناقص",
                     "late": "واریز بعد از مهلت", "wrong_asset": "دارایی دیگر"}[kind]
            if add_credit(c, uid, amount, kind, inv["id"],
                          "%s روی فاکتور #%d" % (label, inv["id"]),
                          ukey="inv:%d:%s:%s:%d" % (inv["id"], kind, aid, raw_level)):
                credits.append({"kind": kind, "amount": amount, "asset": aid,
                                "symbol": info.get("symbol", ""),
                                "units": _dec_str(_raw_to_units(
                                    fresh_raw, info.get("decimals", 0)), 8)})

        live = status in ("open", "confirming")
        # 1. While open, what the tip shows is the buyer's claim on this invoice.
        if status == "open" and now <= expires + 90:
            for aid in prim:
                window[aid] = max(window.get(aid, 0), int(latest.get(aid, 0) or 0))
        # 2. Confirmed money inside the claim pays the invoice (or, once the
        #    invoice is paid, is overpayment at the SAME locked quote).
        for aid in prim:
            usable = min(int(confirmed.get(aid, 0) or 0), window.get(aid, 0))
            fresh = usable - taken.get(aid, 0)
            if fresh <= 0:
                continue
            taken[aid] = usable
            if live:
                progress += fresh
            elif status == "paid":
                credit("overpay", locked_toman(fresh), aid, usable, fresh)
            else:
                amount = now_toman(aid, fresh)
                if amount is not None:
                    credit("late", amount, aid, usable, fresh)
        new_status = status
        if live and progress >= due:
            new_status = "paying"
            if progress > due:
                credit("overpay", locked_toman(progress - due), prim[0], progress, progress - due)
        elif status == "open" and now > expires + 90:
            waiting = any(window.get(aid, 0) > taken.get(aid, 0) for aid in prim)
            new_status = "confirming" if (waiting and now <= expires + CONFIRM_GRACE) else "expired"
        elif status == "confirming":
            waiting = any(window.get(aid, 0) > taken.get(aid, 0) for aid in prim)
            if not waiting or now > expires + CONFIRM_GRACE:
                new_status = "expired"
        if new_status == "expired" and progress > 0:
            credit("partial", locked_toman(progress), prim[0], progress, progress)
        # 3. Beyond the claim: late money on the invoice's own asset, and every
        #    other asset — credited as soon as it is confirmed.
        for aid, raw in confirmed.items():
            raw = int(raw or 0)
            if aid in prim:
                if new_status in ("open", "confirming", "paying"):
                    continue
                base = max(beyond.get(aid, 0), window.get(aid, 0), taken.get(aid, 0))
                kind = "late"
            else:
                base = beyond.get(aid, 0)
                kind = "wrong_asset"
            fresh = raw - base
            if fresh <= 0:
                continue
            amount = now_toman(aid, fresh)
            if amount is None:
                notices.append(("unpriced", aid, fresh))
                continue
            beyond[aid] = raw
            credit(kind, amount, aid, raw, fresh)
        seen = sum(max(int(latest.get(aid, 0) or 0), window.get(aid, 0)) for aid in prim)
        if live and new_status in ("open", "confirming") and seen > int(chain.get("notified_seen") or 0) \
                and seen > progress:
            notices.append(("seen", seen))
            chain["notified_seen"] = seen
        if live and new_status in ("open", "confirming") and 0 < progress < due \
                and progress > int(chain.get("notified_short") or 0):
            notices.append(("short", due - progress))
            chain["notified_short"] = progress
        chain.update({"window": window, "taken": taken, "beyond": beyond,
                      "progress_raw": progress, "seen_raw": seen, "last_scan": now})
        store = status if new_status == "paying" else new_status
        closed = inv["closed_at"]
        if new_status == "expired" and status != "expired":
            closed = now_iso()
            _event(c, "invoice_expired", user_id=uid, invoice_id=inv["id"],
                   detail={"progress_raw": progress})
        c.execute("UPDATE bl_invoice SET status=?, chain_json=?, closed_at=?, updated_at=? "
                  "WHERE id=?", (store, json.dumps(chain), closed or "", now_iso(), inv["id"]))
        for cr in credits:
            if cr["kind"] in ("late", "wrong_asset"):
                _event(c, "late_credit" if cr["kind"] == "late" else "wrong_asset",
                       user_id=uid, invoice_id=inv["id"], detail=cr)
        plan_left = _dec_str(_raw_to_units(max(0, due - progress), asset["decimals"]),
                             asset["shown"])
    # Outside the transaction: the ledger write and the notices.
    if new_status == "paying":
        apply_payment(invoice_id, source="crypto")
    for n in notices:
        if n[0] == "short":
            _notify(uid, "مبلغ واریزی کمتر بود",
                    "هنوز %s %s دیگر به همان آدرس لازم است تا عیار پرو فعال شود."
                    % (plan_left, asset["symbol"]), invoice_id)
    labels = {"overpay": "اضافه‌پرداخت", "partial": "واریز ناقص",
              "late": "واریز بعد از مهلت", "wrong_asset": "دارایی دیگر"}
    for cr in credits:
        _notify(uid, "اعتبار ثبت شد",
                "%s تومان اعتبار (%s) به حساب عیار تو اضافه شد و روی خرید بعدی می‌نشیند."
                % (_fa(cr["amount"]), labels[cr["kind"]]), invoice_id)
    if credits and new_status in ("expired", "cancelled", "failed"):
        _auto_activate(invoice_id)
    return {"status": "paid" if new_status == "paying" else new_status,
            "credits": credits, "notices": notices, "progress_raw": progress}


def _auto_activate(invoice_id):
    """«اگر اعتبار به قیمت پلنِ همان فاکتور رسید، خودکار فعال شود»."""
    inv = db().execute("SELECT * FROM bl_invoice WHERE id=?", (int(invoice_id),)).fetchone()
    if not inv or inv["status"] not in ("expired", "cancelled", "failed"):
        return None
    user = gold_shop.user_row(inv["user_id"])
    if not user or _is_lifetime(user):
        return None
    price = int(inv["price_toman"])
    now = _now()
    with _tx() as c:
        if c.execute("SELECT 1 FROM bl_invoice WHERE source_invoice=?",
                     (inv["id"],)).fetchone():
            return None
        if credit_available(inv["user_id"], c) < price:
            return None
        cur = c.execute(
            "INSERT INTO bl_invoice(user_id,plan,method,status,price_toman,credit_used,"
            "due_toman,source_invoice,day,created_at,created_ts,updated_at) "
            "VALUES(?,?,'credit','approved',?,?,0,?,?,?,?,?)",
            (inv["user_id"], inv["plan"], price, price, inv["id"], _day(), now_iso(),
             now, now_iso()))
        new_id = cur.lastrowid
    return apply_payment(new_id, source="auto")


def activate_with_credit(session, body):
    body = dict(body or {})
    body["method"] = "credit"
    return create_invoice(session, body)


# ── card-to-card receipts ───────────────────────────────────────────────────

_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
)


def sniff_image(blob):
    for magic, mime, ext in _MAGIC:
        if blob.startswith(magic):
            return mime, ext
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "image/webp", "webp"
    if blob[4:8] == b"ftyp" and blob[8:12] in (b"heic", b"heix", b"mif1", b"heim",
                                              b"heis", b"msf1", b"hevc"):
        return "image/heic", "heic"
    return None, None


def picture_hash(blob):
    """A 64-bit difference hash, or '' when the picture cannot be decoded here.

    Only ever a HINT: two receipts from the same bank app share a layout, so a
    near match goes to Mohsen's queue — it is never a reason to refuse."""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(blob)).convert("L").resize((9, 8))
        px = list(img.getdata())
        bits = 0
        for y in range(8):
            for x in range(8):
                bits = (bits << 1) | (1 if px[y * 9 + x] > px[y * 9 + x + 1] else 0)
        return "%016x" % bits
    except Exception:
        return ""


def _hamming(a, b):
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except (TypeError, ValueError):
        return 64


def upload_receipt(session, invoice_id, blob):
    """Store one receipt photo for the worker to read. Checks what it can here."""
    uid, _row = _buyer(session)
    if not blob or len(blob) < RECEIPT_MIN_BYTES:
        raise GoldError("عکس رسید خوانده نشد.")
    if len(blob) > RECEIPT_MAX_BYTES:
        raise GoldError("عکس رسید باید کمتر از ۱۰ مگابایت باشد.")
    mime, ext = sniff_image(blob)
    if not mime:
        raise GoldError("فقط عکس (JPG، PNG، WebP یا HEIC) پذیرفته می‌شود.")
    digest = hashlib.sha256(blob).hexdigest()
    dhash = picture_hash(blob)
    now = _now()
    stamp = now_iso()
    with _tx() as c:
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=? AND user_id=?",
                        (int(invoice_id), uid)).fetchone()
        if not inv or inv["method"] != "card":
            raise GoldError("این فاکتور پیدا نشد.")
        if inv["status"] == "reviewing":
            raise GoldError("رسید قبلی این فاکتور هنوز در حال بررسی است.")
        if inv["status"] != "open" or now > inv["expires_ts"]:
            raise GoldError("این فاکتور دیگر باز نیست؛ فاکتور تازه بساز.")
        if _user_flags(uid, c)["card_blocked"]:
            raise GoldError("پرداخت کارت و شبا برای این حساب بسته است.")
        today_n = int(c.execute("SELECT COUNT(*) n FROM bl_receipt WHERE user_id=? AND day=?",
                                (uid, _day())).fetchone()["n"])
        if today_n >= RECEIPT_DAILY_MAX:
            raise GoldError("امروز %s رسید فرستاده‌ای؛ فردا دوباره امتحان کن."
                            % _fa(RECEIPT_DAILY_MAX))
        dup = c.execute("SELECT receipt_id FROM bl_fingerprint WHERE kind='sha256' AND value=?",
                        (digest,)).fetchone()
        cur = c.execute(
            "INSERT INTO bl_receipt(invoice_id,user_id,status,mime,size,sha256,dhash,day,"
            "created_at,created_ts,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (inv["id"], uid, "pending_ai", mime, len(blob), digest, dhash, _day(),
             stamp, now, stamp))
        rid = cur.lastrowid
        if dup:
            # Byte-for-byte a file we have seen. No model needs to look at it.
            c.execute("UPDATE bl_receipt SET status='rejected', reason=?, decided_at=?, "
                      "decided_by='system', updated_at=? WHERE id=?",
                      ("این عکس قبلاً یک بار فرستاده شده است.", stamp, stamp, rid))
            _event(c, "receipt_rejected", user_id=uid, invoice_id=inv["id"], receipt_id=rid,
                   detail={"reason": "duplicate_file", "first": dup["receipt_id"]})
            status = "rejected"
        else:
            folder = os.path.join(receipts_dir(), _day()[:7])
            os.makedirs(folder, exist_ok=True)
            name = "%d-%s.%s" % (rid, secrets.token_hex(8), ext)
            path = os.path.join(folder, name)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
            c.execute("INSERT OR IGNORE INTO bl_fingerprint(kind,value,receipt_id,created_at) "
                      "VALUES('sha256',?,?,?)", (digest, rid, stamp))
            c.execute("UPDATE bl_receipt SET file=?, updated_at=? WHERE id=?",
                      (os.path.relpath(path, receipts_dir()), stamp, rid))
            c.execute("UPDATE bl_invoice SET status='reviewing', updated_at=? WHERE id=?",
                      (stamp, inv["id"]))
            _event(c, "receipt_uploaded", user_id=uid, invoice_id=inv["id"], receipt_id=rid,
                   detail={"size": len(blob), "mime": mime})
            status = "pending_ai"
    if status == "rejected":
        _notify(uid, RECEIPT_REJECTED_TITLE, "", invoice_id)
    else:
        _kick_worker()
    return invoice_view(session, invoice_id)


def receipt_file(receipt_id):
    row = db().execute("SELECT * FROM bl_receipt WHERE id=?", (int(receipt_id),)).fetchone()
    if not row or not row["file"] or row["image_gone"]:
        return None, None
    root = os.path.realpath(receipts_dir())
    path = os.path.realpath(os.path.join(root, row["file"]))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        return None, None
    with open(path, "rb") as fh:
        return fh.read(), row["mime"]


# The receipt verdict. Deterministic rules over what the model READ — the
# model is never asked «should we accept this?», only «what does it say?».

_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _norm_tracking(value):
    v = re.sub(r"[^0-9A-Za-z]", "", str(value or "").translate(_FA_DIGITS)).upper()
    return v if len(v) >= 6 else ""


def _card_matches(seen, ours):
    """Visible digits of the destination against our card. None = not shown."""
    seen = str(seen or "").translate(_FA_DIGITS)
    marks = re.sub(r"[^0-9*xX•●\-]", "", seen)
    digits_only = re.sub(r"[^0-9*xX•●]", "", marks)
    if not re.search(r"\d", digits_only):
        return None
    if not _digits(ours):
        return False
    if len(digits_only) == 16:
        for a, b in zip(digits_only, ours):
            if a.isdigit() and a != b:
                return False
        return sum(ch.isdigit() for ch in digits_only) >= 4
    visible = re.sub(r"\D", "", digits_only)
    if len(visible) >= 4:
        # A masked number in an unusual shape: at least its ends must agree.
        tail = visible[-4:]
        head = visible[:4] if len(visible) >= 8 else ""
        if not ours.endswith(tail) or (head and not ours.startswith(head)):
            return False
        return True
    return None


def _iban_matches(seen, ours):
    """Visible digits of a destination IBAN. None means it was not printed."""
    seen = str(seen or "").translate(_FA_DIGITS).upper()
    visible = re.sub(r"[^0-9*Xx•●]", "", seen.replace("IR", "", 1))
    if not re.search(r"\d", visible):
        return None
    ours_digits = _digits(ours)
    if not ours_digits:
        return False
    if len(visible) == 24:
        for a, b in zip(visible, ours_digits):
            if a.isdigit() and a != b:
                return False
        return sum(ch.isdigit() for ch in visible) >= 6
    digits = re.sub(r"\D", "", visible)
    if len(digits) >= 4:
        tail = digits[-4:]
        head = digits[:4] if len(digits) >= 8 else ""
        if not ours_digits.endswith(tail) or (head and not ours_digits.startswith(head)):
            return False
        return True
    return None


def _account_matches(seen, ours_iban):
    """A bare account number (شماره حساب) printed instead of the IBAN.

    An Iranian IBAN is IR + 2 check digits + 3 bank digits + the account
    number padded to 19 — so a real account number is a run of digits INSIDE
    our IBAN. Too short to mean anything → None."""
    digits = re.sub(r"\D", "", str(seen or "").translate(_FA_DIGITS))
    if len(digits) < 8:
        return None
    ours = _digits(ours_iban)
    if not ours:
        return None
    # Banks pad the groups of an account number differently inside the IBAN
    # (Saman's 611-828-5118670-1 sits there as 0611828005118670601), so a
    # number that is not found is NOT evidence of another account — only a
    # clean match counts, for; the name decides otherwise.
    return True if digits.lstrip("0") in ours[5:] else None


def _sort_destinations(reading):
    """Put each printed number in the field its SHAPE says it belongs to.

    2026-09-19 (receipt #7): a real بلوبانک transfer to the right IBAN was
    read into `destination_card`, the card check saw 24 foreign digits and the
    receipt was hard-rejected as «somebody else's card». A number with IR in
    front or 20+ digits is an IBAN wherever the model wrote it; sixteen bare
    digits are a card."""
    card = str(reading.get("destination_card") or "").translate(_FA_DIGITS)
    iban = str(reading.get("destination_iban") or "").translate(_FA_DIGITS)
    account = str(reading.get("destination_account") or "").translate(_FA_DIGITS)

    def looks_iban(v):
        return "IR" in v.upper() or len(re.sub(r"[^0-9*xX•●]", "", v)) >= 20

    def looks_card(v):
        return (not looks_iban(v)) and len(re.sub(r"[^0-9*xX•●]", "", v)) == 16

    if card and looks_iban(card):
        iban, card = (iban or card), ""
    if iban and looks_card(iban):
        card, iban = (card or iban), ""
    if iban and not looks_iban(iban) and not account:
        account, iban = iban, ""
    return card, iban, account


_NAME_FOLD = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه",
                            "‌": "", " ": "", "أ": "ا", "إ": "ا", "آ": "ا"})


def _name_matches(seen, holder):
    """Does the printed recipient name look like our holder's?

    Banks print the account's registered name and cut or glue it
    («محسن مظفرفدافن», «محسن مظفردائن» for «محسن مظفر»), so this asks only
    that every word of our holder's name is present. None = no name printed.
    """
    seen = str(seen or "").strip()
    if not seen or not str(holder or "").strip():
        return None
    folded = seen.translate(_NAME_FOLD)
    words = [w.translate(_NAME_FOLD) for w in re.split(r"\s+", str(holder).strip()) if len(w) >= 2]
    if not words:
        return None
    return all(w in folded for w in words)


def _jalali_to_date(text):
    m = re.search(r"(1[34]\d\d)\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})",
                  str(text or "").translate(_FA_DIGITS))
    if not m:
        return None
    try:
        gy, gm, gd = gold_shop._j2g(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return datetime(gy, gm, gd).date()
    except Exception:
        return None


def _hhmm(text):
    m = re.search(r"(\d{1,2})\s*:\s*(\d{2})", str(text or "").translate(_FA_DIGITS))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _tamper_items(values):
    """The model's tamper/AI findings as (text, strong) pairs.

    Old readings are plain strings; they count as WEAK. A strong finding must
    name what it saw on a field that matters (the reading prompt asks for
    exactly that)."""
    out = []
    for item in (values or [])[:6]:
        if isinstance(item, dict):
            text = str(item.get("sign") or item.get("what") or item.get("evidence") or "").strip()
            field = str(item.get("field") or "").strip()
            strong = str(item.get("strength") or "").lower() == "strong"
            if text:
                out.append(((("%s: " % field) if field else "") + text, strong))
        elif str(item or "").strip():
            out.append((str(item).strip(), False))
    return out


#: Doubts the forensic look can settle, and what happens if it cannot run.
#: True = without a forensic answer the receipt still goes through (a
#: shopkeeper waiting on a weak signal is the costlier mistake — Mohsen,
#: 2026-09-23); False = without one it waits for Mohsen.
FORENSIC_DOUBTS = {
    "tamper": True, "ai_signs": True, "similar": True,
    # Saved by Photoshop & co.: people do crop in an editor before sending,
    # so it is a question for the second look — but never waved through
    # without one.
    "exif_editor": False,
    "no_result": False, "dest_unseen": False, "dest_conflict": False,
    "twin": False, "amount_unread": False, "future": False, "early": False,
    "tracking_short_dup": False,
}


def _reading_merge(reading, forensic):
    """Fill what the first read MISSED from the forensic look's re-read.

    Never overrides a value the first read gave: two reads that disagree are
    not settled by picking the friendlier one."""
    merged = dict(reading or {})
    again = (forensic or {}).get("reread") or {}
    if not isinstance(again, dict):
        return merged
    for key in ("amount", "amount_unit", "destination_card", "destination_iban",
                "destination_account", "destination_name", "date_jalali", "time"):
        if not str(merged.get(key) or "").strip() and str(again.get(key) or "").strip():
            merged[key] = again[key]
    if not merged.get("tracking_numbers") and again.get("tracking_numbers"):
        merged["tracking_numbers"] = again["tracking_numbers"]
    if merged.get("transaction_success") is None and again.get("transaction_success") is True:
        merged["transaction_success"] = True
    if str(merged.get("settlement_status") or "unknown") == "unknown" and again.get("settlement_status"):
        merged["settlement_status"] = again["settlement_status"]
    if str(merged.get("stage") or "") in ("", "unknown") and again.get("stage"):
        merged["stage"] = again["stage"]
    return merged


def _twins(r, reading, trackings):
    """Earlier receipts this one could be an EDITED COPY of.

    The trick Mohsen used to test the desk (2026-09-19, #15): take a real
    receipt and change a digit or two. What survives an edit like that is
    everything nobody bothered to change — the same payer card, the same
    minute, a tracking number one digit away — and the picture itself.
    Returns [(receipt_id, why)], the most telling first."""
    found = []
    source = re.sub(r"[^0-9*]", "", str(reading.get("source_card") or "").translate(_FA_DIGITS))
    when = (_jalali_to_date(reading.get("date_jalali")), _hhmm(reading.get("time")))
    nums = [int(t) for t in trackings if t.isdigit() and len(t) >= 8]
    for other in db().execute(
            "SELECT id, ai_json, dhash, tracking FROM bl_receipt WHERE id<>? AND invoice_id<>? "
            "AND (ai_json<>'' OR dhash<>'') ORDER BY id DESC LIMIT 400", (r["id"], r["invoice_id"])):
        why = ""
        try:
            o = json.loads(other["ai_json"] or "{}")
        except ValueError:
            o = {}
        o_source = re.sub(r"[^0-9*]", "", str(o.get("source_card") or "").translate(_FA_DIGITS))
        o_when = (_jalali_to_date(o.get("date_jalali")), _hhmm(o.get("time")))
        if source and len(re.sub(r"\D", "", source)) >= 8 and source == o_source \
                and when[0] and when[1] and when == o_when:
            why = "همان کارت مبدأ و همان دقیقهٔ رسید #%d" % other["id"]
        if not why and nums:
            for t in (other["tracking"] or "").split(","):
                if t.isdigit() and len(t) >= 8:
                    for n in nums:
                        if n != int(t) and abs(n - int(t)) <= 50 and len(str(n)) == len(t):
                            why = "شمارهٔ پیگیری تقریباً همان رسید #%d است" % other["id"]
                            break
                if why:
                    break
        if why:
            found.append((other["id"], why, "twin"))
        elif r["dhash"] and other["dhash"] and _hamming(other["dhash"], r["dhash"]) <= 3:
            found.append((other["id"], "تصویر بسیار شبیه رسید #%d است" % other["id"], "similar"))
        if len(found) >= 3:
            break
    found.sort(key=lambda x: 0 if x[2] == "twin" else 1)
    return found


def judge_receipt(receipt_id, reading, model="", forensic=None):
    """Turn what the model READ into an outcome, by fixed rules.

    The rule Mohsen set (2026-09-23), after a real customer's exact receipt
    waited on him because the model called a one-minute clock difference
    «tampering»: approving a fake by mistake costs one month he can take back
    with «ابطال»; making a real customer wait, or turning a real receipt away,
    costs the customer. So:

      * HARD facts reject (not a receipt, failed, a tracking number already
        used, clearly somebody else's account, older than the invoice);
      * the money being short waits for Mohsen — only he can settle it;
      * a real DOUBT (no success shown, no destination, a strong sign of
        editing, an earlier receipt it could be a copy of…) goes to a second,
        forensic look (`forensic`, run by the worker) instead of to Mohsen;
      * everything else — a weak sign, an unread tracking number, a low
        confidence, a PAYA/SATNA order not settled yet — is a NOTE on
        Mohsen's card and the receipt goes through.

    Returns the verdict; `needs_forensic` asks the worker for that look (the
    outcome given alongside is what happens if it cannot be had).
    """
    r = db().execute("SELECT * FROM bl_receipt WHERE id=?", (int(receipt_id),)).fetchone()
    inv = db().execute("SELECT * FROM bl_invoice WHERE id=?", (r["invoice_id"],)).fetchone()
    destination = card_public(_j(inv["card_json"], {}))
    # An invoice made before the IBAN was added (2026-09-19, #7) carries no
    # IBAN in its snapshot; the account Mohsen has set now is still his.
    now_card = card()
    for key, fresh in (("number", now_card["number"]), ("iban", now_card["iban"]),
                       ("holder", now_card["holder"])):
        if not destination.get(key) and fresh:
            destination[key] = fresh
    reading = reading if isinstance(reading, dict) else {}
    if forensic:
        reading = _reading_merge(reading, forensic)
    hard, queue, doubts, notes = [], [], [], []

    def doubt(code, text):
        doubts.append((code, text))

    expected = int(inv["pay_toman"])
    try:
        amount = int(re.sub(r"\D", "", str(reading.get("amount") or "").translate(_FA_DIGITS)) or 0)
    except ValueError:
        amount = 0
    unit = str(reading.get("amount_unit") or "").lower()
    if amount and amount in (expected, expected * 10):
        # The unique amount in either unit is one number nothing else matches
        # by accident — a mislabelled unit must not turn it into a shortfall.
        amount_toman = expected
    elif unit == "rial":
        amount_toman = amount // 10
    elif unit == "toman":
        amount_toman = amount
    else:
        amount_toman = amount // 10 if amount >= expected * 5 else amount
    exact = bool(amount) and amount_toman == expected

    # ── is it a finished transfer? ──────────────────────────────────────
    transfer_type = str(reading.get("transfer_type") or "unknown").lower()
    settlement = str(reading.get("settlement_status") or "unknown").lower()
    stage = str(reading.get("stage") or "unknown").lower()
    if not reading.get("is_bank_receipt"):
        hard.append("این عکس رسید پرداخت بانکی نیست.")
    if reading.get("transaction_success") is False or settlement == "failed":
        hard.append("رسید، تراکنش ناموفق را نشان می‌دهد.")
    elif transfer_type == "iban" and settlement in ("submitted", "pending") and stage != "preview":
        # PAYA/SATNA: the bank has taken the order and settles it in its next
        # cycle — hours, or the next working day. The customer has paid; the
        # money reaching Mohsen's account later is the bank's delay, not the
        # customer's. Approved, and Mohsen's card says so.
        notes.append("واریز شبا ثبت شده؛ ممکن است با چند ساعت تا یک روز کاری تأخیر به حساب بنشیند")
    elif stage == "preview":
        doubt("no_result", "این صفحهٔ پیش از انتقال است، نه رسید انجام آن")
    elif reading.get("transaction_success") is not True:
        # A bank app's «confirm transfer» screen carries the card and the
        # exact amount too (2026-09-13, بلوبانک) — only a result is proof.
        doubt("no_result", "موفق بودن تراکنش در رسید دیده نشد")

    # ── tracking numbers ────────────────────────────────────────────────
    trackings = []
    for value in (reading.get("tracking_numbers") or [])[:6]:
        norm = _norm_tracking(value)
        if norm and norm not in trackings:
            trackings.append(norm)
    dup_tracking = None
    paid_day = _jalali_to_date(reading.get("date_jalali"))
    for norm in trackings:
        hit = db().execute("SELECT f.receipt_id, x.invoice_id, x.status FROM bl_fingerprint f "
                           "LEFT JOIN bl_receipt x ON x.id=f.receipt_id WHERE f.kind='tracking' "
                           "AND f.value=? AND f.receipt_id<>?", (norm, r["id"])).fetchone()
        if not hit:
            continue
        if hit["invoice_id"] == r["invoice_id"] and hit["status"] not in ("approved", "auto_approved"):
            # The same payment sent again for the SAME invoice — a clearer
            # screenshot after a refusal is the customer doing the right thing.
            notes.append("همان پرداخت رسید #%d همین فاکتور، دوباره فرستاده شده" % hit["receipt_id"])
            continue
        if len(norm) >= 10:
            dup_tracking = hit["receipt_id"]
            hard.append("شمارهٔ پیگیری این رسید قبلاً یک بار ثبت شده است.")
            break
        # A six-digit STAN repeats across banks and days by itself; the same
        # short number is a doubt, not a verdict.
        doubt("tracking_short_dup", "شمارهٔ کوتاه %s در رسید #%d هم بوده است"
              % (norm, hit["receipt_id"]))
    if not trackings:
        notes.append("شمارهٔ پیگیری خوانده نشد")

    # ── where the money went ────────────────────────────────────────────
    seen_card, seen_iban, seen_account = _sort_destinations(reading)
    card_match = _card_matches(seen_card, destination["number"])
    iban_match = _iban_matches(seen_iban, destination["iban"])
    account_match = _account_matches(seen_account, destination["iban"])
    name_match = _name_matches(reading.get("destination_name"), destination["holder"])
    if True in (card_match, iban_match, account_match):
        match = True
    elif False in (card_match, iban_match, account_match):
        match = False
    else:
        match = None
    if match is False:
        what = ("شبای مقصد این رسید، شبای عیار نیست." if iban_match is False and card_match is None
                else "کارت مقصد این رسید، کارت عیار نیست." if card_match is False and iban_match is None
                else "مقصد این رسید، حساب عیار نیست.")
        if name_match:
            # The right NAME on a number that does not match is a misread far
            # more often than a fraud; a second look settles it.
            doubt("dest_conflict", what + " (اما نام گیرنده درست است)")
        else:
            hard.append(what)
    elif match is None:
        if name_match:
            notes.append("شمارهٔ مقصد چاپ نشده؛ نام گیرنده درست است")
        elif name_match is False:
            doubt("dest_unseen", "شمارهٔ مقصد دیده نشد و نام گیرنده «%s» است"
                  % _s(reading.get("destination_name"), 40))
        elif exact:
            notes.append("مقصد در رسید دیده نشد؛ مبلغ یکتای فاکتور دقیقاً درست است")
        else:
            doubt("dest_unseen", "کارت یا شبای مقصد در رسید دیده نشد")
    elif name_match is False:
        notes.append("نام گیرنده «%s» چاپ شده" % _s(reading.get("destination_name"), 40))

    # ── how much ────────────────────────────────────────────────────────
    if not amount:
        doubt("amount_unread", "مبلغ خوانده نشد")
    elif amount_toman < expected:
        queue.append("مبلغ رسید (%s) کمتر از مبلغ فاکتور (%s تومان) است"
                     % (_fa(amount) + (" ریال" if unit == "rial" else " تومان"), _fa(expected)))
    elif amount_toman > expected:
        notes.append("%s تومان بیشتر از مبلغ فاکتور پرداخت شده" % _fa(amount_toman - expected))

    # ── when ────────────────────────────────────────────────────────────
    made_local = datetime.fromisoformat(inv["created_at"]).astimezone(TEHRAN_TZ)
    made = made_local.date()
    if paid_day is None:
        notes.append("تاریخ رسید خوانده نشد")
    elif paid_day < made:
        if exact:
            # Nobody knew this unique amount before the invoice existed: the
            # date is misread or the bank prints another day (PAYA does).
            doubt("early", "تاریخ رسید قبل از فاکتور خوانده شد، ولی مبلغ یکتا درست است")
        else:
            hard.append("تاریخ این رسید قبل از ساخت فاکتور است.")
    elif paid_day > tehran_today() + timedelta(days=1):
        if transfer_type == "iban":
            notes.append("تاریخ رسید، روز تسویهٔ آیندهٔ شباست")
        else:
            doubt("future", "تاریخ رسید در آینده است")
    else:
        hm = _hhmm(reading.get("time"))
        if hm and paid_day == made:
            receipt_minutes = hm[0] * 60 + hm[1]
            made_minutes = made_local.hour * 60 + made_local.minute
            if receipt_minutes + 10 < made_minutes:
                if exact:
                    notes.append("ساعت رسید کمی پیش از فاکتور است؛ مبلغ یکتا درست است")
                else:
                    hard.append("ساعت این رسید قبل از ساخت فاکتور است.")

    # ── signs of editing ────────────────────────────────────────────────
    for text, strong in _tamper_items(reading.get("tamper_signs")):
        if strong:
            doubt("tamper", "نشانهٔ دستکاری: " + text)
        else:
            notes.append("نشانهٔ ضعیف (نادیده گرفته شد): " + text)
    for text, strong in _tamper_items(reading.get("ai_generated_signs")):
        if strong:
            doubt("ai_signs", "نشانهٔ ساخت با هوش مصنوعی: " + text)
        else:
            notes.append("نشانهٔ ضعیف هوش مصنوعی (نادیده گرفته شد): " + text)
    if reading.get("exif_editor"):
        doubt("exif_editor", "فایل با نرم‌افزار ویرایش عکس ذخیره شده (%s)"
              % _s(reading.get("exif_editor"), 40))
    try:
        confidence = int(reading.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0
    if confidence < 60:
        notes.append("اطمینان مدل از خوانش پایین است (%s)" % _fa(confidence))

    refs = []
    for rid2, why, code in _twins(r, reading, trackings):
        doubt(code, why)
        refs.append(rid2)

    # ── the forensic answer, when there is one ──────────────────────────
    f = forensic if isinstance(forensic, dict) else None
    fv = str((f or {}).get("verdict") or "").lower() if f else ""
    evidence = [str(x.get("what") if isinstance(x, dict) else x)
                for x in ((f or {}).get("evidence") or [])[:4] if x]
    codes = {c for c, _t in doubts}
    needs_forensic = bool(doubts) and not hard and not queue and f is None
    if hard:
        outcome = "rejected"
    elif queue:
        outcome = "queued"
    elif not doubts:
        outcome = "auto_approved"
    elif f is None or fv in ("", "unavailable"):
        # No second look (not asked yet, or the model is down): only weak
        # kinds of doubt let the receipt through without one.
        outcome = ("auto_approved" if all(FORENSIC_DOUBTS.get(c, False) for c in codes)
                   else "queued")
        if fv == "unavailable":
            notes.append("بررسی دوم در دسترس نبود")
    elif fv in ("edited", "generated") and evidence:
        outcome = "queued"
        queue.append("بررسی دقیق: احتمال جعل — " + "؛ ".join(evidence[:3]))
    elif fv == "not_final":
        outcome = "queued"
        queue.append("بررسی دقیق: این رسید انجام انتقال را نشان نمی‌دهد")
    else:
        # genuine / unsure / edited-without-evidence. What a second look
        # cannot vouch for by itself: a copy of an earlier receipt it could not
        # rule out, and facts it could not read either.
        stubborn = {"amount_unread", "dest_conflict"} & codes
        if "early" in codes:
            # An old receipt with a new amount is exactly the fraud; only a
            # second read of the DATE that lands on/after the invoice clears it.
            again = _jalali_to_date(((f or {}).get("reread") or {}).get("date_jalali"))
            if not again or again < made:
                stubborn.add("early")
        if fv != "genuine":
            stubborn |= {"twin", "no_result", "dest_unseen", "tracking_short_dup"} & codes
        outcome = "queued" if stubborn else "auto_approved"
        notes.append("بررسی دقیق: %s" % {"genuine": "رسید سالم است", "unsure": "نشانهٔ روشنی از جعل ندید"}
                     .get(fv, "شاهد مشخصی برای جعل نیاورد"))
    soft = queue + [t for _c, t in doubts]
    return {"outcome": outcome, "hard": hard, "soft": soft if outcome != "auto_approved" else [],
            "doubts": [t for _c, t in doubts], "doubt_codes": sorted(codes), "notes": notes,
            "needs_forensic": needs_forensic, "forensic_refs": refs[:2],
            "forensic": ({"verdict": fv, "evidence": evidence,
                          "summary": _s((f or {}).get("summary"), 300)} if f else None),
            "trackings": trackings,
            "amount_toman": max(0, amount_toman), "expected": expected, "exact_amount": exact,
            "card_match": card_match, "iban_match": iban_match, "account_match": account_match,
            "name_match": name_match, "destination_match": match, "dup_tracking": dup_tracking,
            "transfer_type": transfer_type, "settlement": settlement,
            "paid_day": paid_day.isoformat() if paid_day else "", "model": model}


def record_receipt_verdict(receipt_id, reading, model="", forensic=None):
    """Store the reading + verdict and act on it. Returns the verdict.

    `forensic` is the worker's second look, when the first verdict asked for
    one (`needs_forensic`); without it the verdict's own fallback stands."""
    verdict = judge_receipt(receipt_id, reading, model, forensic=forensic)
    if isinstance(reading, dict) and forensic:
        reading = dict(reading, forensic=forensic)
    stamp = now_iso()
    with _tx() as c:
        r = c.execute("SELECT * FROM bl_receipt WHERE id=?", (int(receipt_id),)).fetchone()
        if not r or r["status"] != "pending_ai":
            return None
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (r["invoice_id"],)).fetchone()
        reason = "؛ ".join(verdict["hard"] or verdict["soft"])
        for norm in verdict["trackings"]:
            if verdict["dup_tracking"]:
                break
            c.execute("INSERT OR IGNORE INTO bl_fingerprint(kind,value,receipt_id,created_at) "
                      "VALUES('tracking',?,?,?)", (norm, r["id"], stamp))
        status = verdict["outcome"]
        c.execute("UPDATE bl_receipt SET status=?, ai_json=?, ai_model=?, verdict_json=?, "
                  "reason=?, tracking=?, amount_seen=?, decided_at=?, decided_by=?, "
                  "updated_at=? WHERE id=?",
                  (status, json.dumps(reading, ensure_ascii=False)[:20000], _s(model, 80),
                   json.dumps(verdict, ensure_ascii=False), _s(reason, 600),
                   ",".join(verdict["trackings"]), verdict["amount_toman"],
                   stamp if status != "queued" else "", "ai" if status != "queued" else "",
                   stamp, r["id"]))
        if status == "rejected":
            back = "open" if _now() <= inv["expires_ts"] else "expired"
            c.execute("UPDATE bl_invoice SET status=?, updated_at=? WHERE id=? "
                      "AND status='reviewing'", (back, stamp, inv["id"]))
        kind = {"rejected": "receipt_rejected", "queued": "receipt_queued",
                "auto_approved": "receipt_auto"}[status]
        _event(c, kind, user_id=r["user_id"], invoice_id=inv["id"], receipt_id=r["id"],
               detail={"verdict": verdict})
    if status == "auto_approved":
        apply_payment(inv["id"], source="card_ai", receipt_id=r["id"])
    elif status == "rejected":
        # The reasons are Mohsen's to read (Telegram, the console) — the buyer
        # is told the outcome and nothing about how it was reached.
        _notify(r["user_id"], RECEIPT_REJECTED_TITLE, "", inv["id"])
    return verdict


def receipt_ai_failed(receipt_id, error):
    """A model that could not answer. Retry; after AI_PATIENCE, Mohsen's queue."""
    now = _now()
    with _tx() as c:
        r = c.execute("SELECT * FROM bl_receipt WHERE id=?", (int(receipt_id),)).fetchone()
        if not r or r["status"] != "pending_ai":
            return None
        attempts = int(r["ai_attempts"]) + 1
        if now - r["created_ts"] >= AI_PATIENCE:
            c.execute("UPDATE bl_receipt SET status='queued', ai_attempts=?, reason=?, "
                      "updated_at=? WHERE id=?",
                      (attempts, "هوش مصنوعی در دسترس نبود؛ بررسی دستی لازم است",
                       now_iso(), r["id"]))
            _event(c, "receipt_queued", user_id=r["user_id"], invoice_id=r["invoice_id"],
                   receipt_id=r["id"], detail={"verdict": {"soft": [
                       "هوش مصنوعی ۱۵ دقیقه جواب نداد"], "hard": [],
                       "outcome": "queued", "error": _s(error, 200)}})
            queued = True
        else:
            delay = min(180, 20 * attempts)
            c.execute("UPDATE bl_receipt SET ai_attempts=?, ai_next_ts=?, reason=?, "
                      "updated_at=? WHERE id=?",
                      (attempts, now + delay, _s(error, 200), now_iso(), r["id"]))
            queued = False
    return queued


def decide_receipt(receipt_id, action, actor="admin"):
    """Mohsen's buttons: approve / reject / revoke / credit."""
    stamp = now_iso()
    with _tx() as c:
        r = c.execute("SELECT * FROM bl_receipt WHERE id=?", (int(receipt_id),)).fetchone()
        if not r:
            raise GoldError("این رسید پیدا نشد.")
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (r["invoice_id"],)).fetchone()
        verdict = _j(r["verdict_json"], {})
        if action == "approve":
            overrule = (r["status"] == "rejected" and r["decided_by"] in ("ai", "system")
                        and inv["status"] in ("open", "expired", "reviewing", "cancelled"))
            if r["status"] not in ("queued", "pending_ai") and not overrule:
                if r["status"] == "rejected" and inv["status"] == "paid":
                    raise GoldError("این فاکتور با رسید دیگری پرداخت شده است.")
                raise GoldError("این رسید در صف تأیید نیست (%s)." % RECEIPT_FA.get(r["status"]))
            if overrule:
                # «تأیید به‌هرحال» on a receipt the rules turned away: Mohsen
                # has looked at the photo and says the money is real. The
                # invoice is put back under review so the payment can apply.
                c.execute("UPDATE bl_invoice SET status='reviewing', updated_at=? WHERE id=?",
                          (stamp, inv["id"]))
            c.execute("UPDATE bl_receipt SET status='approved', decided_at=?, decided_by=?, "
                      "updated_at=? WHERE id=?", (stamp, actor, stamp, r["id"]))
            for norm in (r["tracking"] or "").split(","):
                if norm:
                    c.execute("INSERT OR IGNORE INTO bl_fingerprint(kind,value,receipt_id,"
                              "created_at) VALUES('tracking',?,?,?)", (norm, r["id"], stamp))
            _event(c, "receipt_approved", user_id=r["user_id"], invoice_id=inv["id"],
                   receipt_id=r["id"], detail={"actor": actor})
            after = "approve"
        elif action == "reject":
            if r["status"] not in ("queued", "pending_ai"):
                raise GoldError("این رسید در صف تأیید نیست.")
            c.execute("UPDATE bl_receipt SET status='rejected', reason=?, decided_at=?, "
                      "decided_by=?, updated_at=? WHERE id=?",
                      ("مدیر این رسید را تأیید نکرد.", stamp, actor, stamp, r["id"]))
            back = "open" if _now() <= inv["expires_ts"] else "expired"
            c.execute("UPDATE bl_invoice SET status=?, updated_at=? WHERE id=? AND "
                      "status='reviewing'", (back, stamp, inv["id"]))
            _event(c, "receipt_rejected_admin", user_id=r["user_id"], invoice_id=inv["id"],
                   receipt_id=r["id"], detail={"actor": actor})
            after = "reject"
        elif action == "revoke":
            if r["status"] not in ("auto_approved", "approved"):
                raise GoldError("فقط رسیدِ تأییدشده باطل می‌شود.")
            c.execute("UPDATE bl_receipt SET status='revoked', decided_at=?, decided_by=?, "
                      "updated_at=? WHERE id=?", (stamp, actor, stamp, r["id"]))
            after = "revoke"
        elif action == "credit":
            extra = int(r["amount_seen"] or 0) - int(inv["pay_toman"] or 0)
            if extra <= 0:
                raise GoldError("این رسید مبلغ اضافه‌ای ندارد.")
            if r["credit_done"]:
                raise GoldError("اعتبار این رسید قبلاً ثبت شده است.")
            if r["status"] not in ("approved", "auto_approved"):
                raise GoldError("اول رسید را تأیید کن، بعد اعتبار اضافه‌اش را.")
            add_credit(c, r["user_id"], extra, "card_extra", inv["id"],
                       "اضافهٔ پرداخت کارت و شبا، رسید #%d" % r["id"],
                       ukey="rcpt:%d:extra" % r["id"], actor=actor)
            c.execute("UPDATE bl_receipt SET credit_done=1, updated_at=? WHERE id=?",
                      (stamp, r["id"]))
            _event(c, "credit_card_extra", user_id=r["user_id"], invoice_id=inv["id"],
                   receipt_id=r["id"], detail={"amount": extra, "actor": actor})
            after = ("credit", extra)
        else:
            raise GoldError("کار ناشناخته.")
    if after == "approve":
        apply_payment(inv["id"], source="card_admin", receipt_id=r["id"])
    elif after == "reject":
        _notify(r["user_id"], RECEIPT_REJECTED_TITLE, "", inv["id"])
    elif after == "revoke":
        return revoke_invoice(inv["id"], actor=actor, reason="رسید باطل شد")
    elif isinstance(after, tuple):
        _notify(r["user_id"], "اعتبار ثبت شد",
                "%s تومان اضافهٔ پرداخت کارت و شبا به اعتبار عیار تو اضافه شد."
                % _fa(after[1]), inv["id"])
    return {"ok": True, "action": action}


# ── the chores nobody's request pays for ────────────────────────────────────


def sweep(now=None):
    """Close what time has closed. Any process may run it; it is idempotent."""
    now = now or _now()
    stamp = now_iso()
    closed = 0
    with _tx() as c:
        for inv in c.execute("SELECT * FROM bl_invoice WHERE method='card' AND status='open' "
                             "AND expires_ts < ?", (now,)).fetchall():
            c.execute("UPDATE bl_invoice SET status='expired', closed_at=?, updated_at=? "
                      "WHERE id=?", (stamp, stamp, inv["id"]))
            _event(c, "invoice_expired", user_id=inv["user_id"], invoice_id=inv["id"])
            closed += 1
        # A worker that has CLAIMED an invoice is minting it right now (a vault
        # backup can take a while); only an unclaimed one, or a claim gone
        # stale, is a request nobody is answering.
        failed = c.execute("SELECT id FROM bl_invoice WHERE status='creating' AND "
                           "created_ts < ? AND (claimed_ts = 0 OR claimed_ts < ?)",
                           (now - CREATE_TIMEOUT, now - 5 * CREATE_TIMEOUT)).fetchall()
    for row in failed:
        if fail_invoice(row["id"], "no worker answered in %ds" % CREATE_TIMEOUT):
            closed += 1
    # Receipt photos past their keep. The fingerprints stay.
    cutoff = now - RECEIPT_KEEP_DAYS * 86400
    for r in db().execute("SELECT id, file FROM bl_receipt WHERE image_gone=0 AND file<>'' "
                          "AND created_ts < ? AND status NOT IN ('pending_ai','queued')",
                          (cutoff,)).fetchall():
        try:
            os.remove(os.path.join(receipts_dir(), r["file"]))
        except OSError:
            pass
        with _tx() as c:
            c.execute("UPDATE bl_receipt SET image_gone=1, updated_at=? WHERE id=?",
                      (stamp, r["id"]))
    try:
        recover_applying()
    except Exception:
        pass
    return closed


def expiry_reminders(now_local=None):
    """«۳ روز مانده» and «امروز آخرین روز» — once each, pro accounts only.

    A background job reaching real shops, so it waits for `pro_badge` to be
    PUBLISHED — the test site says yes to every update, and a reminder sent
    from there lands on a customer who never saw the badge. Daytime only.
    """
    if not gold_shop.update_is_public("pro_badge"):
        return 0
    local = now_local or datetime.now(TEHRAN_TZ)
    if not (10 <= local.hour < 20):
        return 0
    today = local.date()
    sent = 0
    for row in gold_shop.db().execute(
            "SELECT id, plan, plan_until, active FROM gs_user WHERE lower(plan)='pro' "
            "AND plan_until<>''").fetchall():
        if "active" in row.keys() and not row["active"]:
            continue
        try:
            until = datetime.strptime(row["plan_until"][:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        left = (until - today).days
        if left in (3, 2, 1):
            kind, title, body = ("exp3", "اشتراک عیار پرو رو به پایان است",
                                 "%s روز تا پایان اشتراک عیار پرو مانده. برای ادامهٔ "
                                 "بی‌وقفه، از نشان پرو تمدید کن." % _fa(left))
        elif left == 0:
            kind, title, body = ("exp0", "امروز آخرین روز عیار پرو است",
                                 "اشتراک عیار پرو امروز تمام می‌شود. برای اینکه فردا "
                                 "ثبت تازه بسته نشود، همین حالا تمدید کن.")
        else:
            continue
        with _tx() as c:
            fresh = _once(c, row["id"], kind, row["plan_until"])
        if fresh:
            _notify(row["id"], title, body)
            sent += 1
    return sent


_HK_AT = [0.0]


def housekeeping(force=False):
    if not force and time.monotonic() - _HK_AT[0] < 300:
        return False
    _HK_AT[0] = time.monotonic()
    for chore in (sweep, expiry_reminders):
        try:
            chore()
        except Exception:
            pass
    return True


# ── the worker's doorbell (same process only) ───────────────────────────────

WAKE = threading.Event()


def _kick_worker():
    WAKE.set()


# ── the admin's view ────────────────────────────────────────────────────────


def admin_state():
    c = db()
    users = {r["id"]: r for r in gold_shop.db().execute("SELECT id, username, display FROM gs_user")}

    def who(uid):
        u = users.get(uid)
        return (u["display"] or u["username"]) if u else "#%s" % uid

    invoices = []
    for inv in c.execute("SELECT * FROM bl_invoice ORDER BY id DESC LIMIT 60"):
        d = invoice_public(inv, c)
        d["user_id"] = inv["user_id"]
        d["user"] = who(inv["user_id"])
        d.pop("card", None)
        invoices.append(d)
    queue = []
    for r in c.execute("SELECT * FROM bl_receipt WHERE status IN ('queued','pending_ai') "
                       "ORDER BY id"):
        inv = c.execute("SELECT * FROM bl_invoice WHERE id=?", (r["invoice_id"],)).fetchone()
        verdict = _j(r["verdict_json"], {})
        queue.append({"id": r["id"], "invoice_id": r["invoice_id"], "status": r["status"],
                      "status_fa": RECEIPT_FA.get(r["status"]), "user": who(r["user_id"]),
                      "plan_fa": PLAN_FA.get(inv["plan"]) if inv else "",
                      "pay_toman": inv["pay_toman"] if inv else 0,
                      "amount_seen": r["amount_seen"], "reason": r["reason"],
                      "soft": verdict.get("soft") or [], "created_at": r["created_at"],
                      "has_image": bool(r["file"]) and not r["image_gone"]})
    recent_receipts = []
    for r in c.execute("SELECT * FROM bl_receipt WHERE status IN "
                       "('auto_approved','approved','rejected','revoked') "
                       "ORDER BY id DESC LIMIT 20"):
        recent_receipts.append({"id": r["id"], "invoice_id": r["invoice_id"],
                                "status": r["status"],
                                "status_fa": RECEIPT_FA.get(r["status"]),
                                "user": who(r["user_id"]), "reason": r["reason"],
                                "amount_seen": r["amount_seen"],
                                "created_at": r["created_at"],
                                "has_image": bool(r["file"]) and not r["image_gone"]})
    credits = {}
    for r in c.execute("SELECT user_id, SUM(amount) s FROM bl_credit GROUP BY user_id"):
        if r["s"]:
            credits[str(r["user_id"])] = int(r["s"])
    month = tehran_today().isoformat()[:7]
    paid = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price_toman - credit_used),0) s "
                     "FROM bl_invoice WHERE status='paid' AND method<>'credit' "
                     "AND substr(paid_at,1,7)=?", (month,)).fetchone()
    beat = meta_get("worker_beat", {}) or {}
    return {"prices": prices(), "card": card(), "assets": _assets_public(),
            "offers": offers_admin(), "offer_broadcast": offer_broadcast_draft(),
            "server_ts": _now(),
            "invoices": invoices, "queue": queue, "recent_receipts": recent_receipts,
            "credits": credits,
            "month": {"count": int(paid["n"]), "toman": int(paid["s"])},
            "worker": {"at": beat.get("at", 0), "ok": (_now() - float(beat.get("at", 0) or 0)) < 180,
                       "note": beat.get("note", "")},
            "limits": {"open_max": OPEN_MAX, "invoice_daily": INVOICE_DAILY_MAX,
                       "receipt_daily": RECEIPT_DAILY_MAX,
                       "crypto_minutes": CRYPTO_TTL // 60, "card_hours": CARD_TTL // 3600}}


def worker_beat(note=""):
    try:
        meta_put("worker_beat", {"at": _now(), "note": _s(note, 120)})
    except Exception:
        pass
