"""«عیار» — a gold & jewellery shop ledger, built as a REMOVABLE module.

Everything this system is lives in three files and nothing else:

    gold_shop.py          this file — schema, arithmetic, routes
    public/gold.html      the whole app (markup, style and script in one file)
    data/gold-shop.sqlite its own database, created on first use

It deliberately shares NOTHING with the rest of the system: not a table, not a
row in `mohsen.sqlite`, not a JSON state file. `data/mohsen.sqlite` is the
single-writer bottleneck the whole system already fights over, so a shop ledger
that writes on every keystroke has no business living in it. Deleting the three
paths above plus the tagged `GOLD-SHOP-MODULE` block in `app.py` removes this
feature completely and leaves no trace — see docs/GOLD-SHOP-REMOVAL.md.

WHY the arithmetic looks the way it does
----------------------------------------
A gold shop does not keep one book, it keeps two, and they are not
interchangeable. A customer can owe you 40 million toman AND owe you 12 grams
at the same time; settling one says nothing about the other. Generic accounting
software models only the money book, which is exactly why gold traders can't
use it. So every single entry here carries BOTH a `money` delta and a `gold`
delta, and every balance is reported as a pair.

Weight is normalised to «gram of 750» (18 عیار), the unit an Iranian shop
actually thinks and speaks in, not to pure gold. 10 grams of 900 is stored as
12 grams-of-750 — the same value, expressed the way it would be said out loud.

WHO can open it
---------------
This module has its OWN users, its own login screen and its own session cookie,
entirely separate from the admin login that guards the rest of the system. That
is the point: the shop is meant to be run by someone who is not Mohsen, on
their own phone, without ever being handed the admin password.

Every row in every table carries an `owner`, and every query is scoped to it —
so two users of this module do not share a ledger, they each have a whole
private shop. Owner `0` is the admin's own ledger. There is no route that can
read another owner's rows, because `owner` is never taken from the request; it
is derived from the session on the server.

Accounts cannot be self-created from the open internet: the admin mints a
single-use invite code, and the holder of that code chooses their own username
and password. Mohsen therefore never learns their password, and a stranger who
finds the URL gets a login form and nothing else.
"""

import base64
import hashlib
import hmac
import html
import json
import math
import os
import queue
import re
import secrets
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import zlib
import struct
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import ayar_outbox
try:
    from zoneinfo import ZoneInfo
    TEHRAN_TZ = ZoneInfo("Asia/Tehran")
except Exception:
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


class GoldError(Exception):
    """A message meant for the shopkeeper's screen, in Persian."""


# ── The physical constants of the trade ─────────────────────────────────────

GRAM_PER_MESGHAL = 4.6083          # one مثقال
# «مظنه» is quoted as the price of a مثقال of SEVENTEEN-carat gold, but the
# shop prices everything off the 18-carat gram. The divisor that bridges the
# two is the number every dealer in the bazaar uses.
MESGHAL_TO_GRAM18 = 4.3318

BASE_PURITY = 750                  # the unit weight is expressed in

# Coins are not weight, they are objects with a price of their own.
#
# These five are ONLY a starting table — the legal weights of the standard
# mints, used to fill in a coin row written before this module let the shop
# describe its own coins. A shop does not trade «a quarter coin»: it trades
# «ربع تاریخ پایین», whose weight, عیار and price are whatever THIS shop says
# they are. So a coin item carries its own `weight` and `purity` and nothing
# here is consulted for it. See `save_item`.
COINS = {
    "emami":  {"fa": "سکه امامی",      "g": 8.133,  "purity": 900},
    "bahar":  {"fa": "سکه بهار آزادی", "g": 8.133,  "purity": 900},
    "nim":    {"fa": "نیم سکه",        "g": 4.0665, "purity": 900},
    "rob":    {"fa": "ربع سکه",        "g": 2.0332, "purity": 900},
    "gerami": {"fa": "سکه گرمی",       "g": 1.016,  "purity": 900},
}

# Currency is a commodity in this trade, not a unit of account: a shop holds
# dollars the way it holds coins, and the balance sheet has to weigh them.
CURRENCIES = {
    "USD": "دلار", "USDT": "تتر", "EUR": "یورو", "AED": "درهم", "TRY": "لیر",
    "GBP": "پوند", "CAD": "دلار کانادا", "CNY": "یوان",
    "IQD": "دینار عراق", "RUB": "روبل",
}

# Public market rows published on TGJU's own front page.  Keeping this mapping
# explicit matters: `price_dollar_rl` is the open-market dollar, while the page
# also carries NIMA/SANA rows whose numbers are perfectly valid but mean a
# different market.  A loose "contains USD" scraper would silently pick one of
# those and price the whole shop off the wrong dollar.
TGJU_URL = "https://www.tgju.org/"
TGJU_MARKETS = {
    "gram18": "geram18", "mesghal": "mesghal", "ounce": "ons",
    "silver": "silver_999",
    "coin:emami": "sekee", "coin:bahar": "sekeb", "coin:nim": "nim",
    "coin:rob": "rob", "coin:gerami": "gerami",
    "cur:USD": "price_dollar_rl", "cur:USDT": "crypto-tether-irr",
    "cur:EUR": "price_eur",
    "cur:AED": "price_aed", "cur:TRY": "price_try",
    "cur:GBP": "price_gbp", "cur:CAD": "price_cad",
    "cur:CNY": "price_cny", "cur:IQD": "price_iqd",
    "cur:RUB": "price_rub",
}

_TGJU_LOCK = threading.Lock()
_TGJU_CACHE = {"at": 0.0, "failed_at": 0.0, "quote": None, "error": ""}

CHARTIX_URL = "https://chartix.ir/market/tala/ABSHODETABLO"
CHARTIX_API_URL = "https://market.chartix.ir/symbol/info/IRAN/ABSHODETABLO"
CHARTIX_HISTORY_URL = "https://market.chartix.ir/symbol/history?ticker=ABSHODETABLO&tf=1D"
CHARTIX_SILVER_URL = "https://app.chartix.ir/dashboard?chart=SILVER_GRAM_IRT&type=chart"
CHARTIX_SILVER_API_URL = "https://market.chartix.ir/symbol/info/IRAN/SILVER_GRAM_IRT"
_CHARTIX_HISTORY_CACHE = {"at": 0.0, "data": [], "failed_at": 0.0}
# How long a failed history fetch is remembered as failed.
_CHARTIX_RETRY_AFTER = 120
_CHARTIX_HISTORY_LOCK = threading.Lock()
TICKET_TARGET_EMAIL = "mohsenmozaffar111@gmail.com"

# What a purchase or a sale is ABOUT. The mode decides which numbers the form
# asks for and which of the three books the entry moves.
TRADES = {
    "item":     "جنس و مصنوع",      # weight × rate + اجرت, an invoice
    "gold":     "پولی (طلا)",       # weight × rate, metal stays where it is
    # آبشده is bullion, and bullion behaves like neither of the two above: it
    # is assayed rather than minted, so it arrives with a وزن, an عیار, an انگ
    # and the name of the lab — and unlike «پولی» the bar is PHYSICALLY on the
    # counter, so it lands on a shelf the moment it is written.
    "melted":   "آبشده",            # weight × عیار × rate, and the bar moves
    # Broken gold. Physically here like آبشده, but unassayed and mixed — so it
    # carries no انگ, its عیار is an estimate, and it lands on a pooled pile
    # rather than a named bar. Where it goes NEXT is not this row's business:
    # it may be sold on exactly as it is.
    "scrap":    "طلای شکسته",       # weight × عیار × rate, onto the scrap pile
    "coin":     "سکه",              # count × price per coin
    "currency": "ارز",              # count × price per unit
    "silver":   "نقره",             # weight × عیار × price per pure gram
}

# The pile broken gold pools onto when nobody names one. See `scrap_item` for
# why this is not called «قوطی ذوب» any more.
SCRAP_POT = "طلای شکسته"

# What can be put in a crucible. Not a list of what a shop OWNS — Mohsen's
# rule is that anything on the shelf might be melted one day, and a سکه that
# stopped selling is the ordinary example. Currency, silver and plain goods
# are left out because they are not gold: dropping them into a gold melt would
# make its عیار arithmetic mean nothing.
MELTABLE = ("scrap", "melted", "gold", "coin")

# Silver is three separate commodities.  The legacy bare ``silver`` unit is
# accepted only while old rows are migrated; every new movement is written to
# one of these three books and its quantity is the actual gram weight.
SILVER_UNIT = "silver"
SILVER_TYPES = {"925": 925.0, "995": 995.0, "999.9": 999.9}
SILVER_UNITS = tuple("silver:" + key for key in SILVER_TYPES)
_SILVER_TYPES_KEY = "silver_types_v3"
# The «مرکز انتشار» update this data migration belongs to. Splitting the one
# silver book into three REWRITES rows that the published build is still
# serving, and that build reads silver by the exact unit `silver` alone — so
# the rewrite must not happen until this update is actually public.
_SILVER_UPDATE_ID = "silver_types"

# What an entry can be. The two deltas beside each name are how that entry
# moves the CUSTOMER's balance, where positive always means «they owe us».
KINDS = {
    "sell":      "فروش",           # goods leave, money is owed to us
    "buy":       "خرید",           # goods arrive, money is owed to them
    "money_in":  "دریافت پول",     # they paid
    "money_out": "پرداخت پول",     # we paid
    "gold_in":   "ورود جنس",       # weight arrives on account
    "gold_out":  "خروج جنس",       # weight leaves on account
    "settle":    "تسویه وزن به پول",
    # «حواله» — a balance moving between two customers with no money and no
    # metal leaving the shop. Written as TWO rows (one on each account) that
    # carry the same `link`, so both statements show it and deleting either
    # takes the pair.
    "transfer":  "حواله",
    # «تخفیف» — the last few toman or the last half-gram of a balance, written
    # off so the account can close. It is not an adjustment and not a payment:
    # it is money, and it belongs in the shop's own income or expense the same
    # way a bill does. Which of the two it is depends on WHOSE side was short.
    "discount":  "تخفیف",
    "expense":   "هزینه",
    "income":    "درآمد",
    "adjust":    "اصلاح",
    # Registration itself is a document. Some customers arrive already
    # طلبکار or بدهکار; the amounts sit on this first row so the history is
    # a complete book rather than a silent opening and then the trades.
    "open":      "افتتاحیه",
    # ── «ضرر (شارژ مسدودی)» ────────────────────────────────────────────────
    # A charge computed FROM a quantity of metal or currency, and settled in
    # money: so many grams at so much a gram, so many dollars at so much a
    # dollar. Nothing is delivered and no shelf moves — only the money book —
    # which is exactly what makes it a kind of its own rather than a خرید with
    # the goods left out. Which way it points is the first question the form
    # asks: «ضرر را ما بدهیم» or «ضرر را ما بگیریم».
    "damage":    "خسارت(بلوکه)",
}

# The two directions a ضرر can run, in the ledger's own language: positive is
# always «he owes us».
DAMAGE_SIDES = {"receive": +1, "pay": -1}

# What a ضرر may be computed on. Gold is the only one with a «خطی» rate,
# because a «خط» is quoted on the مثقال and only gold is priced that way —
# see `gram18_from_mesghal`, which is the conversion this reuses rather than
# restating.
DAMAGE_TRADES = ("gold", "silver", "currency")

# The historical outward return remains `return` with its original name.
# New direction-specific modes name the same gold_in/gold_out book movements;
# no legacy row is migrated or silently renamed.
RETURN_MODE = "return"  # historical outward returns; keep their old label
RETURN_FA = "مرجوعی"
RETURN_TO_US_MODE = "ret_shop"
RETURN_TO_CUSTOMER_MODE = "ret_cust"

# The one-time «round every stored price» marker. Lives under owner −1 — the
# system's own shelf — so no ledger being wiped can make it run again.
_ROUNDED_KEY = "prices_rounded_v1"

# The two folders every discount lands in. Made on first use rather than at
# setup, so a shop that never gives one never sees them.
DISCOUNT_CAT = {
    "expense": ("تخفیف‌هایی که دادم", "🎁"),
    "income":  ("تخفیف‌هایی که گرفتم", "🎉"),
}
# The two accounting columns fed by monthly investment settlements. They are
# created together on the first contract, even if that contract only uses one
# side, so «سود سپرده» always has an income column and an expense column.
INVESTMENT_CAT = {
    "expense": ("سود سپرده پرداختی", "📤"),
    "income":  ("سود سپرده دریافتی", "📥"),
}
CUSTOMER_KINDS = ("مشتری", "همکار", "سازنده", "بنکدار", "کارگاه")

DEFAULT_SETTINGS = {
    "vat_pct": 10.0,        # مالیات بر ارزش افزوده — on wage+profit only
    "profit_pct": 7.0,      # سود فروشنده
    "wage_pct": 12.0,       # اجرت پیش‌فرض
    "purity": 750,
    "gram18": 0.0,          # today's locked rate in the selected ledger unit
    "mesghal": 0.0,
    # Silver is priced per gram of PURE silver and never converted to a gold
    # weight — a shop that folds its 925 into the gold column reads its own
    # exposure wrong by whatever the silver tray happens to hold.
    "silver_gram": 0.0,
    # The unit every number in this ledger is written in. It is a LABEL, not a
    # conversion: the rows hold whatever was typed, so changing it after the
    # fact renames the unit without touching a single amount. The shop asked
    # for rial, so rial is the default.
    "currency": "ریال",
    "shop_name": "عیار",
}

from ayar_lock import LedgerLock
_DB_LOCK = LedgerLock(lambda: _db_path() + ".process-lock")
_TLS = threading.local()
_SCHEMA_INITIALIZED = False
_CONN = None


def _db_path():
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    return os.path.join(base, "data", "gold-shop.sqlite")


def db():
    """Thread-local connection, one write lock, its own file.

    A gold ledger is a single-user app that writes constantly. Sharing the
    system database would put those writes behind the same global writer that
    the bot, the monitors and the wallet already queue on — one slow shop save
    and «database is locked» takes down everything else. Its own file makes
    that impossible by construction.

    Concurrent reads use thread-local connections so prepared statement caches
    in CPython sqlite3 do not collide (SQLITE_MISUSE / bad parameter error).
    """
    global _CONN, _SCHEMA_INITIALIZED
    conn = getattr(_TLS, "conn", None)
    if conn is not None and _CONN is not None:
        try:
            conn.total_changes
            return conn
        except (sqlite3.ProgrammingError, sqlite3.OperationalError):
            conn = None

    path = _db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")

    with _DB_LOCK:
        if not _SCHEMA_INITIALIZED or _CONN is None:
            if os.environ.get("AYAR_SKIP_MIGRATIONS") != "1":
                _migrate(conn)
                _init_schema(conn)
            _SCHEMA_INITIALIZED = True
        _CONN = conn

    _TLS.conn = conn
    return conn


def _init_schema(conn):
    conn.executescript("""
    -- The module's own users. Signup is open — anyone may make an account and
    -- gets a 30-day demo — so every row also carries the two things that make
    -- an account recoverable (email, phone) and the plan that decides whether
    -- it may still be written to.
    CREATE TABLE IF NOT EXISTS gs_user (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        salt TEXT NOT NULL,
        hash TEXT NOT NULL,
        iters INTEGER NOT NULL,
        display TEXT DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        last_login TEXT DEFAULT '',
        email TEXT DEFAULT '',
        phone TEXT DEFAULT '',
        plan TEXT NOT NULL DEFAULT 'demo',
        -- The day the current plan stops. Empty means «never» — which is only
        -- ever true of a pro account the admin made unlimited.
        plan_until TEXT DEFAULT '',
        note TEXT DEFAULT '',
        -- Bumped on every password write so older session cookies die.
        token_ver INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS ix_gs_user_email ON gs_user(email);
    CREATE INDEX IF NOT EXISTS ix_gs_user_phone ON gs_user(phone);

    -- Login lockout that survives a restart. Separate rows for the name
    -- that was typed and the client IP, so guessing one account cannot
    -- hide behind a rotating identity and one noisy IP cannot lock every
    -- name at once.
    CREATE TABLE IF NOT EXISTS gs_lockout (
        kind TEXT NOT NULL,
        key TEXT NOT NULL,
        fails INTEGER NOT NULL DEFAULT 0,
        window_start REAL NOT NULL,
        locked_until REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (kind, key));

    -- One-time codes for «رمزم را فراموش کردم». The code is stored HASHED, the
    -- same way a password is, so a copy of this file is not a set of live keys.
    -- `relay` is the one exception: the sealed code, kept only until a real
    -- provider says it accepted the message. Email HAS one now (Resend), and
    -- the delivery worker wipes `relay` the moment the send is accepted — so
    -- a delivered code is readable by nobody, including the admin. It stays
    -- for a channel with no provider (SMS) and for a send that FAILED, which
    -- is the case the admin console still reads out loud.
    --
    -- `delivery` is that state machine, and it is server-side ONLY: whether a
    -- message went out is a fact about an account that exists, and it must
    -- never travel back down the wire to whoever asked. See `_reset_answer`.
    --   queued  — minted, handed to the worker, provider has not answered yet
    --   sent    — the provider accepted it; `provider_ref` is its message id
    --   failed  — the provider refused or could not be reached
    --   skipped — this channel has no provider configured at all
    CREATE TABLE IF NOT EXISTS gs_otp (
        ticket TEXT PRIMARY KEY,
        uid INTEGER NOT NULL,
        channel TEXT NOT NULL,
        dest TEXT NOT NULL,
        salt TEXT NOT NULL, hash TEXT NOT NULL, iters INTEGER NOT NULL,
        relay TEXT DEFAULT '',
        delivery TEXT NOT NULL DEFAULT '',
        provider TEXT DEFAULT '',
        provider_ref TEXT DEFAULT '',
        provider_error TEXT DEFAULT '',
        delivered_at TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        expires REAL NOT NULL,
        -- The absolute moment another code may be asked for. A SEPARATE
        -- concept from `expires`: a live code stays valid for ten minutes,
        -- and the door to a second one opens two minutes in.
        resend_at REAL NOT NULL DEFAULT 0,
        tries INTEGER NOT NULL DEFAULT 0,
        used_at TEXT DEFAULT '');
    CREATE INDEX IF NOT EXISTS ix_gs_otp_uid ON gs_otp(uid, created_at);

    -- The resend cooldown, and it is SERVER state on purpose. A countdown
    -- that lives only in a phone is a countdown a reload, a second device or
    -- a changed clock walks straight past.
    --
    -- One row per «gate»: the identifier that was typed, and — when it
    -- resolves to somebody — the account itself, so a second device that
    -- types the email instead of the username meets the same wall. A gate is
    -- opened for an identifier that matches NOBODY too, and carries the same
    -- ticket and the same timings, because a request for an account that does
    -- not exist has to be indistinguishable from one that does.
    CREATE TABLE IF NOT EXISTS gs_reset_gate (
        key TEXT PRIMARY KEY,
        ticket TEXT NOT NULL DEFAULT '',
        hits INTEGER NOT NULL DEFAULT 0,
        window_start REAL NOT NULL DEFAULT 0,
        issued_at REAL NOT NULL DEFAULT 0,
        resend_at REAL NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS ix_gs_reset_gate_win
        ON gs_reset_gate(window_start);

    -- Kept, not read. Signup no longer needs an invite, but the rows that
    -- recorded who was let in under the old rule are history and history does
    -- not get dropped to tidy a schema.
    CREATE TABLE IF NOT EXISTS gs_invite (
        code TEXT PRIMARY KEY,
        note TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        used_by INTEGER DEFAULT NULL,
        used_at TEXT DEFAULT '');

    CREATE TABLE IF NOT EXISTS gs_meta (
        owner INTEGER NOT NULL DEFAULT 0,
        key TEXT NOT NULL, value TEXT NOT NULL,
        PRIMARY KEY(owner, key));

    CREATE TABLE IF NOT EXISTS gs_brand (
        owner INTEGER PRIMARY KEY,
        logo_png BLOB NOT NULL,
        width INTEGER NOT NULL DEFAULT 0,
        height INTEGER NOT NULL DEFAULT 0,
        digest TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL);

    CREATE TABLE IF NOT EXISTS gs_customer (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'مشتری',
        phone TEXT DEFAULT '',
        note TEXT DEFAULT '',
        color TEXT DEFAULT '',
        open_money REAL NOT NULL DEFAULT 0,
        open_gold REAL NOT NULL DEFAULT 0,
        credit_limit REAL NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL);

    CREATE TABLE IF NOT EXISTS gs_bank (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'bank',   -- bank | cash
        card TEXT DEFAULT '',
        color TEXT DEFAULT '',
        opening REAL NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL);

    CREATE TABLE IF NOT EXISTS gs_cat (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        side TEXT NOT NULL,                  -- expense | income
        name TEXT NOT NULL,
        icon TEXT DEFAULT '',
        color TEXT DEFAULT '',
        budget REAL NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0);

    CREATE TABLE IF NOT EXISTS gs_item (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL,
        -- gold|coin|silver|stone|melted|currency
        cls TEXT NOT NULL DEFAULT 'gold',
        code TEXT DEFAULT '',
        purity REAL NOT NULL DEFAULT 750,
        weight REAL NOT NULL DEFAULT 0,      -- grams, actual purity
        count REAL NOT NULL DEFAULT 0,       -- for coins / counted goods
        -- What is really in this pile, and what it really cost — the two
        -- numbers a melt is judged against, and the reason they are RUNNING
        -- TOTALS rather than derived from `purity`: a pot of scrap is mixed.
        -- Bought at ۷۴۰ what assays at ۷۵۰, the pile gains 10.000 of `real750`
        -- and only 9.866 of `cost750`, and that gap IS the سوپاپ اطمینان.
        -- Both are in grams of 750. See `_apply_stock`.
        real750 REAL NOT NULL DEFAULT 0,
        cost750 REAL NOT NULL DEFAULT 0,
        -- «درصد تهیه» — what this piece COST in اجرت when it came in. It is
        -- written here for one reason only: so nobody sells it for less than
        -- it was bought for. It never reaches a customer's invoice.
        wage_pct REAL NOT NULL DEFAULT 0,
        -- …and the other half of that pair: what this piece is SOLD at by
        -- default. Filling these three in موجودی is the shop stating its own
        -- price list — every فروش and every خروج of this row starts from them
        -- instead of from a global default that fits nothing in particular.
        -- `sale_wage_kind` is pct | fixed | gram, because an اجرت is not
        -- always a percentage (see `invoice`).
        sale_wage_kind TEXT NOT NULL DEFAULT 'pct',
        sale_wage_val REAL NOT NULL DEFAULT 0,
        sale_profit_pct REAL NOT NULL DEFAULT 0,
        sale_vat_pct REAL NOT NULL DEFAULT 0,
        unit_price REAL NOT NULL DEFAULT 0,  -- coins & stones price per unit
        -- Which coin (emami…) or which currency (USD…) this row actually is,
        -- so the balance sheet can price it off the day's rate instead of a
        -- number somebody typed in once and never came back to.
        unit TEXT DEFAULT '',
        -- Explicit TGJU mapping for coins. NULL is an unreviewed legacy row;
        -- the empty string is the user's deliberate intrinsic-price choice.
        coin_market TEXT DEFAULT NULL,
        -- The price unit for a gemstone; its shelf weight is always grams.
        measure_unit TEXT NOT NULL DEFAULT 'g',
        -- Every آبشده in the bazaar carries a stamp and the name of the lab
        -- that assayed it. Without those two a melted bar is unidentifiable
        -- and its عیار is hearsay.
        tag TEXT DEFAULT '',
        lab TEXT DEFAULT '',
        -- ── آبشدهٔ شرطی ────────────────────────────────────────────────
        -- A bar just back from the lab whose assay has not come through yet.
        -- The انگ and the lab identify it; its عیار is a PLACEHOLDER (۷۵۰)
        -- until the number arrives, and the whole reason this is a column
        -- rather than a note is that the shelf has to be able to list them
        -- apart — «فراموش نکنیم عیار آبشده‌های شرطی‌مان را در بیاوریم».
        -- Only ever set on cls='melted'.
        conditional INTEGER NOT NULL DEFAULT 0,
        note TEXT DEFAULT '',
        -- ── پوشهٔ کارهای ساخته ──────────────────────────────────────────
        -- Which organisational folder this piece is filed under, or NULL for
        -- «no folder». A folder is NOT a shelf row (see `gs_folder`): it
        -- holds no weight, no count and no value, so nothing here changes
        -- what this row IS — only where it is listed.
        folder_id INTEGER DEFAULT NULL,
        -- Archive filing is deliberately separate from the active category:
        -- restoring a piece puts it back exactly where it was filed before.
        archive_folder_id INTEGER DEFAULT NULL,
        archived INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL);

    -- ── پوشه‌های کارهای ساخته ────────────────────────────────────────────
    -- Mohsen: «پوشه‌ها فقط دسته‌بندی‌اند — مثل «گردنبند» یا «کارخانه الماس».
    -- گردنبند قلبی که از علی می‌گیریم باید خودش یک قطعهٔ مستقل باشد که داخل
    -- پوشهٔ گردنبند می‌نشیند، نه اینکه وزنش روی خودِ پوشه جمع شود.»
    --
    -- So a folder is deliberately NOT a `gs_item`. It has no weight, no
    -- count, no عیار and no price; nothing values it, nothing sells from it
    -- and nothing melts it. It is a label a piece can be filed under, and a
    -- piece may have none. Deleting one frees its pieces; it never takes a
    -- gram with it.
    CREATE TABLE IF NOT EXISTS gs_folder (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        name TEXT NOT NULL,
        note TEXT DEFAULT '',
        purpose TEXT NOT NULL DEFAULT 'active', -- active | archive
        item_cls TEXT NOT NULL DEFAULT 'gold',
        archived INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS ix_gs_folder_owner ON gs_folder(owner, name);
    CREATE INDEX IF NOT EXISTS ix_gs_item_folder ON gs_item(owner, folder_id);
    CREATE INDEX IF NOT EXISTS ix_gs_item_archive_folder ON gs_item(owner, archive_folder_id);
    CREATE INDEX IF NOT EXISTS ix_gs_folder_scope ON gs_folder(owner, purpose, item_cls, name);

    CREATE TABLE IF NOT EXISTS gs_txn (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        ts TEXT NOT NULL,
        day TEXT NOT NULL,
        kind TEXT NOT NULL,
        customer_id INTEGER REFERENCES gs_customer(id) ON DELETE CASCADE,
        bank_id INTEGER REFERENCES gs_bank(id) ON DELETE SET NULL,
        cat_id INTEGER REFERENCES gs_cat(id) ON DELETE SET NULL,
        item_id INTEGER REFERENCES gs_item(id) ON DELETE SET NULL,
        title TEXT DEFAULT '',
        -- the three books, always all present, always customer-perspective
        money REAL NOT NULL DEFAULT 0,
        gold REAL NOT NULL DEFAULT 0,
        -- Obligations that are not gold and not money: coins, currency and
        -- silver owed in KIND. `unit` says in what, `pend` how many.
        unit TEXT DEFAULT '',
        pend REAL NOT NULL DEFAULT 0,
        -- how the numbers above were arrived at, frozen forever
        trade TEXT DEFAULT '',               -- item|gold|coin|currency|silver
        delivered INTEGER NOT NULL DEFAULT 0,
        link TEXT DEFAULT '',                -- ties the two halves of a حواله
        peer_id INTEGER DEFAULT NULL,        -- the other side, when a customer
        peer_kind TEXT DEFAULT '',           -- cust | bank | cat
        peer_label TEXT DEFAULT '',          -- …and its name, frozen
        -- '' for an ordinary حواله (debtor → creditor). 'read' for a
        -- حواله‌خوانی: one customer holding a balance WITH the shop
        -- tells it to hand part of that balance to another customer, so both
        -- sides of the pair move the opposite way a normal حواله would.
        mode TEXT DEFAULT '',
        tag TEXT DEFAULT '',                 -- انگ, for آبشده
        lab TEXT DEFAULT '',                 -- اسم آزمایشگاه
        weight REAL NOT NULL DEFAULT 0,
        -- `purity` is the عیار THE DEAL WAS STRUCK AT, and it always was: it
        -- is what `to750` turns into the customer's grams, so every row ever
        -- written keeps meaning exactly what it meant. `purity_real` is the
        -- new one — what the metal ASSAYS at. Zero means «the same», which is
        -- what an old row is saying, and what most rows will always say.
        --
        -- Taking a 750 necklace at 740 is not a discount and not a mistake,
        -- it is the trade: after the pot, a lot of gold does not stand at 750.
        purity REAL NOT NULL DEFAULT 750,
        purity_real REAL NOT NULL DEFAULT 0,
        -- What this row actually took off a shelf, in grams of 750: its metal
        -- and its cost. Written only for rows that DRAW from a pile, because a
        -- pile is mixed and «a proportional share» computed again at delete
        -- time would be a share of a different pile. Stored, so undoing an
        -- entry puts back precisely what it removed.
        draw750 REAL NOT NULL DEFAULT 0,
        draw_cost REAL NOT NULL DEFAULT 0,
        rate REAL NOT NULL DEFAULT 0,
        wage_kind TEXT DEFAULT 'pct',        -- pct | gram | fixed
        wage_val REAL NOT NULL DEFAULT 0,
        -- تخفیف, and it is part of the DOCUMENT rather than a smaller number
        -- typed into the total. «اجرت پنج درصد بود، یک درصد تخفیف دادم» is two
        -- facts, and a receipt that prints only the four percent has thrown
        -- away the one the customer came for. `disc_pct` is percentage POINTS
        -- off the اجرت, `disc_amt` a flat amount, and `disc_val` freezes what
        -- was actually taken off after the cap (never more than the work).
        disc_pct REAL NOT NULL DEFAULT 0,
        disc_amt REAL NOT NULL DEFAULT 0,
        disc_val REAL NOT NULL DEFAULT 0,
        -- The RATE the profit was struck at, beside the amount it produced.
        -- A row that keeps only the amount cannot be reopened without guessing
        -- the percentage back out of a division — and on «خروج جنس» the
        -- percentage is applied to the WEIGHT, where there is no amount to
        -- divide at all.
        profit_pct REAL NOT NULL DEFAULT 0,
        gold_value REAL NOT NULL DEFAULT 0,
        wage_amt REAL NOT NULL DEFAULT 0,
        profit_amt REAL NOT NULL DEFAULT 0,
        vat_amt REAL NOT NULL DEFAULT 0,
        total REAL NOT NULL DEFAULT 0,
        count REAL NOT NULL DEFAULT 0,
        gem_item_id INTEGER DEFAULT NULL,
        gem_label TEXT DEFAULT '',
        gem_qty REAL NOT NULL DEFAULT 0,
        gem_unit TEXT DEFAULT '',
        gem_weight REAL NOT NULL DEFAULT 0,
        gem_unit_price REAL NOT NULL DEFAULT 0,
        gem_value REAL NOT NULL DEFAULT 0,
        note TEXT DEFAULT '',
        -- The آبشده this entry brought in was «شرطی» — taken on a provisional
        -- ۷۵۰ because the assay was not back. Kept on the ENTRY as well as on
        -- the shelf so a receipt written that day still says so.
        conditional INTEGER NOT NULL DEFAULT 0,
        -- Set only on the bookkeeping rows generated by an investment
        -- settlement. Those rows are edited through the settlement, never as
        -- a free-standing transaction, or the contract and the books drift.
        investment_settlement_id INTEGER DEFAULT NULL,
        source_invoice_id INTEGER DEFAULT NULL,
        source_delivery_id INTEGER DEFAULT NULL,
        client_ref TEXT DEFAULT '',
        mesghal REAL DEFAULT NULL,
        created_at TEXT NOT NULL);

    CREATE INDEX IF NOT EXISTS gs_txn_cust ON gs_txn(owner, customer_id, id DESC);
    CREATE INDEX IF NOT EXISTS gs_txn_day  ON gs_txn(owner, day);
    CREATE INDEX IF NOT EXISTS gs_txn_kind ON gs_txn(owner, kind, day);
    CREATE INDEX IF NOT EXISTS gs_txn_gem_item_idx
        ON gs_txn(owner, gem_item_id, ts, id);

    -- ── چند نگین روی یک محصول ────────────────────────────────────────────
    -- Mohsen: «تعدد نگین اعمال شود. ممکنه که چند تا نگین تو یه محصول
    -- وجود داشته باشه.» A ring is not one stone: it is a زمرد in the middle
    -- and eight برلیان around it, at two different prices, and a form with
    -- one stone box makes the shopkeeper choose which of them to write down.
    --
    -- The stones of a row live HERE, and this table is the truth. The seven
    -- `gem_*` columns on gs_txn stay, and stay meaningful — the first stone's
    -- identity, and the TOTAL weight and value — so every row written before
    -- today still reads exactly as it did, and so does every query that only
    -- wants to know «did this entry carry a stone, and what was it worth».
    CREATE TABLE IF NOT EXISTS gs_txn_gem (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        txn_id INTEGER NOT NULL,
        seq INTEGER NOT NULL DEFAULT 0,
        item_id INTEGER,
        label TEXT DEFAULT '',
        qty REAL NOT NULL DEFAULT 0,
        unit TEXT DEFAULT '',
        weight REAL NOT NULL DEFAULT 0,
        unit_price REAL NOT NULL DEFAULT 0,
        value REAL NOT NULL DEFAULT 0);

    CREATE INDEX IF NOT EXISTS gs_txn_gem_of ON gs_txn_gem(txn_id, seq);
    CREATE INDEX IF NOT EXISTS gs_txn_gem_shelf
        ON gs_txn_gem(owner, item_id);
    CREATE UNIQUE INDEX IF NOT EXISTS gs_txn_source_invoice_idx
        ON gs_txn(source_invoice_id) WHERE source_invoice_id IS NOT NULL;

    CREATE TABLE IF NOT EXISTS gs_cheque (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        customer_id INTEGER REFERENCES gs_customer(id) ON DELETE SET NULL,
        dir TEXT NOT NULL,                   -- in | out
        amount REAL NOT NULL DEFAULT 0,
        due_day TEXT NOT NULL,
        bank_name TEXT DEFAULT '',
        serial TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',  -- pending|cashed|returned
        note TEXT DEFAULT '',
        created_at TEXT NOT NULL);

    -- A contract allocates PART of a customer's existing balance. It does not
    -- move that balance: Ali may be owed 100 grams while only 50 grams of it
    -- earns a monthly return. `direction` says who pays that return.
    CREATE TABLE IF NOT EXISTS gs_investment (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        customer_id INTEGER NOT NULL REFERENCES gs_customer(id)
            ON DELETE CASCADE,
        direction TEXT NOT NULL,             -- pay | receive
        principal_unit TEXT NOT NULL,        -- money | gold | item:N | cur:X
        principal_qty REAL NOT NULL DEFAULT 0,
        profit_mode TEXT NOT NULL DEFAULT 'fixed', -- fixed | percent
        profit_value REAL NOT NULL DEFAULT 0,
        profit_unit TEXT NOT NULL,
        start_day TEXT NOT NULL,
        next_due_day TEXT NOT NULL,
        -- The Jalali day-of-month the سررسید is pinned to, kept separately
        -- because `next_due_day` may have been clamped by a short month.
        due_anchor INTEGER NOT NULL DEFAULT 0,
        last_settled_day TEXT DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1,
        note TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS ix_gs_investment_due
        ON gs_investment(owner, active, next_due_day);
    CREATE INDEX IF NOT EXISTS ix_gs_investment_customer
        ON gs_investment(owner, customer_id);

    -- One row freezes one month's return and its monetary valuation. The two
    -- transaction ids are the customer-account accrual (when paid in kind)
    -- and the income/expense row that always exists.
    CREATE TABLE IF NOT EXISTS gs_investment_settlement (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        investment_id INTEGER NOT NULL REFERENCES gs_investment(id)
            ON DELETE CASCADE,
        due_day TEXT NOT NULL,
        paid_day TEXT NOT NULL,
        profit_qty REAL NOT NULL DEFAULT 0,
        profit_unit TEXT NOT NULL,
        method TEXT NOT NULL,                 -- balance | cash
        unit_rate REAL NOT NULL DEFAULT 0,
        money_value REAL NOT NULL DEFAULT 0,
        bank_id INTEGER REFERENCES gs_bank(id) ON DELETE SET NULL,
        cat_id INTEGER REFERENCES gs_cat(id) ON DELETE SET NULL,
        account_txn_id INTEGER DEFAULT NULL,
        flow_txn_id INTEGER DEFAULT NULL,
        note TEXT DEFAULT '',
        created_at TEXT NOT NULL);
    CREATE UNIQUE INDEX IF NOT EXISTS ix_gs_investment_settlement_contract
        ON gs_investment_settlement(owner, investment_id, due_day DESC);

    CREATE TABLE IF NOT EXISTS gs_rate (
        owner INTEGER NOT NULL DEFAULT 0,
        day TEXT NOT NULL,
        mesghal REAL NOT NULL DEFAULT 0,
        gram18 REAL NOT NULL DEFAULT 0,
        ounce REAL NOT NULL DEFAULT 0,
        usd REAL NOT NULL DEFAULT 0,
        coins TEXT NOT NULL DEFAULT '{}',
        currencies TEXT NOT NULL DEFAULT '{}',
        silver REAL NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT 'legacy',
        source_at TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        saved_at TEXT NOT NULL,
        PRIMARY KEY(owner, day));

    -- «بیلان»: one row is one day's photograph of the whole shop, reduced to
    -- a single number — how many grams of 750 everything the shop owns and is
    -- owed comes to. Kept as a stored snapshot rather than recomputed from
    -- history because the answer depends on the rate that was true that
    -- morning, and that rate is gone by next month.
    CREATE TABLE IF NOT EXISTS gs_balance (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        day TEXT NOT NULL,
        gram18 REAL NOT NULL DEFAULT 0,
        gold REAL NOT NULL DEFAULT 0,        -- grams of 750, the whole shop
        money REAL NOT NULL DEFAULT 0,       -- its value at that day's rate
        lines TEXT NOT NULL DEFAULT '[]',
        note TEXT DEFAULT '',
        created_at TEXT NOT NULL);

    -- «ذوب» — one trip to the furnace. Anything off the shelf may go in (see
    -- `MELTABLE`), one bar comes out, and the row keeps enough to answer the
    -- only question that matters: did we make or lose metal on it?
    --
    -- Three weights, never two, because they measure three different things:
    --   in_real  — what went in ASSAYED at, in grams of 750
    --   in_cost  — what we PAID for it, in grams of 750 (the lower عیار)
    --   out750   — what came back out of the crucible
    -- out750 − in_real is the furnace's own loss and it is nearly always
    -- negative. out750 − fee − in_cost is the shop's profit, and it is
    -- positive exactly when the buying margin covered that loss. Reporting
    -- only the second would hide a furnace that is eating gold; only the
    -- first would call every ordinary melt a loss.
    --
    -- `lines` freezes the inputs — name, weight, and the real/cost grams drawn
    -- from each pile — so deleting a melt can put back precisely what it took,
    -- and so a melt from last spring still says which piles it emptied even
    -- after those rows are gone.
    --
    -- `fee_weight` is what the melter keeps: ذوبکاری is not paid in money, it
    -- is taken out of the bar. So `out_weight` is what the furnace produced
    -- and `out_weight − fee_weight` is what actually reached our shelf — and
    -- the profit is judged on the second, because the first is a weight we
    -- never owned.
    CREATE TABLE IF NOT EXISTS gs_melt (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        day TEXT NOT NULL,
        title TEXT DEFAULT '',
        lines TEXT NOT NULL DEFAULT '[]',
        in_weight REAL NOT NULL DEFAULT 0,
        in_real REAL NOT NULL DEFAULT 0,
        in_cost REAL NOT NULL DEFAULT 0,
        out_weight REAL NOT NULL DEFAULT 0,
        out_purity REAL NOT NULL DEFAULT 0,
        out750 REAL NOT NULL DEFAULT 0,
        fee_weight REAL NOT NULL DEFAULT 0,
        item_id INTEGER REFERENCES gs_item(id) ON DELETE SET NULL,
        tag TEXT DEFAULT '',
        lab TEXT DEFAULT '',
        note TEXT DEFAULT '',
        created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS ix_gs_melt_day ON gs_melt(owner, day);

    CREATE TABLE IF NOT EXISTS gs_close (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL DEFAULT 0,
        day TEXT NOT NULL,
        bank_id INTEGER REFERENCES gs_bank(id) ON DELETE CASCADE,
        book REAL NOT NULL DEFAULT 0,
        real REAL NOT NULL DEFAULT 0,
        diff REAL NOT NULL DEFAULT 0,
        note TEXT DEFAULT '',
        closed_at TEXT NOT NULL,
        UNIQUE(owner, day, bank_id));

    CREATE TABLE IF NOT EXISTS gs_notification (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender_user_id INTEGER NOT NULL,
        sender_name TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'silent',
        audience TEXT NOT NULL DEFAULT 'all',
        created_at TEXT NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0);

    CREATE TABLE IF NOT EXISTS gs_notification_recipient (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        notification_id INTEGER NOT NULL REFERENCES gs_notification(id) ON DELETE CASCADE,
        recipient_user_id INTEGER NOT NULL,
        read_at TEXT DEFAULT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(notification_id, recipient_user_id));

    CREATE INDEX IF NOT EXISTS ix_gs_notif_recip_user
        ON gs_notification_recipient(recipient_user_id, read_at);
    CREATE INDEX IF NOT EXISTS ix_gs_notif_recip_notif
        ON gs_notification_recipient(notification_id);

    /* One row per DEVICE, not per person: a shopkeeper with a phone and a
       laptop is two rows, and losing one must never silence the other. The
       endpoint is the identity — the browser mints a new one whenever it
       feels like it, so `user_id` is deliberately NOT part of the key: the
       same endpoint arriving for a second account means the device changed
       hands, and the row moves rather than doubling. */
    CREATE TABLE IF NOT EXISTS gs_push_sub (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        endpoint TEXT NOT NULL UNIQUE,
        p256dh TEXT NOT NULL,
        auth TEXT NOT NULL,
        agent TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        seen_at TEXT NOT NULL DEFAULT '',
        last_ok TEXT NOT NULL DEFAULT '',
        last_error TEXT NOT NULL DEFAULT '',
        fails INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS ix_gs_push_sub_user ON gs_push_sub(user_id);

    /* A MISSING row means both switches are on. That is the whole reason
       there is no NOT NULL default to argue with: «روشن برای همه» has to be
       true for an account created before this table existed, for one created
       tomorrow, and for one whose row somebody deleted. */
    CREATE TABLE IF NOT EXISTS gs_push_pref (
        user_id INTEGER PRIMARY KEY,
        push_on INTEGER NOT NULL DEFAULT 1,
        daily_on INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL DEFAULT '');

    CREATE TABLE IF NOT EXISTS gs_ticket (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner INTEGER NOT NULL,
        username TEXT NOT NULL,
        category TEXT NOT NULL,
        message TEXT NOT NULL,
        contact TEXT DEFAULT '',
        ip TEXT DEFAULT '',
        user_agent TEXT DEFAULT '',
        email_status TEXT DEFAULT '',
        email_ref TEXT DEFAULT '',
        created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS ix_gs_ticket_owner ON gs_ticket(owner, created_at);
    """)
    conn.commit()


# ── which data migrations may run, and when ─────────────────────────────────
# Every version of عیار — Mohsen's admin build, each prepared candidate, and
# the one published build the shops actually use — opens the SAME ledger file.
# Code is released one version at a time; the data underneath is shared by all
# of them at once.
#
# So a migration has to be classified before it is written:
#
#   backward-compatible — the PUBLISHED build still reads the result exactly
#       as it read the input. Adding a column, filling a default, repairing a
#       row nobody's version disagrees about. Safe at startup.
#
#   breaking — the published build reads the result DIFFERENTLY. Splitting the
#       single `silver` unit into `silver:925/995/999.9` is the example: the
#       published build matches silver by that exact string, so a migrated row
#       stops being silver to it — it reads as gold, priced at the gold rate.
#
# On 2026-09-13 a breaking silver migration ran at admin startup and reached a
# real shop's ledger through the shared file, hours before anything was
# published. A breaking migration therefore waits for its «مرکز انتشار» update
# to actually be public, and the gate FAILS CLOSED: if the control plane
# cannot be read, the answer is «not published», never «go ahead».
#
# A data migration must never change the SCHEMA. Every release image refuses
# to open a ledger whose `sqlite_master` fingerprint differs from the one it
# was prepared against (`ayar_web.schema_digest`). The first cut of this
# record was its own table, `gs_migration`; on a copy of the live ledger that
# one CREATE TABLE made the just-published build exit on every restart. So
# the record is a system row in `gs_meta` (owner −1), keyed `migration:<id>`.
#
# There is no worker and nothing to poll. The gate is a read of one row, taken
# when a process opens the ledger; the published build carries the new code
# and reads legacy rows correctly, so the migration applying on the next start
# of the admin process after Publish is soon enough.
_MIGRATION_KEY = "migration:"


def _release_control_path():
    """The release control database, wherever this process can see it.

    Web images mount it at /releases, the admin container re-mounts the host
    directory under /host, and a shell on the host has the real path. All
    three are read-only here: nothing in the ledger ever writes release state.
    """
    explicit = _s(os.environ.get("AYAR_RELEASE_DB"), 300)
    if explicit:
        return explicit
    for path in ("/releases/control.sqlite",
                 "/host/var/lib/ayar-releases/control.sqlite",
                 "/var/lib/ayar-releases/control.sqlite"):
        if os.path.exists(path):
            return path
    return ""


def update_is_public(update_id):
    """Has this update actually been published to the shops?

    `AYAR_MIGRATION_GATE` is the explicit override a test or a one-off repair
    sets; `AYAR_ISOLATED` is a database with no customers in it at all. Every
    other answer comes from the control plane, and any doubt reads as «no».
    """
    override = _s(os.environ.get("AYAR_MIGRATION_GATE"), 16).strip().lower()
    if override in ("open", "1", "on"):
        return True
    if override in ("closed", "0", "off"):
        return False
    if os.environ.get("AYAR_ISOLATED") == "1":
        return True
    path = _release_control_path()
    if not path or not os.path.exists(path):
        return False
    try:
        ctl = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        try:
            row = ctl.execute(
                "SELECT state FROM update_state WHERE id=?",
                (_s(update_id, 64),)).fetchone()
        finally:
            ctl.close()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == "public"


def migration_record(conn, mid):
    """What an applied data migration left behind, or None. Read-only.

    The record says when it ran, which build ran it, how many rows moved, how
    many were left for a person, and where the snapshot taken just before it
    lives — everything a data rollback needs, in one row.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='gs_meta'").fetchone():
        return None
    row = conn.execute("SELECT value FROM gs_meta WHERE owner=? AND key=?",
                       (_SYSTEM_OWNER, _MIGRATION_KEY + mid)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return {"id": mid, "unreadable": True}


def migration_applied(conn, mid):
    return migration_record(conn, mid) is not None


def _migration_mark(conn, mid, record):
    # INSERT OR IGNORE: the first record is the audit trail and is never
    # rewritten by a later run.
    conn.execute("INSERT OR IGNORE INTO gs_meta(owner,key,value) VALUES(?,?,?)",
                 (_SYSTEM_OWNER, _MIGRATION_KEY + mid,
                  json.dumps(record, ensure_ascii=False, sort_keys=True)))


def _migration_backup_dir(db_file):
    explicit = _s(os.environ.get("AYAR_MIGRATION_BACKUP_DIR"), 300)
    if explicit:
        return explicit
    # The admin container bind-mounts the host's backup directory at the same
    # path, so a snapshot taken in there is where the host's tools look.
    if os.path.isdir("/root/mohsen-backups") and os.access("/root/mohsen-backups", os.W_OK):
        return "/root/mohsen-backups"
    return os.path.join(os.path.dirname(db_file) or ".", "migration-backups")


def _snapshot_before_migration(conn, mid):
    """A consistent copy of the whole ledger, taken before the first row moves."""
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file = row[2] if row else ""
    if not db_file:
        raise sqlite3.OperationalError("an in-memory ledger cannot be snapshotted")
    folder = _migration_backup_dir(db_file)
    os.makedirs(folder, exist_ok=True)
    # Unique by construction: VACUUM INTO refuses to overwrite, and two runs in
    # the same second (a retry, a test) must not collide into a failed snapshot.
    path = os.path.join(folder, "ayar-migration-%s-%s-%s.sqlite" % (
        mid, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), secrets.token_hex(4)))
    conn.execute("VACUUM INTO ?", (path,))
    return path


def _migrate(conn):
    """Bring a pre-ownership database (shipped 2026-08-18) up to this schema.

    The module went live for a few hours without per-user ledgers, so a real
    database out there may already hold rows. Those rows belong to the admin,
    which is owner 0 — exactly the DEFAULT the new columns carry, so plain
    ADD COLUMN is a correct and lossless migration for most tables.

    The three tables whose PRIMARY KEY had to grow an `owner` cannot be
    ALTERed in place, so they are copied through a rebuild.
    """
    def cols(table):
        return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}

    def exists(table):
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone() is not None

    for table in ("gs_customer", "gs_bank", "gs_cat", "gs_item", "gs_txn",
                  "gs_cheque"):
        if exists(table) and "owner" not in cols(table):
            conn.execute("ALTER TABLE %s ADD COLUMN owner INTEGER NOT NULL "
                         "DEFAULT 0" % table)

    # gs_meta: PRIMARY KEY(key) → PRIMARY KEY(owner, key)
    if exists("gs_meta") and "owner" not in cols("gs_meta"):
        conn.executescript("""
            ALTER TABLE gs_meta RENAME TO gs_meta_old;
            CREATE TABLE gs_meta (owner INTEGER NOT NULL DEFAULT 0,
                key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(owner,key));
            INSERT INTO gs_meta(owner,key,value)
                SELECT 0, key, value FROM gs_meta_old;
            DROP TABLE gs_meta_old;""")

    # gs_rate: PRIMARY KEY(day) → PRIMARY KEY(owner, day)
    if exists("gs_rate") and "owner" not in cols("gs_rate"):
        conn.executescript("""
            ALTER TABLE gs_rate RENAME TO gs_rate_old;
            CREATE TABLE gs_rate (owner INTEGER NOT NULL DEFAULT 0,
                day TEXT NOT NULL, mesghal REAL NOT NULL DEFAULT 0,
                gram18 REAL NOT NULL DEFAULT 0, ounce REAL NOT NULL DEFAULT 0,
                usd REAL NOT NULL DEFAULT 0, coins TEXT NOT NULL DEFAULT '{}',
                saved_at TEXT NOT NULL, PRIMARY KEY(owner, day));
            INSERT INTO gs_rate(owner,day,mesghal,gram18,ounce,usd,coins,saved_at)
                SELECT 0,day,mesghal,gram18,ounce,usd,coins,saved_at
                FROM gs_rate_old;
            DROP TABLE gs_rate_old;""")

    # gs_close: UNIQUE(day,bank_id) → UNIQUE(owner,day,bank_id)
    if exists("gs_close") and "owner" not in cols("gs_close"):
        conn.executescript("""
            ALTER TABLE gs_close RENAME TO gs_close_old;
            CREATE TABLE gs_close (id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner INTEGER NOT NULL DEFAULT 0, day TEXT NOT NULL,
                bank_id INTEGER REFERENCES gs_bank(id) ON DELETE CASCADE,
                book REAL NOT NULL DEFAULT 0, real REAL NOT NULL DEFAULT 0,
                diff REAL NOT NULL DEFAULT 0, note TEXT DEFAULT '',
                closed_at TEXT NOT NULL, UNIQUE(owner, day, bank_id));
            INSERT INTO gs_close(owner,day,bank_id,book,real,diff,note,closed_at)
                SELECT 0,day,bank_id,book,real,diff,note,closed_at
                FROM gs_close_old;
            DROP TABLE gs_close_old;""")

    # The columns added on 2026-08-19 for coins, currency, silver and the
    # balance sheet. Every one of them has a DEFAULT that means «this row is
    # the old kind of row», so an old ledger keeps reading exactly as it did.
    # This runs LAST on purpose: the rebuilds above recreate three tables from
    # their old shape, and adding columns before that would just drop them.
    for table, added in (
        ("gs_item", [("unit", "TEXT DEFAULT ''"), ("tag", "TEXT DEFAULT ''"),
                     ("lab", "TEXT DEFAULT ''")]),
        ("gs_txn", [("unit", "TEXT DEFAULT ''"),
                    ("pend", "REAL NOT NULL DEFAULT 0"),
                    ("trade", "TEXT DEFAULT ''"),
                    ("delivered", "INTEGER NOT NULL DEFAULT 0"),
                    ("tag", "TEXT DEFAULT ''"), ("lab", "TEXT DEFAULT ''"),
                    ("link", "TEXT DEFAULT ''"),
                    ("peer_id", "INTEGER DEFAULT NULL"),
                    # A حواله can now land on a bank or on an expense/income
                    # folder, and neither of those is a `peer_id`. The other
                    # side's NAME is written onto the row instead — a label on
                    # a historical entry should say what it said that day,
                    # even if the account is renamed or deleted later.
                    ("peer_label", "TEXT DEFAULT ''"),
                    ("peer_kind", "TEXT DEFAULT ''"),
                    # 'read' marks a حواله‌خوانی half — see the CREATE TABLE
                    # comment above. '' (an ordinary حواله) for every row an
                    # existing ledger already has.
                    ("mode", "TEXT DEFAULT ''"),
                    ("profit_pct", "REAL NOT NULL DEFAULT 0"),
                    ("investment_settlement_id", "INTEGER DEFAULT NULL")]),
        # ── the price list on the shelf, and تخفیف on the invoice
        # (2026-09-05) ────────────────────────────────────────────────────
        # Every default is «this row is the old kind of row»: zero sale
        # percentages mean «nothing stated here», which is what a shelf
        # written before today is saying, and the form then falls back to the
        # shop-wide settings exactly as it always did. Zero discount is what
        # every existing entry gave.
        ("gs_item", [("sale_wage_kind", "TEXT NOT NULL DEFAULT 'pct'"),
                     ("sale_wage_val", "REAL NOT NULL DEFAULT 0"),
                     ("sale_profit_pct", "REAL NOT NULL DEFAULT 0"),
                     ("sale_vat_pct", "REAL NOT NULL DEFAULT 0"),
                     # ── پوشهٔ کارهای ساخته (2026-09-08) ─────────────────
                     # NULL is «no folder», which is what every piece already
                     # on a shelf is: filing is something the shop does from
                     # now on, never something a migration decides for it.
                     ("folder_id", "INTEGER DEFAULT NULL")]),
        ("gs_txn", [("disc_pct", "REAL NOT NULL DEFAULT 0"),
                    ("disc_amt", "REAL NOT NULL DEFAULT 0"),
                    ("disc_val", "REAL NOT NULL DEFAULT 0")]),
        ("gs_investment", [("due_anchor", "INTEGER NOT NULL DEFAULT 0")]),
        ("gs_rate", [("currencies", "TEXT NOT NULL DEFAULT '{}'"),
                     ("silver", "REAL NOT NULL DEFAULT 0"),
                     # `legacy` lets the first online refresh replace a rate
                     # written by an older build without pretending it came
                     # from a person or from TGJU.
                     ("source", "TEXT NOT NULL DEFAULT 'legacy'"),
                     ("source_at", "TEXT NOT NULL DEFAULT ''"),
                     ("source_url", "TEXT NOT NULL DEFAULT ''")]),
    ):
        if not exists(table):
            continue
        have = cols(table)
        for name, decl in added:
            if name not in have:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s"
                             % (table, name, decl))

    # ── the two عیارها, and the cost basis behind ذوب (2026-08-27) ──────────
    # `purity_real` defaults to 0 = «same as the deal», which is precisely what
    # every row written before today meant, so no statement moves by a gram.
    #
    # The shelf is the one place that cannot start at zero. `real750` and
    # `cost750` are RUNNING totals, and a pile that already holds 210 grams
    # would otherwise claim to hold nothing until its next purchase — and then
    # claim the next purchase is all of it. So they are seeded from what the
    # shelf says today: at one عیار, bought at that عیار, which is the only
    # history this database has and is true of every row in it.
    if exists("gs_txn"):
        have = cols("gs_txn")
        for name in ("purity_real", "draw750", "draw_cost"):
            if name not in have:
                conn.execute("ALTER TABLE gs_txn ADD COLUMN %s "
                             "REAL NOT NULL DEFAULT 0" % name)
    if exists("gs_item") and "real750" not in cols("gs_item"):
        conn.execute("ALTER TABLE gs_item ADD COLUMN real750 "
                     "REAL NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE gs_item ADD COLUMN cost750 "
                     "REAL NOT NULL DEFAULT 0")
        conn.execute(
            "UPDATE gs_item SET real750=weight*purity/%d, "
            "cost750=weight*purity/%d WHERE cls IN ('gold','melted','scrap')"
            % (BASE_PURITY, BASE_PURITY))

    # ── the melter's fee, and the pot that stopped being a pot (2026-08-28) ──
    # Zero is the truth about every melt written before today: whatever the
    # melter kept was never recorded, so the shelf and the verdict both stand
    # exactly where they stood.
    if exists("gs_melt") and "fee_weight" not in cols("gs_melt"):
        conn.execute("ALTER TABLE gs_melt ADD COLUMN fee_weight "
                     "REAL NOT NULL DEFAULT 0")
    # «قوطی ذوب» was a container this app invented — and Mohsen's point is that
    # a shop does not own one: broken gold is stock like any other, and it goes
    # to the furnace only if and when he decides. The gold does not move; only
    # the row's name does, and only where it is still the name we gave it.
    if exists("gs_item"):
        conn.execute("UPDATE gs_item SET name=? WHERE name='قوطی ذوب' "
                     "AND cls='scrap' AND NOT EXISTS (SELECT 1 FROM gs_item b "
                     "WHERE b.owner=gs_item.owner AND b.name=?)",
                     (SCRAP_POT, SCRAP_POT))

    # ── قیمت‌ها اعشار ندارند (2026-09-05) ───────────────────────────────────
    # Mohsen's rule is about the whole system, not about new rows: «برای همهٔ
    # قیمت‌های تومانی یا ریالی در کل سیستم نیازی به ارقام اعشاری نیست.» So the
    # prices already written are rounded once, here, and every path that writes
    # one from now on rounds it itself (`rm`).
    #
    # This is safe in a way almost no ledger migration is: the largest change
    # any single row can take is half a ریال, which is smaller than the
    # smallest coin that has ever existed. What it buys is that a stored
    # ۷٬۴۴۹٬۸۹۹٫۲۳ can no longer come back into a rate box and be divided into
    # a weight. Weights are deliberately untouched — a gram has thousandths.
    #
    # Marked done under owner −1, the shelf that belongs to the system rather
    # than to any ledger, so `wipe_all`/`delete_user` cannot take the marker
    # with somebody's books and make it run a second time.
    if exists("gs_meta") and exists("gs_txn"):
        done = conn.execute(
            "SELECT 1 FROM gs_meta WHERE owner=? AND key=?",
            (_SYSTEM_OWNER, _ROUNDED_KEY)).fetchone()
        if not done:
            for table, columns in (
                ("gs_txn", ("money", "rate", "mesghal", "gold_value",
                            "wage_amt", "profit_amt", "vat_amt", "total")),
                ("gs_item", ("unit_price",)),
                ("gs_rate", ("gram18", "mesghal", "usd", "silver")),
                ("gs_bank", ("opening",)),
                ("gs_customer", ("open_money",)),
                ("gs_close", ("book", "real", "diff")),
            ):
                if not exists(table):
                    continue
                have = cols(table)
                for col in columns:
                    if col in have:
                        conn.execute(
                            "UPDATE %s SET %s=CAST(ROUND(%s) AS REAL) "
                            "WHERE %s IS NOT NULL AND %s<>ROUND(%s)"
                            % (table, col, col, col, col, col))
            conn.execute("INSERT OR REPLACE INTO gs_meta(owner,key,value) "
                         "VALUES(?,?,?)",
                         (_SYSTEM_OWNER, _ROUNDED_KEY, json.dumps(True)))

    # ── accounts grew contact details and a plan (2026-08-27) ───────────────
    # An account made under the old rule has no email and no phone, and that is
    # exactly the state the app now refuses to work in — on purpose: it asks
    # for them at the door and will not go further until it has them. The plan
    # column defaults to 'demo', but a user who existed BEFORE this migration
    # was invited by hand, so they are grandfathered straight to pro with no
    # expiry. Nobody loses access to a ledger they were already keeping.
    if exists("gs_user"):
        have = cols("gs_user")
        fresh = "plan" not in have
        for name, decl in (("email", "TEXT DEFAULT ''"),
                           ("phone", "TEXT DEFAULT ''"),
                           ("plan", "TEXT NOT NULL DEFAULT 'demo'"),
                           ("plan_until", "TEXT DEFAULT ''"),
                           ("note", "TEXT DEFAULT ''"),
                           ("token_ver", "INTEGER NOT NULL DEFAULT 0")):
            if name not in have:
                conn.execute("ALTER TABLE gs_user ADD COLUMN %s %s"
                             % (name, decl))
        if fresh:
            conn.execute("UPDATE gs_user SET plan='pro', plan_until=''")

    # Coins describe THEMSELVES now (name, weight, عیار), instead of pointing
    # at one of five official mints. A row written under the old rule knows
    # only its base type, so its weight is filled in from that table once —
    # after which the shop can correct it like any other number.
    if exists("gs_item") and "unit" in cols("gs_item"):
        for key, spec in COINS.items():
            conn.execute(
                "UPDATE gs_item SET weight=?, purity=? WHERE cls='coin' "
                "AND unit=? AND (weight IS NULL OR weight<=0)",
                (spec["g"], spec["purity"], "coin:" + key))

    # Additive gemstone/explicit-coin migration (2026-08-31).  A NULL mapping
    # is intentionally not guessed at runtime: only unmistakable old labels
    # are filled once, leaving ambiguous commercial names for review.
    if exists("gs_item"):
        have = cols("gs_item")
        if "coin_market" not in have:
            conn.execute("ALTER TABLE gs_item ADD COLUMN coin_market TEXT DEFAULT NULL")
        if "measure_unit" not in have:
            conn.execute("ALTER TABLE gs_item ADD COLUMN measure_unit TEXT NOT NULL DEFAULT 'g'")
        # آبشدهٔ شرطی (2026-09-07). Every bar already on a shelf was taken at a
        # known عیار, so 0 — «قطعی» — is exactly what an old row means.
        if "conditional" not in have:
            conn.execute("ALTER TABLE gs_item ADD COLUMN conditional "
                         "INTEGER NOT NULL DEFAULT 0")
        # Inventory archive (2026-09-14) is metadata only. Existing archived
        # rows deliberately keep a NULL folder and appear as legacy/unfiled.
        if "archive_folder_id" not in have:
            conn.execute("ALTER TABLE gs_item ADD COLUMN archive_folder_id "
                         "INTEGER DEFAULT NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_gs_item_archive_folder "
                     "ON gs_item(owner, archive_folder_id)")
    if exists("gs_folder"):
        have = cols("gs_folder")
        if "purpose" not in have:
            conn.execute("ALTER TABLE gs_folder ADD COLUMN purpose "
                         "TEXT NOT NULL DEFAULT 'active'")
        if "item_cls" not in have:
            conn.execute("ALTER TABLE gs_folder ADD COLUMN item_cls "
                         "TEXT NOT NULL DEFAULT 'gold'")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_gs_folder_scope "
                     "ON gs_folder(owner, purpose, item_cls, name)")
        aliases = {
            "امامی": "emami", "طرح جدید": "emami", "تمام 86": "emami",
            "تمام ۸۶": "emami", "تمام بالا": "emami", "تاریخ بالا": "emami",
            "بهار آزادی": "bahar", "طرح قدیم": "bahar", "زیر 86": "bahar",
            "زیر ۸۶": "bahar", "نیم سکه": "nim", "ربع سکه": "rob",
            "سکه یک گرمی بانک": "gerami", "یک گرمی بانک": "gerami",
        }
        for row in conn.execute("SELECT id,name FROM gs_item WHERE cls='coin' AND coin_market IS NULL"):
            n = _norm_name(row["name"]).replace("ي", "ی").replace("ك", "ک")
            mapped = aliases.get(n)
            # The two short names are safe only as complete labels, never a
            # substring of a branded coin name.
            if not mapped and n in ("نیم سکه ۸۶", "نیم سکه 86"):
                mapped = "nim"
            if not mapped and n in ("ربع سکه ۸۶", "ربع سکه 86"):
                mapped = "rob"
            if mapped:
                conn.execute("UPDATE gs_item SET coin_market=? WHERE id=? AND coin_market IS NULL", (mapped, row["id"]))
    if exists("gs_txn"):
        have = cols("gs_txn")
        for name, decl in (
            ("gem_item_id", "INTEGER DEFAULT NULL"), ("gem_label", "TEXT DEFAULT ''"),
            ("gem_qty", "REAL NOT NULL DEFAULT 0"), ("gem_unit", "TEXT DEFAULT ''"),
            ("gem_weight", "REAL NOT NULL DEFAULT 0"),
            ("gem_unit_price", "REAL NOT NULL DEFAULT 0"),
            ("gem_value", "REAL NOT NULL DEFAULT 0"),
            ("source_invoice_id", "INTEGER DEFAULT NULL"),
            ("source_delivery_id", "INTEGER DEFAULT NULL"),
            ("client_ref", "TEXT DEFAULT ''"),
            ("mesghal", "REAL DEFAULT NULL"),
            ("conditional", "INTEGER NOT NULL DEFAULT 0")):
            if name not in have:
                conn.execute("ALTER TABLE gs_txn ADD COLUMN %s %s" % (name, decl))
        conn.execute("CREATE INDEX IF NOT EXISTS gs_txn_gem_item_idx ON gs_txn(owner, gem_item_id, ts, id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS gs_txn_source_invoice_idx ON gs_txn(source_invoice_id) WHERE source_invoice_id IS NOT NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS gs_txn_return_source ON gs_txn(owner, source_delivery_id)")

    # ── every stone already written becomes a row of its own (2026-09-07) ──
    # Once, and idempotently: an entry that already has stones in the child
    # table is skipped, so this costs one indexed scan on every later boot.
    # Without it a row written yesterday would show no stones at all on the
    # screens that read the new table, which is the classic half-migration.
    if exists("gs_txn") and exists("gs_txn_gem"):
        conn.execute(
            "INSERT INTO gs_txn_gem(owner,txn_id,seq,item_id,label,qty,unit,"
            "weight,unit_price,value) "
            "SELECT t.owner,t.id,0,t.gem_item_id,t.gem_label,t.gem_qty,"
            "t.gem_unit,t.gem_weight,t.gem_unit_price,t.gem_value "
            "FROM gs_txn t WHERE t.gem_item_id IS NOT NULL "
            "AND NOT EXISTS(SELECT 1 FROM gs_txn_gem g WHERE g.txn_id=t.id)")

    conn.execute(
        "CREATE TABLE IF NOT EXISTS gs_notification ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "sender_user_id INTEGER NOT NULL, "
        "sender_name TEXT NOT NULL DEFAULT '', "
        "title TEXT NOT NULL, "
        "body TEXT NOT NULL, "
        "mode TEXT NOT NULL DEFAULT 'silent', "
        "audience TEXT NOT NULL DEFAULT 'all', "
        "created_at TEXT NOT NULL, "
        "archived INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gs_notification_recipient ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "notification_id INTEGER NOT NULL REFERENCES gs_notification(id) ON DELETE CASCADE, "
        "recipient_user_id INTEGER NOT NULL, "
        "read_at TEXT DEFAULT NULL, "
        "created_at TEXT NOT NULL, "
        "UNIQUE(notification_id, recipient_user_id))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_gs_notif_recip_user ON gs_notification_recipient(recipient_user_id, read_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_gs_notif_recip_notif ON gs_notification_recipient(notification_id)")

    # ── the phone half of the notification centre (2026-09-05) ─────────────
    # Written here as well as in the schema because a database that already
    # holds a shop's year of trading never runs the CREATE block.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gs_push_sub ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL, "
        "endpoint TEXT NOT NULL UNIQUE, "
        "p256dh TEXT NOT NULL, "
        "auth TEXT NOT NULL, "
        "agent TEXT NOT NULL DEFAULT '', "
        "created_at TEXT NOT NULL, "
        "seen_at TEXT NOT NULL DEFAULT '', "
        "last_ok TEXT NOT NULL DEFAULT '', "
        "last_error TEXT NOT NULL DEFAULT '', "
        "fails INTEGER NOT NULL DEFAULT 0)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_gs_push_sub_user ON gs_push_sub(user_id)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gs_push_pref ("
        "user_id INTEGER PRIMARY KEY, "
        "push_on INTEGER NOT NULL DEFAULT 1, "
        "daily_on INTEGER NOT NULL DEFAULT 1, "
        "updated_at TEXT NOT NULL DEFAULT '')")

    # Leftover plaintext OTP relays (written before they were sealed). Wipe
    # them rather than leave a code sitting in the file; a sealed blob starts
    # with v1: and is left alone.
    if exists("gs_otp"):
        conn.execute("UPDATE gs_otp SET relay='' WHERE relay<>'' "
                     "AND relay NOT LIKE 'v1:%'")

    # ── the resend cooldown became server state (2026-09-02) ────────────────
    # A challenge written before today has no deadline of its own. Zero is the
    # right answer for those: their cooldown has long since passed, and the
    # gate table — which is what enforcement actually reads — simply has no
    # row for them, so the next request is allowed straight away.
    if exists("gs_otp") and "resend_at" not in cols("gs_otp"):
        conn.execute("ALTER TABLE gs_otp ADD COLUMN resend_at "
                     "REAL NOT NULL DEFAULT 0")

    # ── email delivery became a real provider (2026-09-02) ──────────────────
    # A challenge written before today was never sent anywhere by machine, so
    # the empty default is the honest answer for it: not «failed», which would
    # be a lie, and not «sent», which would be a worse one.
    if exists("gs_otp"):
        have = cols("gs_otp")
        for name, decl in (("delivery", "TEXT NOT NULL DEFAULT ''"),
                           ("provider", "TEXT DEFAULT ''"),
                           ("provider_ref", "TEXT DEFAULT ''"),
                           ("provider_error", "TEXT DEFAULT ''"),
                           ("delivered_at", "TEXT DEFAULT ''")):
            if name not in have:
                conn.execute("ALTER TABLE gs_otp ADD COLUMN %s %s"
                             % (name, decl))

    # ── three independent silver books (2026-09-13) ───────────────────────
    # BREAKING for the published build — see `update_is_public`. It is applied
    # by `_apply_data_migrations` below, only once its update is public, never
    # as a side effect of preparing a candidate or deploying the admin build.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gs_lockout ("
        "kind TEXT NOT NULL, key TEXT NOT NULL, "
        "fails INTEGER NOT NULL DEFAULT 0, "
        "window_start REAL NOT NULL, "
        "locked_until REAL NOT NULL DEFAULT 0, "
        "PRIMARY KEY (kind, key))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gs_ticket ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "owner INTEGER NOT NULL, "
        "username TEXT NOT NULL, "
        "category TEXT NOT NULL, "
        "message TEXT NOT NULL, "
        "contact TEXT DEFAULT '', "
        "ip TEXT DEFAULT '', "
        "user_agent TEXT DEFAULT '', "
        "email_status TEXT DEFAULT '', "
        "email_ref TEXT DEFAULT '', "
        "created_at TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_gs_ticket_owner ON gs_ticket(owner, created_at)")
    conn.commit()
    # Data migrations come last and only when the release state allows —
    # the schema above is safe for every version, these are not.
    _apply_data_migrations(conn)
    conn.commit()


# ══════════════════════════════════════════════════════════════════════════
# Users, plans and sessions — this module's own front door
# ══════════════════════════════════════════════════════════════════════════

ADMIN_OWNER = 0                     # Mohsen's own ledger
_SESSION_TTL = 30 * 24 * 3600       # a shop phone should not log in daily
# OWASP 2023 recommendation for PBKDF2-HMAC-SHA256 is 600,000.
_PBKDF2_ITERS = 600_000
_PASSWORD_MAX = 256
# Ambiguous glyphs removed: a one-time code gets read aloud down a phone line
# or retyped from a screenshot, and 0/O, 1/I/l are where that goes wrong.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_LOGIN_LOCK_AFTER = 8
_LOGIN_LOCK_WINDOW = 600
_LOGIN_IP_LOCK_AFTER = 20
_LOGIN_IP_LOCK_WINDOW = 600

# ── the two plans ──────────────────────────────────────────────────────────
# There is exactly one difference between them and it is TIME, not features. A
# demo that hides half the app teaches nothing about the app; a demo that is
# the whole app for a month teaches everything, and then asks.
DEMO_DAYS = 30
PLANS = {"demo": "نسخهٔ دمو", "pro": "عیار پرو"}

# ── how long a brand-new signup gets, as the admin last decided ────────────
# `DEMO_DAYS` is only the factory setting now. The real number is one row in
# `gs_meta` under owner −1: a value that belongs to the SYSTEM rather than to
# any ledger. That sentinel matters — every ledger query is scoped to a real
# owner (0 for the admin, ≥1 for a user), so −1 is a shelf nothing else can
# see, and `wipe_all`/`delete_user` — which delete `gs_meta` rows BY owner —
# can never take the trial length down with somebody's books.
_SYSTEM_OWNER = -1
_SIGNUP_DAYS_KEY = "signup_days"


_SILVER_MIGRATION_ID = "silver_books_v3"


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _migrate_silver_books(conn, force=False):
    """Move legacy silver rows onto the 925 / 995 / 999.9 books.

    Older builds kept every assay in one ``silver`` book counted in grams of
    PURE silver. Each row moves to the book its assay names, and its quantity
    becomes the actual scale weight.

    What this deliberately does NOT do is guess. A row whose assay cannot be
    read off hard evidence — its own `purity`, or a unit that already names a
    book — is left exactly as it is and listed for a human. Guessing 999.9 is
    what made 995 and 925 metal read as pure on 2026-09-13, and «نقره» with no
    number on it is not evidence of anything.

    Order is the safety: decide every move without writing, snapshot the
    ledger, then write all of it inside the caller's one transaction. Nothing
    here creates or alters a table.

    Returns a summary dict; callers (tests, repairs) assert on it.
    """
    for table in ("gs_meta", "gs_item", "gs_txn"):
        if not _table_exists(conn, table):
            return {"state": "skipped", "reason": "schema"}

    if migration_applied(conn, _SILVER_MIGRATION_ID):
        return {"state": "already"}

    # A ledger migrated before the record existed carries the old marker: its
    # rows have already moved. Writing down that fact is one gs_meta row, not
    # a schema change, and nothing else is done.
    if conn.execute("SELECT 1 FROM gs_meta WHERE owner=? AND key=?",
                    (_SYSTEM_OWNER, _SILVER_TYPES_KEY)).fetchone():
        _migration_mark(conn, _SILVER_MIGRATION_ID, {
            "id": _SILVER_MIGRATION_ID, "update": _SILVER_UPDATE_ID,
            "applied_at": now_iso(), "adopted": True})
        return {"state": "already", "adopted": True}

    if not force and not update_is_public(_SILVER_UPDATE_ID):
        return {"state": "deferred", "update": _SILVER_UPDATE_ID}

    # Did the flawed first cut (v2) run here? It forced every silver row onto
    # 999.9, ignoring the assay written beside it. Only a database carrying
    # its fingerprint can have a row sitting on 999.9 by mistake, so only
    # there is an already-migrated row second-guessed at all.
    forced_999 = conn.execute(
        "SELECT 1 FROM gs_meta WHERE owner=? AND key=?",
        (_SYSTEM_OWNER, "silver_types_v2")).fetchone() is not None

    def by_name(name):
        """Only a number actually written on the row counts as evidence.

        925 and 995 only, never 999. Reading «۹۹۹» off a name would put the
        row on the very book a wrong guess lands it on, and 999.9 is the one
        answer this migration is not allowed to reach for. A row that says
        999 and carries no assay is reported instead.
        """
        name = _s(name, 100)
        for latin, persian, book in (("925", "۹۲۵", "silver:925"),
                                     ("995", "۹۹۵", "silver:995")):
            if latin in name or persian in name:
                return book
        return ""

    ambiguous_items, ambiguous_txns = [], []
    item_units, item_moves, txn_moves = {}, [], []

    # ── decide, without writing ────────────────────────────────────────────
    for row in conn.execute(
            "SELECT id,owner,name,cls,unit,purity FROM gs_item "
            "WHERE cls='silver'").fetchall():
        raw_unit = _s(row["unit"], 24)
        canonical = ""
        if raw_unit in SILVER_UNITS:
            if forced_999 and raw_unit == "silver:999.9":
                canonical = by_name(row["name"])
                if not canonical:
                    # v2 put it here and the row itself cannot say whether
                    # that was right. Its value stays; a person is told.
                    ambiguous_items.append({
                        "id": row["id"], "owner": row["owner"],
                        "name": row["name"], "unit": row["unit"],
                        "purity": row["purity"], "why": "forced_999"})
            if not canonical:
                item_units[row["id"]] = raw_unit
                continue
        else:
            canonical = silver_unit(_f(row["purity"])) or silver_unit(raw_unit)
            if not canonical:
                canonical = by_name(row["name"])

        assay = silver_purity(canonical)
        if canonical in SILVER_UNITS and assay:
            item_moves.append((canonical, assay, row["id"], row["owner"]))
            item_units[row["id"]] = canonical
        else:
            ambiguous_items.append({
                "id": row["id"], "owner": row["owner"], "name": row["name"],
                "unit": row["unit"], "purity": row["purity"]})
            item_units[row["id"]] = None

    for row in conn.execute(
            "SELECT id,owner,item_id,unit,trade,purity,pend FROM gs_txn "
            "WHERE trade='silver' OR unit='silver' OR unit LIKE 'silver:%'"
    ).fetchall():
        raw_unit = _s(row["unit"], 24)
        item_id = row["item_id"]
        # A movement of a shelf row is that shelf row's metal, whatever was
        # typed on the movement itself.
        if item_id and item_units.get(item_id):
            canonical = item_units[item_id]
        elif raw_unit in SILVER_UNITS:
            canonical = raw_unit
        else:
            canonical = silver_unit(_f(row["purity"])) or silver_unit(raw_unit)

        assay = silver_purity(canonical)
        if not (canonical in SILVER_UNITS and assay):
            ambiguous_txns.append({
                "id": row["id"], "owner": row["owner"], "item_id": row["item_id"],
                "unit": row["unit"], "purity": row["purity"], "pend": row["pend"]})
            continue

        pend = _f(row["pend"])
        # Pure grams become actual grams exactly once: only a row still on the
        # legacy bare unit has a pure-gram pend to convert.
        if raw_unit == SILVER_UNIT and pend:
            pend = r3(pend * 1000.0 / assay)
        if (canonical, assay, pend) == (raw_unit, _f(row["purity"]), _f(row["pend"])):
            continue
        txn_moves.append((canonical, assay, pend, row["id"], row["owner"]))

    # ── snapshot, then write ───────────────────────────────────────────────
    backup = ""
    if item_moves or txn_moves:
        if conn.in_transaction:
            return {"state": "error", "error": "open transaction; no snapshot possible"}
        try:
            backup = _snapshot_before_migration(conn, _SILVER_MIGRATION_ID)
        except (OSError, sqlite3.Error) as exc:
            # No snapshot, no migration: a move nobody can undo does not happen.
            return {"state": "error", "error": "snapshot failed: %s" % exc}

    conn.executemany("UPDATE gs_item SET unit=?,purity=? WHERE id=? AND owner=?",
                     item_moves)
    conn.executemany("UPDATE gs_txn SET unit=?,purity=?,pend=? WHERE id=? AND owner=?",
                     txn_moves)
    conn.execute("INSERT OR REPLACE INTO gs_meta(owner,key,value) VALUES(?,?,?)",
                 (_SYSTEM_OWNER, _SILVER_TYPES_KEY, json.dumps(True)))
    if ambiguous_items or ambiguous_txns:
        conn.execute("INSERT OR REPLACE INTO gs_meta(owner,key,value) VALUES(?,?,?)",
                     (_SYSTEM_OWNER, "silver_ambiguous_records",
                      json.dumps({"items": ambiguous_items, "txns": ambiguous_txns})))
    record = {"id": _SILVER_MIGRATION_ID, "update": _SILVER_UPDATE_ID,
              "applied_at": now_iso(), "items": len(item_moves),
              "txns": len(txn_moves), "ambiguous_items": len(ambiguous_items),
              "ambiguous_txns": len(ambiguous_txns), "backup": backup,
              "artifact": _s(os.environ.get("AYAR_ARTIFACT")
                             or os.environ.get("GIT_COMMIT"), 80)}
    _migration_mark(conn, _SILVER_MIGRATION_ID, record)
    return {"state": "applied", "items": len(item_moves), "txns": len(txn_moves),
            "backup": backup, "ambiguous_items": ambiguous_items,
            "ambiguous_txns": ambiguous_txns}


# Every breaking data migration, in the order it must be applied.
_DATA_MIGRATIONS = ((_SILVER_MIGRATION_ID, _SILVER_UPDATE_ID, _migrate_silver_books),)


def _apply_data_migrations(conn):
    """Run whatever the release state now allows. A no-op before Publish.

    A migration either lands whole or not at all: any failure rolls back
    every row it touched, and the ledger still opens.
    """
    out = {}
    for mid, _update, fn in _DATA_MIGRATIONS:
        try:
            out[mid] = fn(conn)
            conn.commit()
        except Exception as exc:  # noqa: BLE001 — a ledger that opens wins
            conn.rollback()
            out[mid] = {"state": "error", "error": str(exc)}
        if out[mid].get("state") == "error":
            print("ayar data migration %s did not run: %s" % (mid, out[mid]["error"]),
                  flush=True)
    return out


def signup_days():
    """The trial length a new account is opened with, in days."""
    row = db().execute("SELECT value FROM gs_meta WHERE owner=? AND key=?",
                       (_SYSTEM_OWNER, _SIGNUP_DAYS_KEY)).fetchone()
    if not row:
        return DEMO_DAYS
    try:
        n = int(json.loads(row["value"]))
    except (ValueError, TypeError):
        return DEMO_DAYS
    # A stored value out of range would silently hand out a decade; the
    # factory default is the safer answer than trusting a bad row.
    return n if 1 <= n <= 3650 else DEMO_DAYS


def set_signup_days(days):
    n = _i(days)
    if n < 1 or n > 3650:
        raise GoldError("تعداد روز بین ۱ تا ۳۶۵۰ باشد.")
    conn = db()
    with _DB_LOCK:
        conn.execute(
            "INSERT INTO gs_meta(owner,key,value) VALUES(?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
            (_SYSTEM_OWNER, _SIGNUP_DAYS_KEY, json.dumps(n)))
        conn.commit()
    return n


_OTP_TTL = 10 * 60                  # a code read down a phone line, not typed
_OTP_MAX_TRIES = 5
_OTP_PER_HOUR = 4
# How long before another code may be asked for. Deliberately NOT _OTP_TTL:
# the code stays valid for ten minutes, and the button that mints a second one
# unlocks two minutes in. Two clocks, two meanings, two pieces of state.
_RESEND_COOLDOWN = 120
_RESET_PER_IP_HOUR = 60             # a flood cap, not a per-account rule
_SIGNUPS_PER_HOUR = 20              # generous for a real day, useless to a bot


class GoldGate(GoldError):
    """Refused because of WHO is asking, not because of what they asked.

    Carries a machine-readable `code` so the app can answer with the right
    screen — the contact form, or the «عیار پرو» card — instead of a red
    line of text under a button. A locked account can still READ everything it
    ever wrote; this is only ever raised on a write.
    """

    code = "gate"

    def __init__(self, message, code="gate"):
        super().__init__(message)
        self.code = code


# ── contact details: the two things that make an account recoverable ────────

_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def clean_email(value, required=True):
    v = _s(value, 120).strip().lower()
    if not v:
        if required:
            raise GoldError("ایمیل را بنویس.")
        return ""
    # Deliberately loose. The only thing a stricter pattern buys is rejecting
    # addresses that are in fact valid; whether the mailbox exists is a
    # question only a delivered message can answer.
    if not re.fullmatch(r"[^@\s]+@[^@\s.]+(\.[^@\s.]+)+", v):
        raise GoldError("این ایمیل درست به نظر نمی‌رسد.")
    return v


def clean_phone(value, required=True):
    """A number a person can actually be reached on, stored one canonical way.

    Persian digits are translated first: a phone typed on a Persian keyboard
    is «۰۹۱۲…» and comparing that to «0912…» finds nobody.
    """
    raw = _s(value, 32).translate(_FA_DIGITS)
    raw = re.sub(r"[\s\-().]", "", raw)
    if not raw:
        if required:
            raise GoldError("شمارهٔ موبایل را بنویس.")
        return ""
    plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("00"):
        digits, plus = digits[2:], True
    if plus and digits.startswith("98") and len(digits) == 12:
        digits = "0" + digits[2:]
        plus = False
    if not plus and len(digits) == 11 and digits.startswith("09"):
        return digits
    if 8 <= len(digits) <= 15:
        return ("+" if plus else "") + digits
    raise GoldError("این شماره درست به نظر نمی‌رسد؛ مثل ۰۹۱۲۳۴۵۶۷۸۹ بنویس.")


def mask_email(value):
    name, _, dom = (value or "").partition("@")
    if not dom:
        return value or ""
    head = name[:2] if len(name) > 3 else name[:1]
    return "%s%s@%s" % (head, "•" * max(3, len(name) - len(head)), dom)


def mask_phone(value):
    v = value or ""
    if len(v) < 7:
        return v
    return v[:4] + "•" * (len(v) - 7) + v[-3:]


# The three kinds of thing the recovery box accepts, told apart by SHAPE only.
_IDENT_PHONE = re.compile(r"\+?[\d\s\-().]+")


def ident_kind(ident):
    """«ایمیل» یا «موبایل» — decided from the string alone.

    Username is disabled for authentication and password recovery: only email
    and phone numbers are valid identity handles.
    """
    v = _s(ident, 120).strip()
    if not v:
        return ""
    if "@" in v:
        return "email"
    folded = v.translate(_FA_DIGITS)
    if _IDENT_PHONE.fullmatch(folded) and len(re.sub(r"\D", "", folded)) >= 7:
        return "phone"
    return ""


_CHANNEL_MISMATCH = {
    ("email", "phone"):
        "برای دریافت کد از طریق ایمیل، ایمیل خود را وارد کنید.",
    ("phone", "email"):
        "برای دریافت کد از طریق پیامک، شمارهٔ موبایل خود را وارد کنید.",
}


# ── what a plan means, in days ─────────────────────────────────────────────

def _parse_day(value):
    try:
        return datetime.strptime((value or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def plan_state(row):
    """The whole of «may this account still be written to», as data.

    `days_left` is counted in whole days from today and can go negative; the
    app shows it, so it has to be the number a person would say out loud.
    """
    plan = (row["plan"] if row and row["plan"] else "demo").lower()
    until = (row["plan_until"] or "") if row else ""
    day = _parse_day(until)
    forever = plan == "pro" and not day
    left = None if forever else (
        (day - tehran_today()).days if day else 0)
    expired = (not forever) and (left is None or left < 0)
    # How long the whole run WAS, so a countdown can be drawn as a fraction of
    # it. The app used to divide by a hard-coded thirty, which was fine while
    # thirty was the only trial there was and reads as «nearly over» on the
    # first morning of a seven-day one. Measured from the day the account was
    # opened to the day it ends — the only two dates this row actually knows.
    started = None
    if row:
        try:
            started = datetime.fromisoformat(
                str(_key(row, "created_at", "") or "")).astimezone(TEHRAN_TZ).date()
        except (TypeError, ValueError):
            started = _parse_day(str(_key(row, "created_at", "") or "")[:10])
    total = (day - started).days if (day and started) else None
    if not total or total < 1:
        total = max(left or 0, 1)
    email = (row["email"] or "") if row else ""
    phone = (row["phone"] or "") if row else ""
    needs_contact = not (email and phone)
    return {
        "plan": plan,
        "plan_fa": PLANS.get(plan, plan),
        "until": until,
        "forever": forever,
        "days_left": left,
        "days_total": None if forever else total,
        "expired": expired,
        "email": email,
        "phone": phone,
        "email_mask": mask_email(email),
        "phone_mask": mask_phone(phone),
        "needs_contact": needs_contact,
        "active": bool(row["active"]) if (row and "active" in row.keys()) else True,
        # The one flag every write is tested against. Contact first, because a
        # person who has not given us an email cannot be sold anything either.
        "locked": needs_contact or expired,
        "lock_reason": ("contact" if needs_contact
                        else ("expired" if expired else "")),
    }


def user_row(uid):
    return db().execute("SELECT * FROM gs_user WHERE id=?",
                        (int(uid),)).fetchone()


def demo_until(days=DEMO_DAYS):
    return (tehran_today() + timedelta(days=int(days))).isoformat()


def assert_writable(session):
    """The single gate every mutation passes through.

    The admin — and the admin looking at someone else's ledger — is never
    gated: an expired trial is a billing state, and billing is exactly the
    thing Mohsen is here to fix.
    """
    if not session or session.get("admin"):
        return
    st = session.get("plan") or {}
    if st.get("lock_reason") == "contact":
        raise GoldGate(
            "برای استفاده از عیار باید ایمیل و شمارهٔ موبایلت را ثبت کنی.",
            "contact")
    if st.get("lock_reason") == "expired":
        # A shop that PAID is not on a free trial, and telling it «دورهٔ رایگان
        # نسخهٔ دمو تمام شد» was the wrong sentence for the one customer who
        # has already bought something.
        if st.get("plan") == "pro" and release_on("pro_badge", session):
            raise GoldGate(
                "اشتراک عیار پرو تمام شد. دفترت سرِ جایش محفوظ است؛ "
                "برای ادامهٔ ثبت، اشتراک را تمدید کن.", "expired")
        # No number in this sentence: the trial length is the admin's to set
        # and a hard-coded «۳۰ روز» would be a lie the day it changes.
        raise GoldGate(
            "دورهٔ رایگان نسخهٔ دمو تمام شد. اطلاعاتت سرِ جایش محفوظ است؛ "
            "برای ادامهٔ ثبت، عیار پرو را فعال کن.", "expired")


def _secret():
    return (os.environ.get("SESSION_SECRET")
            or os.environ.get("APP_TOKEN") or "change-me").encode("utf-8")


def _hash_password(password, salt=None, iters=_PBKDF2_ITERS):
    password = str(password or "")[:_PASSWORD_MAX]
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return salt.hex(), dk.hex(), iters


def _verify_password(password, salt_hex, hash_hex, iters):
    password = str(password or "")[:_PASSWORD_MAX]
    try:
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(iters))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


_DUMMY_PAIR = None


def _dummy_pair():
    global _DUMMY_PAIR
    if _DUMMY_PAIR is None:
        _DUMMY_PAIR = _hash_password("!", salt=bytes(16), iters=_PBKDF2_ITERS)
    return _DUMMY_PAIR


def _burn_hash(password):
    salt, hsh, iters = _dummy_pair()
    _verify_password(password, salt, hsh, iters)


def make_token(uid, ttl=_SESSION_TTL):
    """A signed «this is user N until T» — no server-side session store.

    The domain separator matters: without it a token minted here would be a
    valid message for any OTHER thing that signs with the same secret.

    `token_ver` is mixed into the MAC so a password change (which bumps it)
    makes every older cookie fail verification, including ones that have not
    yet expired.
    """
    uid = int(uid)
    exp = int(time.time()) + int(ttl)
    row = db().execute(
        "SELECT token_ver FROM gs_user WHERE id=?", (uid,)).fetchone()
    ver = int((row["token_ver"] if row else 0) or 0)
    msg = b"gold-v2:%d:%d:%d" % (uid, exp, ver)
    sig = hmac.new(_secret(), msg, hashlib.sha256).hexdigest()
    raw = "%d:%d:%d:%s" % (uid, exp, ver, sig)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("utf-8")


def read_token(token):
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        uid_s, exp_s, ver_s, sig = raw.split(":", 3)
        uid, exp, ver = int(uid_s), int(exp_s), int(ver_s)
    except Exception:
        return None
    if exp < time.time():
        return None
    row = db().execute(
        "SELECT id, token_ver FROM gs_user WHERE id=? AND active=1",
        (uid,)).fetchone()
    if not row:
        return None
    row_ver = int(row["token_ver"] if row["token_ver"] is not None else 0)
    if ver != row_ver:
        return None
    msg = b"gold-v2:%d:%d:%d" % (uid, exp, row_ver)
    expected = hmac.new(_secret(), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return uid


def _bump_token_ver(conn, uid):
    conn.execute(
        "UPDATE gs_user SET token_ver=COALESCE(token_ver,0)+1 WHERE id=?",
        (int(uid),))


def _clean_username(name):
    name = _s(name, 32).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.\u0600-\u06FF]{3,32}", name or ""):
        raise GoldError("نام کاربری باید ۳ تا ۳۲ نویسه باشد، بدون فاصله.")
    return name


def _check_password(password, what="رمز"):
    password = str(password or "")
    if len(password) < 8:
        raise GoldError("%s باید حداقل ۸ نویسه باشد." % what)
    if len(password) > _PASSWORD_MAX:
        raise GoldError("%s بیش از حد بلند است." % what)
    return password


def _taken(conn, column, value, skip=0):
    if not value:
        return False
    return conn.execute(
        "SELECT 1 FROM gs_user WHERE %s=? COLLATE NOCASE AND id<>?" % column,
        (value, int(skip))).fetchone() is not None


def find_user(ident):
    """Whoever answers to this — strictly an email or a phone number (or GOLD_ADMINS).

    Username login/recovery is disabled: only email and phone numbers resolve
    to account rows, with the sole exception of the configured system admin.
    """
    ident = _s(ident, 120).strip()
    if not ident:
        return None
    conn = db()
    if "@" in ident:
        try:
            email = clean_email(ident, required=False)
        except GoldError:
            email = ""
        if email:
            row = conn.execute("SELECT * FROM gs_user WHERE email=? COLLATE NOCASE",
                               (email,)).fetchone()
            if row:
                return row
        return None
    try:
        phone = clean_phone(ident, required=False)
    except GoldError:
        phone = ""
    if phone:
        row = conn.execute("SELECT * FROM gs_user WHERE phone=?",
                           (phone,)).fetchone()
        if row:
            return row
    if ident.lower() in GOLD_ADMINS:
        row = conn.execute("SELECT * FROM gs_user WHERE username=?",
                           (ident,)).fetchone()
        if row:
            return row
    row = conn.execute("SELECT * FROM gs_user WHERE username=?",
                       (ident,)).fetchone()
    if row:
        return row
    return None


def users():
    """Every account, with everything the admin console shows about it.

    The three «how big is their ledger» figures are counted with three GROUP
    BY queries rather than three per user. `state()` is rebuilt and sent on
    every single mutation, so an N+1 here is an N+1 on every keystroke that
    saves — it was 3N+1 queries per write and is now 4.
    """
    conn = db()
    tallies = {}
    for table, key in (("gs_txn", "rows"), ("gs_customer", "customers"),
                       ("gs_item", "items")):
        for row in conn.execute(
                "SELECT owner, COUNT(*) c FROM %s GROUP BY owner" % table):
            tallies.setdefault(row["owner"], {})[key] = row["c"]
    out = []
    for row in conn.execute("SELECT * FROM gs_user ORDER BY id"):
        d = {k: row[k] for k in ("id", "username", "display", "active",
                                 "created_at", "last_login", "email", "phone",
                                 "plan", "plan_until", "note")}
        d.update(plan_state(row))
        mine = tallies.get(row["id"], {})
        for key in ("rows", "customers", "items"):
            d[key] = mine.get(key, 0)
        out.append(d)
    return out


def users_brief():
    """What a manager is permitted to see about every account.

    The same row shape as `users()` minus the admin's private `note`, AND
    minus every account whose username is listed in `GOLD_ADMINS` or in
    `GOLD_MANAGERS`. The omission is a server-side guard, not a UI
    niceness: a manager who could see or act on an admin account could
    reset that password and walk through the admin door they don't own.
    Owners - even the manager - are also omitted so the row they tap is
    never themselves and the action «bستن دسترسی» cannot land on
    «بستن دسترسیِ خودم» by accident.
    """
    conn = db()
    tallies = {}
    for table, key in (("gs_txn", "rows"), ("gs_customer", "customers"),
                       ("gs_item", "items")):
        for row in conn.execute(
                "SELECT owner, COUNT(*) c FROM %s GROUP BY owner" % table):
            tallies.setdefault(row["owner"], {})[key] = row["c"]
    reserved_usernames = (GOLD_ADMINS | GOLD_MANAGERS)
    out = []
    for row in conn.execute("SELECT * FROM gs_user ORDER BY id"):
        if row["id"] == ADMIN_OWNER:
            continue
        uname = (row["username"] or "").lower()
        if uname in reserved_usernames:
            continue
        d = {k: row[k] for k in ("id", "username", "display", "active",
                                 "created_at", "last_login", "email", "phone",
                                 "plan", "plan_until")}
        d.update(plan_state(row))
        mine = tallies.get(row["id"], {})
        for key in ("rows", "customers", "items"):
            d[key] = mine.get(key, 0)
        out.append(d)
    return out


def _manage_target_check(uid, me):
    """Refuse a manager-side write whose target a manager must not touch.

    Prohibits admin accounts, other managers, and the caller themselves:
    a manager who could deactivate themselves loses the door, a manager
    who could reset an admin's password walks into the larger console.
    Both are checked by id; the username fallback handles whoever is
    added to GOLD_ADMINS or GOLD_MANAGERS after their row exists.
    """
    target = user_row(uid)
    if not target:
        raise GoldError("این حساب پیدا نشد.")
    if target["id"] == me["owner"]:
        raise GoldError("روی حساب خودت نمی‌توانی اقدام کنی.")
    tname = (target["username"] or "").lower()
    if tname in GOLD_ADMINS:
        raise GoldError("روی حساب مدیر نمی‌توانی اقدام کنی.")
    if tname in GOLD_MANAGERS:
        raise GoldError("روی حساب همکار نمی‌توانی اقدام کنی.")
    if target["id"] == ADMIN_OWNER:
        raise GoldError("روی دفتر مدیر نمی‌توانی اقدام کنی.")
    return target


def _signup_fields(conn, body):
    """Everything `signup` checks before it writes, as (username, email,
    phone, password). Shared with `request_signup_code`, so a form that could
    never become an account is refused BEFORE a code is mailed for it, and
    with the same sentences.

    The email and the phone are not marketing: they are the ONLY way an
    account can be handed back to its owner when the password is forgotten,
    and this module has no other record of who anybody is. So they are asked
    for at the door rather than «later», because «later» never arrives until
    the day it is needed and then it is too late.
    """
    email = clean_email(body.get("email"))
    phone = clean_phone(body.get("phone"))
    raw_user = (body.get("username") or "").strip()
    if raw_user:
        username = _clean_username(raw_user)
    else:
        digits = re.sub(r"\D", "", phone)
        username = "u" + digits
        if _taken(conn, "username", username):
            username = "u" + digits + "_" + secrets.token_hex(2)
    password = _check_password(body.get("password"))
    # A door left open to the internet is a door somebody scripts. Not a
    # security control — anyone determined walks past it by waiting — but it
    # is the difference between a nuisance and a database full of them, and
    # it costs one COUNT.
    recent = conn.execute(
        "SELECT COUNT(*) c FROM gs_user WHERE created_at > ?",
        ((datetime.now(timezone.utc).astimezone()
          - timedelta(hours=1)).isoformat(timespec="seconds"),)).fetchone()["c"]
    if recent >= _SIGNUPS_PER_HOUR:
        raise GoldError("الان تعداد ثبت‌نام‌ها زیاد است؛ کمی بعد دوباره "
                        "امتحان کن.")
    # One sentence for every collision — username, email, phone, or a name
    # reserved for GOLD_ADMINS. Distinct answers here are a directory of who
    # already has an account and which admin names are worth camping.
    if (_taken(conn, "username", username)
            or username.lower() in GOLD_ADMINS
            or username.lower() in GOLD_MANAGERS
            or _taken(conn, "email", email)
            or _taken(conn, "phone", phone)):
        raise GoldError("نمی‌شود با این مشخصات ثبت‌نام کرد.")
    return username, email, phone, password


def signup(body):
    """Open to anyone. What they get is `signup_days()` of the whole thing.

    Since 2026-09-19 only with a code that reached the email on the form
    (Mohsen: «ثبت نام هم باید از این به بعد با تایید ایمیل باشه»): the form
    is posted twice, first to `request_signup_code`, then here with the
    ticket and the six digits. The account is born with its email verified,
    so the «تأیید ایمیل» card never meets it.
    """
    conn = db()
    username, email, phone, password = _signup_fields(conn, body)
    otp = None if email_verify_off() else _spend_signup_code(body, email)
    salt, hsh, iters = _hash_password(password)
    with _DB_LOCK:
        if otp is not None:
            # Checked again INSIDE the lock the account is written under: two
            # taps on «ساختن حساب» with one code must not become two accounts.
            live = conn.execute("SELECT used_at FROM gs_otp WHERE ticket=?",
                                (otp["ticket"],)).fetchone()
            if live is None or live["used_at"]:
                raise GoldError("کد درست نیست یا منقضی شده.")
        cur = conn.execute(
            "INSERT INTO gs_user(username,salt,hash,iters,display,created_at,"
            "last_login,email,phone,plan,plan_until) "
            "VALUES(?,?,?,?,?,?,?,?,?,'demo',?)",
            # Signing up IS logging in — the response carries a session — so a
            # console that then said «هنوز وارد نشده» would be describing
            # somebody who is looking at the app as it says it.
            (username, salt, hsh, iters, _s(body.get("display"), 60),
             now_iso(), now_iso(), email, phone, demo_until(signup_days())))
        uid = cur.lastrowid
        if otp is not None:
            conn.execute("UPDATE gs_otp SET used_at=?, relay='' WHERE ticket=?",
                         (now_iso(), otp["ticket"]))
            _gate_clear(conn, [_signup_gate(email)])
            _mark_email_verified(conn, uid, email)
        conn.commit()
    return uid


def provision_admin(username, password, email="", phone="", display="مدیر"):
    """Create — or re-password — the admin's own account. Server side only.

    Public signup refuses a username named in `GOLD_ADMINS`, which is what
    stops a stranger claiming the console by registering the name first. The
    same rule locks the admin out of the front door, so this is the back one,
    and the only key to it is already having the server.

    Re-running it is a password reset, deliberately: «I cannot get in» is the
    situation this exists for, and a second command to remember at that moment
    is a second thing to get wrong. It never touches the ledger.
    """
    conn = db()
    username = _clean_username(username)
    password = _check_password(password)
    salt, hsh, iters = _hash_password(password)
    row = find_user(username)
    with _DB_LOCK:
        if row:
            conn.execute("UPDATE gs_user SET salt=?,hash=?,iters=?,active=1 "
                         "WHERE id=?", (salt, hsh, iters, row["id"]))
            _bump_token_ver(conn, row["id"])
            uid = row["id"]
        else:
            cur = conn.execute(
                "INSERT INTO gs_user(username,salt,hash,iters,display,"
                "created_at,last_login,email,phone,plan,plan_until) "
                # 'pro' with no end date is «forever» here — see plan_state.
                # The admin's own row must not be able to expire underneath
                # them if GOLD_ADMINS is ever changed.
                "VALUES(?,?,?,?,?,?,?,?,?,'pro','')",
                (username, salt, hsh, iters, _s(display, 60), now_iso(),
                 now_iso(), clean_email(email) if email else "",
                 clean_phone(phone) if phone else ""))
            uid = cur.lastrowid
        conn.commit()
    return uid, bool(row)


def _lockout_row(kind, key):
    if not key:
        return None
    return db().execute(
        "SELECT fails, window_start, locked_until FROM gs_lockout "
        "WHERE kind=? AND key=?", (kind, key)).fetchone()


def _lockout_blocked(kind, key, after, window):
    row = _lockout_row(kind, key)
    if not row:
        return False
    now = time.time()
    if row["locked_until"] and row["locked_until"] > now:
        return True
    if row["fails"] >= after and now - row["window_start"] < window:
        return True
    return False


def _lockout_fail(kind, key, after, window):
    if not key:
        return
    now = time.time()
    row = _lockout_row(kind, key)
    conn = db()
    with _DB_LOCK:
        if not row or now - row["window_start"] >= window:
            fails, start = 1, now
        else:
            fails, start = int(row["fails"]) + 1, row["window_start"]
        until = (now + window) if fails >= after else 0
        conn.execute(
            "INSERT INTO gs_lockout(kind,key,fails,window_start,locked_until) "
            "VALUES(?,?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET "
            "fails=excluded.fails, window_start=excluded.window_start, "
            "locked_until=excluded.locked_until",
            (kind, key, fails, start, until))
        conn.commit()


def _lockout_clear(kind, key):
    if not key:
        return
    conn = db()
    with _DB_LOCK:
        conn.execute("DELETE FROM gs_lockout WHERE kind=? AND key=?",
                     (kind, key))
        conn.commit()


def login(body, ip=""):
    conn = db()
    ident = _s(body.get("username"), 120).strip()
    password = str(body.get("password") or "")[:_PASSWORD_MAX]
    user_key = ident.lower()
    ip_key = (ip or "").strip()

    is_admin = ident.lower() in GOLD_ADMINS
    kind = ident_kind(ident)
    if not is_admin and kind not in ("email", "phone"):
        raise GoldError("ورود فقط با شماره موبایل یا ایمیل امکان‌پذیر است.")

    # Same sentence and the same PBKDF2 bill whether the name exists or not.
    blocked = (
        _lockout_blocked("user", user_key, _LOGIN_LOCK_AFTER, _LOGIN_LOCK_WINDOW)
        or _lockout_blocked("ip", ip_key, _LOGIN_IP_LOCK_AFTER,
                            _LOGIN_IP_LOCK_WINDOW))
    row = find_user(ident)
    if blocked:
        _burn_hash(password)
        raise GoldError("تلاش زیاد بود؛ چند دقیقه صبر کن.")

    if row:
        ok = _verify_password(password, row["salt"], row["hash"], row["iters"])
        extra = max(0, _PBKDF2_ITERS - int(row["iters"] or 0))
        if extra:
            _verify_password(password, *_dummy_pair()[:2], extra)
    else:
        _burn_hash(password)
        ok = False

    if ok and not row["active"]:
        # Said plainly. A blocked account is not a wrong password, and letting
        # someone retype a correct password forever is its own kind of cruelty.
        raise GoldError("دسترسی این حساب توسط مدیر بسته شده است.")
    if not ok:
        _lockout_fail("user", user_key, _LOGIN_LOCK_AFTER, _LOGIN_LOCK_WINDOW)
        _lockout_fail("ip", ip_key, _LOGIN_IP_LOCK_AFTER, _LOGIN_IP_LOCK_WINDOW)
        raise GoldError("شماره موبایل، ایمیل یا رمز درست نیست.")
    _lockout_clear("user", user_key)
    _lockout_clear("ip", ip_key)
    if int(row["iters"] or 0) < _PBKDF2_ITERS:
        salt, hsh, iters = _hash_password(password)
        with _DB_LOCK:
            conn.execute("UPDATE gs_user SET salt=?,hash=?,iters=? WHERE id=?",
                         (salt, hsh, iters, row["id"]))
            conn.commit()
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET last_login=? WHERE id=?",
                     (now_iso(), row["id"]))
        conn.commit()
    return row["id"], row["username"]


def change_password(uid, body):
    conn = db()
    row = user_row(uid)
    if not row:
        raise GoldError("این حساب پیدا نشد.")
    if not _verify_password(str(body.get("current") or ""), row["salt"],
                            row["hash"], row["iters"]):
        raise GoldError("رمز فعلی درست نیست.")
    new = _check_password(body.get("password"), "رمز تازه")
    salt, hsh, iters = _hash_password(new)
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET salt=?,hash=?,iters=? WHERE id=?",
                     (salt, hsh, iters, int(uid)))
        _bump_token_ver(conn, uid)
        conn.commit()
    return True


def set_contact(uid, body):
    """The door the contact gate opens. Never optional, never half-filled."""
    conn = db()
    row = user_row(uid)
    if not row:
        raise GoldError("این حساب پیدا نشد.")
    email = clean_email(body.get("email"))
    phone = clean_phone(body.get("phone"))
    if _taken(conn, "email", email, uid):
        raise GoldError("این ایمیل برای حساب دیگری ثبت شده.")
    if _taken(conn, "phone", phone, uid):
        raise GoldError("این شماره برای حساب دیگری ثبت شده.")
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET email=?, phone=? WHERE id=?",
                     (email, phone, int(uid)))
        conn.commit()
    return {"email": email, "phone": phone}


# ── «رمزم را فراموش کردم» — the exchange-shaped reset ──────────────────────

def _otp_code():
    return "".join(secrets.choice("0123456789") for _ in range(6))


# ── ایمیل: the Resend transport ────────────────────────────────────────────
#
# The Email branch of `deliver_otp` is a real provider now: Resend, over its
# REST API, sending from the shop's own verified domain
# «عیار <no-reply@auth.ayardevelop.com>».
#
# WHY no SDK. Every outbound call in this file (and in this repository) is
# `urllib.request`, the image installs nothing for it, and one authenticated
# HTTPS POST does not justify a dependency that has to be pinned, rebuilt and
# audited. The whole client is `_resend_post` below — forty lines against a
# documented endpoint.
#
# WHY it never runs on the request thread. `request_reset` is called on an
# identifier that matches NOBODY as often as on one that does, and the two
# have to take the same time or the difference IS the account directory this
# whole file is built to avoid. It also runs inside `_DB_LOCK`: one blocking
# network call there freezes every other write in the shop for the length of
# the timeout. So the send is handed to one bounded worker thread and the
# request returns immediately, exactly as docs/AYAR-PASSWORD-RECOVERY.md
# promised whoever plugged a provider in.
#
# Credentials are environment ONLY. A key in `public/` is a key on every phone
# that ever opens the app.

_RESEND_ENDPOINT = "https://api.resend.com/emails"
_EMAIL_FROM_DEFAULT = "عیار <no-reply@auth.ayardevelop.com>"
_EMAIL_SUBJECT = "کد بازیابی رمز عیار"
# The whole budget is spent on the worker, never on a request.
_EMAIL_TIMEOUT = 10                 # seconds per attempt
_EMAIL_ATTEMPTS = 3                 # first try + two retries, and never more
_EMAIL_BACKOFF = 1.0                # seconds, doubled per retry
_EMAIL_QUEUE_MAX = 128              # a bound, so a provider outage cannot grow


def _resend_key():
    return (os.environ.get("RESEND_API_KEY") or "").strip()


def _email_from():
    """The sender header. Overridable, but never empty and never a secret."""
    return (os.environ.get("AYAR_EMAIL_FROM") or "").strip() or _EMAIL_FROM_DEFAULT


def _email_timeout():
    return max(3, min(30, _i(os.environ.get("RESEND_TIMEOUT", 0))
                      or _EMAIL_TIMEOUT))


def _mask_email(addr):
    """All a log line is allowed to remember about somebody's address.

    Enough to tell two recipients apart while reading a failure, not enough to
    be a mailing list if the logs are ever copied somewhere they should not be.
    """
    addr = str(addr or "")
    if "@" not in addr:
        return "•••"
    local, _, domain = addr.rpartition("@")
    bits = domain.rsplit(".", 1)
    dom = (domain[:1] + "•••." + bits[1]) if len(bits) == 2 else "•••"
    return (local[:1] or "•") + "•••@" + dom


def _otp_log(event, **fields):
    """One line per delivery attempt, on stdout, where `docker logs` sees it.

    What may NEVER appear here: the API key, the six digits, the sealed relay,
    a full destination address, or a raw provider body (Resend echoes the
    message back, HTML and all). What must: enough to answer «did it go out,
    on which channel, how long did it take, and what did the provider say».
    """
    parts = ["[ayar-otp]", str(event)]
    for key, value in fields.items():
        if value is None or value == "":
            continue
        parts.append("%s=%s" % (key, str(value).replace("\n", " ")[:160]))
    print(" ".join(parts), flush=True)


class Delivery(dict):
    """The outcome of one send.

    A dict so it can be logged and stored, with `__bool__` wired to `ok` on
    purpose: the old contract was a bare `False` and every call site says
    `if result` / `bool(result)`. A plain dict is truthy when it is non-empty,
    which would have turned every FAILED send into a success the day this grew
    fields. Truth here is the provider's answer, nothing else.
    """

    def __bool__(self):
        return bool(self.get("ok"))

    __nonzero__ = __bool__


def _delivery(ok, provider="", status=0, ref="", error="", attempts=0, ms=0):
    return Delivery(ok=bool(ok), provider=provider, status=int(status or 0),
                    ref=str(ref or ""), error=str(error or ""),
                    attempts=int(attempts or 0), ms=int(ms or 0))


#: What a code is FOR changes three sentences of the same mail. The recovery
#: mail («reset») keeps its original wording word for word.
_OTP_MAIL_PURPOSE = {
    "reset": ("کد بازیابی رمز عیار", "بازیابی رمز عبور",
              "برای انتخاب رمز تازه، این کد را در صفحهٔ بازیابی «عیار» وارد کن:",
              "کد بازیابی رمز"),
    "password": ("کد تأیید تغییر رمز عیار", "تغییر رمز عبور",
                 "برای تغییر رمز حساب «عیار»، این کد را در تنظیمات وارد کن:",
                 "کد تأیید تغییر رمز"),
    "forgot": ("کد بازیابی رمز عیار", "بازیابی رمز عبور",
               "برای گذاشتن رمز تازه، این کد را در تنظیمات «عیار» وارد کن:",
               "کد بازیابی رمز"),
    "email": ("کد تأیید ایمیل تازهٔ عیار", "تأیید ایمیل تازه",
              "برای ثبت همین ایمیل روی حساب «عیار»، این کد را در تنظیمات وارد کن:",
              "کد تأیید ایمیل"),
    "verify": ("کد تأیید ایمیل حساب عیار", "تأیید ایمیل حساب",
               "برای تأیید ایمیل حساب «عیار»، این کد را در برنامه وارد کن:",
               "کد تأیید ایمیل"),
    "signup": ("کد تأیید ثبت‌نام در عیار", "تأیید ایمیل برای ساخت حساب",
               "برای ساختن حساب «عیار» با همین ایمیل، این کد را در صفحهٔ ثبت‌نام وارد کن:",
               "کد تأیید ثبت‌نام"),
}


def _otp_email_bodies(code, purpose="reset"):
    """The message itself: Persian, right-to-left, no image, no link.

    The validity sentence is COMPUTED from `_OTP_TTL`, so the mail cannot
    drift away from the policy the server actually enforces. It is the CODE's
    life — never `_RESEND_COOLDOWN`, which is the wait before another code may
    be asked for and has nothing to do with how long this one works.

    No remote image and no button: an OTP mail that needs to load something
    from the network renders as a broken box in every client that blocks
    remote content, which is most of them on a first message from a new
    domain.
    """
    minutes = _q(max(1, int(round(_OTP_TTL / 60.0))))
    digits = str(code)
    subject, heading, sentence, text_head = _OTP_MAIL_PURPOSE.get(
        purpose, _OTP_MAIL_PURPOSE["reset"])
    if purpose == "reset":
        subject = _EMAIL_SUBJECT
    text = (
        "عیار\n"
        + text_head + "\n\n"
        + sentence + "\n\n"
        "    %s\n\n"
        "این کد %s دقیقه اعتبار دارد و فقط یک‌بار کار می‌کند.\n"
        "اگر شما این درخواست را انجام نداده‌اید، این ایمیل را نادیده بگیرید.\n\n"
        "عیار — ayardevelop.com\n"
    ) % (digits, minutes)
    body = """
<div dir="rtl" lang="fa" style="margin:0;padding:24px 12px;background:#f5f2ec;
 font-family:Tahoma,Vazirmatn,'Segoe UI',Arial,sans-serif;color:#2b2b2b">
  <!-- An email carries no reset stylesheet, so `box-sizing` is whatever the
       client defaults to. Without it `max-width` caps the CONTENT box and the
       44px of padding is added on top — a card meant to be 460px wide draws
       at 504px in a wide client. It does not overflow a phone (an auto-width
       block still shrinks to fit), it is simply not the width it says. -->
  <div style="max-width:460px;width:100%;box-sizing:border-box;margin:0 auto;
   background:#ffffff;border-radius:18px;padding:28px 22px;
   border:1px solid #ece5d8">
    <div style="font-size:22px;font-weight:bold;color:#9a7b1f">عیار</div>
    <div style="font-size:15px;color:#6f6a60;margin-top:2px">HEADING</div>
    <hr style="border:none;border-top:1px solid #efe9dd;margin:18px 0">
    <p style="font-size:15px;line-height:2;margin:0 0 16px">
      SENTENCE
    </p>
    <div dir="ltr" style="font-size:34px;font-weight:bold;letter-spacing:10px;
     text-align:center;background:#faf6ee;border:1px solid #ece5d8;
     border-radius:14px;padding:16px 8px;margin:0 0 16px;
     font-family:'Courier New',monospace;color:#1f1f1f">CODE</div>
    <p style="font-size:14px;line-height:2;margin:0 0 8px;color:#4a4640">
      این کد MIN دقیقه اعتبار دارد و فقط یک‌بار کار می‌کند.
    </p>
    <p style="font-size:14px;line-height:2;margin:0;color:#7a736a">
      اگر شما این درخواست را انجام نداده‌اید، این ایمیل را نادیده بگیرید.
    </p>
    <hr style="border:none;border-top:1px solid #efe9dd;margin:18px 0">
    <div style="font-size:12px;color:#9b948a">عیار — ayardevelop.com</div>
  </div>
</div>
"""
    body = (body.replace("HEADING", html.escape(heading))
            .replace("SENTENCE", html.escape(sentence))
            .replace("CODE", html.escape(digits)).replace("MIN", minutes))
    return subject, body.strip(), text


def _idempotency_key(ticket):
    """Stable per CHALLENGE, so a retry cannot become a second email.

    Derived rather than the ticket itself: the ticket is what the browser
    holds to spend the code, and there is no reason to hand a copy of it to a
    third party. A resend past the cooldown mints a NEW ticket, so it gets a
    new key and is meant to arrive as a second message.
    """
    return "ayar-otp-" + hmac.new(_secret(),
                                  ("otp-idem:" + str(ticket or "")).encode("utf-8"),
                                  hashlib.sha256).hexdigest()[:40]


def _resend_post(payload, idem_key, timeout):
    """One POST. Returns (status, parsed_json_or_None, short_error_or_'')."""
    # On the test lane nothing leaves the box: the message is filed in the
    # outbox and the provider's success shape is returned, so every caller
    # above here behaves exactly as it does for a customer. See ayar_outbox.
    if ayar_outbox.capture(
            "email",
            to=", ".join(payload.get("to") or []) if isinstance(
                payload.get("to"), list) else payload.get("to", ""),
            subject=payload.get("subject", ""),
            body=payload.get("html") or payload.get("text") or "",
            meta={"from": payload.get("from", ""), "idem": idem_key}):
        return 200, {"id": "outbox-" + idem_key[:24]}, ""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(_RESEND_ENDPOINT, data=data, method="POST")
    request.add_header("Authorization", "Bearer " + _resend_key())
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    # Resend honours this for 24h; a retry after an ambiguous timeout is then
    # the same message rather than a second one landing in the same inbox.
    request.add_header("Idempotency-Key", idem_key)
    request.add_header("User-Agent", "Ayar/1.0 (+https://ayardevelop.com)")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(65_536)
            return response.getcode(), _json_or_none(raw), ""
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(65_536)
        except Exception:
            pass
        return int(exc.code or 0), _json_or_none(raw), ""
    except urllib.error.URLError as exc:
        # DNS, refused connection, TLS — and a timeout arrives wrapped here on
        # some paths and bare on others, so both are caught.
        reason = getattr(exc, "reason", exc)
        name = ("timeout" if isinstance(reason, (socket.timeout, TimeoutError))
                else type(reason).__name__)
        return 0, None, "network:" + name
    except (socket.timeout, TimeoutError):
        return 0, None, "network:timeout"
    except Exception as exc:                       # never kill the worker
        return 0, None, "client:" + type(exc).__name__


def _json_or_none(raw):
    try:
        return json.loads((raw or b"").decode("utf-8", "replace"))
    except (ValueError, AttributeError):
        return None


def _resend_error_tag(status, parsed):
    """A SHORT, log-safe label for what the provider said.

    Deliberately not the body: Resend echoes the message it was given back in
    some errors, and the message contains the six digits.
    """
    name = ""
    if isinstance(parsed, dict):
        name = str(parsed.get("name") or parsed.get("error") or "")[:40]
        name = re.sub(r"[^A-Za-z0-9_.-]", "", name)
    return ("http:%d" % int(status or 0)) + (("/" + name) if name else "")


def send_otp_email(dest, code, ticket="", purpose="reset"):
    """Hand one six-digit code to Resend. Never raises; always answers.

    Retries only what is safe to retry — a network failure, a 429, a 5xx —
    and at most `_EMAIL_ATTEMPTS` times, because an OTP that has not gone out
    in ten seconds is better re-asked for by the person than hammered at by
    the server. 401/403 (bad or missing key) and 422 (the sender domain is not
    verified) are configuration, not weather: retrying them only multiplies
    the log line that says so.
    """
    started = time.monotonic()
    if not _resend_key():
        # Loud on purpose. This is the one failure that is nobody's network
        # and everybody's problem: the shop looks like it is sending mail and
        # is not.
        _otp_log("config-error", channel="email", provider="resend",
                 error="RESEND_API_KEY-missing")
        return _delivery(False, "resend", error="no-api-key")
    try:
        to = clean_email(dest)
    except GoldError:
        _otp_log("skipped", channel="email", provider="resend",
                 error="bad-destination")
        return _delivery(False, "resend", error="bad-destination")

    subject, body_html, body_text = _otp_email_bodies(code, purpose)
    payload = {"from": _email_from(), "to": [to], "subject": subject,
               "html": body_html, "text": body_text}
    idem_key = _idempotency_key(ticket)
    timeout = _email_timeout()
    status, parsed, neterr = 0, None, ""
    for attempt in range(1, _EMAIL_ATTEMPTS + 1):
        status, parsed, neterr = _resend_post(payload, idem_key, timeout)
        ms = int((time.monotonic() - started) * 1000)
        if 200 <= status < 300:
            ref = ""
            if isinstance(parsed, dict):
                ref = str(parsed.get("id") or "")[:64]
            if not ref:
                # A 2xx whose body is not the documented {"id": …}. The send
                # was accepted, so it is not a failure — but say so, because
                # it means the contract moved under us.
                _otp_log("odd-response", channel="email", provider="resend",
                         status=status, dest=_mask_email(to))
            _otp_log("sent", channel="email", provider="resend", status=status,
                     ref=ref or "-", dest=_mask_email(to), ms=ms,
                     attempts=attempt)
            return _delivery(True, "resend", status, ref, "", attempt, ms)

        tag = neterr or _resend_error_tag(status, parsed)
        retryable = (status == 0 or status == 429 or 500 <= status < 600)
        last = attempt >= _EMAIL_ATTEMPTS or not retryable
        _otp_log("failed" if last else "retry", channel="email",
                 provider="resend", status=status or "-", error=tag,
                 dest=_mask_email(to), ms=ms, attempts=attempt)
        if last:
            return _delivery(False, "resend", status, "", tag, attempt, ms)
        time.sleep(min(6.0, _EMAIL_BACKOFF * (2 ** (attempt - 1))))
    # Unreachable: the loop always returns. Kept so a future edit to the range
    # cannot fall off the end into an implicit None that reads as «failed but
    # with no reason».
    return _delivery(False, "resend", status, "",
                     neterr or _resend_error_tag(status, parsed),
                     _EMAIL_ATTEMPTS, int((time.monotonic() - started) * 1000))


def deliver_otp(user, channel, dest, code, ticket=""):
    """The one place a real sender is plugged in. Email has one; SMS does not.

    Returns a `Delivery` — truthy only when the provider ACCEPTED the message.
    Two rules that predate this function having a provider and still hold:

      • The return value never reaches the browser. `_reset_answer` carries no
        «sent» flag on purpose — «the message went out» is a fact about an
        account that exists, and a caller who can read it can enumerate. What
        the outcome does reach is `gs_otp.delivery`, which is server state.
      • This runs on the delivery WORKER, not on the request. See the note
        above `_RESEND_ENDPOINT`.

    SMS is deliberately left provider-neutral: no gateway, no fake success,
    and above all no silent fallback to email — a code sent somewhere nobody
    is waiting for it is worse than no code at all. Until a gateway exists the
    sealed `relay` stays in the row and the admin console reads it out loud,
    which is what this shop has always actually done.
    """
    if channel == "email":
        return send_otp_email(dest, code, ticket)
    if str(channel or "").startswith("acct:"):
        # A code a signed-in person asked for from their own settings
        # (update `account_security`). Always email — SMS still has no sender.
        return send_otp_email(dest, code, ticket, purpose=str(channel)[5:])
    if channel == "signup":
        # «ساخت حساب»: the address typed on the signup form, before any
        # account exists (see `request_signup_code`).
        return send_otp_email(dest, code, ticket, purpose="signup")
    _otp_log("skipped", channel=str(channel or "?"), error="no-provider")
    return _delivery(False, "", error="no-provider")


# ── which channels are actually open ───────────────────────────────────────
#
# `deliver_otp` above is the seam a future SMS gateway plugs into; this tuple
# is the door in front of it. They are separate on purpose: the seam says
# «here is where a sender goes», this says «is one there yet». Adding "phone"
# to the tuple is the ONE line that turns SMS recovery back on once
# `deliver_otp` can really send one.
#
# The reason a missing sender has to be refused at the door rather than
# handled downstream: `request_reset` mints a code, claims the two-minute
# gate and tells the screen to go and wait for six digits. Doing all of that
# for a channel that cannot deliver leaves the person watching a countdown for
# a message that is never coming, AND locks them out of the email path they
# could have used — the gate is one wall per account, not one per channel.
_CHANNEL_LIVE = ("email",)

# One sentence per closed channel. It is a fact about this SERVER, decided
# from the channel string alone before the database is touched at all, so it
# is safe to be specific about in a way that no answer about an account ever
# is — see `_reset_answer`.
_CHANNEL_DOWN = {
    "phone": "ارسال پیامک موقتاً در دسترس نیست.",
}


def channel_live(channel):
    """Is there a sender behind this channel right now?

    Deliberately NOT «is a key configured». Email keeps its door open with no
    `RESEND_API_KEY` because a failed send still leaves the sealed code in
    `gs_otp.relay` for the admin console to read out loud — that fallback is
    the shop's oldest working path and it is a delivery problem, not a closed
    channel. SMS has no sender at all, which is a different thing.
    """
    return str(channel or "") in _CHANNEL_LIVE


# ── the delivery worker ────────────────────────────────────────────────────
#
# One thread, one bounded queue. Not a thread per send: a provider outage
# would then be an unbounded thread factory driven by anyone who can type an
# identifier into a public form.

_OTP_QUEUE = queue.Queue(maxsize=_EMAIL_QUEUE_MAX)
_OTP_WORKER = None
_OTP_WORKER_LOCK = threading.Lock()
_OTP_PENDING = 0
_OTP_IDLE = threading.Condition()


def _delivery_worker():
    global _OTP_PENDING
    while True:
        job = _OTP_QUEUE.get()
        try:
            result = deliver_otp(job["user"], job["channel"], job["dest"],
                                 job["code"], job["ticket"])
            _record_delivery(job["ticket"], result)
        except Exception as exc:
            # A worker that dies takes every FUTURE send with it, so nothing
            # in here is allowed to escape. The row keeps `queued`, the log
            # says why, and the person can ask for another code in two minutes.
            _otp_log("worker-error", channel=job.get("channel"),
                     error=type(exc).__name__)
        finally:
            with _OTP_IDLE:
                _OTP_PENDING -= 1
                _OTP_IDLE.notify_all()


def _record_delivery(ticket, result):
    """Write what the provider answered onto the challenge it belongs to.

    On success the sealed relay goes: the code is now a secret between the
    server and one inbox, and there is no reason for the admin console to be
    able to read it back for the next ten minutes. On failure it STAYS — that
    is the fallback this shop ran on before there was a provider, and a failed
    send is exactly when it is needed.
    """
    conn = db()
    ok = bool(result)
    with _DB_LOCK:
        if ok:
            conn.execute(
                "UPDATE gs_otp SET relay='', delivery='sent', provider=?, "
                "provider_ref=?, provider_error='', delivered_at=? "
                "WHERE ticket=?",
                (result.get("provider") or "", result.get("ref") or "",
                 now_iso(), ticket))
        else:
            state = "skipped" if result.get("error") == "no-provider" else "failed"
            conn.execute(
                "UPDATE gs_otp SET delivery=?, provider=?, provider_error=? "
                "WHERE ticket=?",
                (state, result.get("provider") or "",
                 (result.get("error") or "")[:120], ticket))
        conn.commit()


def _queue_delivery(user, channel, dest, code, ticket):
    """Hand one send to the worker. Called AFTER the commit, outside the lock.

    Outside `_DB_LOCK` because the worker takes that same lock to write the
    outcome, and after the commit because a fast provider can answer before a
    slow disk has flushed the row the answer belongs to.
    """
    global _OTP_WORKER, _OTP_PENDING
    with _OTP_WORKER_LOCK:
        if _OTP_WORKER is None or not _OTP_WORKER.is_alive():
            _OTP_WORKER = threading.Thread(target=_delivery_worker,
                                           name="ayar-otp-delivery",
                                           daemon=True)
            _OTP_WORKER.start()
    job = {"user": user, "channel": channel, "dest": dest, "code": code,
           "ticket": ticket}
    with _OTP_IDLE:
        _OTP_PENDING += 1
    try:
        _OTP_QUEUE.put_nowait(job)
    except queue.Full:
        with _OTP_IDLE:
            _OTP_PENDING -= 1
            _OTP_IDLE.notify_all()
        # The bound did its job. The row stays `queued` with its relay intact,
        # so the code is not lost — it is simply back to being read out loud.
        _otp_log("dropped", channel=channel, error="queue-full")
        _record_delivery(ticket, _delivery(False, "", error="queue-full"))
    return True


def otp_delivery_settled(timeout=15.0):
    """Block until every queued send has been answered for. Tests and scripts.

    Nothing in the request path waits on this; it exists so a test can assert
    on the outcome of a send instead of sleeping and hoping.
    """
    deadline = time.monotonic() + float(timeout)
    with _OTP_IDLE:
        while _OTP_PENDING > 0:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            _OTP_IDLE.wait(min(0.25, left))
    return True


def _relay_key():
    return b"gold-otp-relay:" + _secret()


def _xor_sha256_stream(key, iv, data):
    """SHA256(key || iv || counter) as a keystream, XOR'd over `data`."""
    out = bytearray(len(data))
    off = 0
    n = 0
    while off < len(data):
        block = hashlib.sha256(key + iv + struct.pack(">I", n)).digest()
        take = min(len(block), len(data) - off)
        for i in range(take):
            out[off + i] = data[off + i] ^ block[i]
        off += take
        n += 1
    return bytes(out)


def _seal_relay(code):
    """Seal a relay code so the sqlite file is not a list of live OTPs."""
    pt = (code or "").encode("utf-8")
    key = _relay_key()
    iv = secrets.token_bytes(16)
    ct = _xor_sha256_stream(key, iv, pt)
    mac = hmac.new(key, iv + ct, hashlib.sha256).hexdigest()
    return "v1:%s:%s:%s" % (iv.hex(), ct.hex(), mac)


def _open_relay(blob):
    """Undo `_seal_relay`. Missing or legacy plaintext (no v1:) is nothing."""
    blob = blob or ""
    if not blob.startswith("v1:"):
        return ""
    try:
        _, iv_hex, ct_hex, mac_hex = blob.split(":", 3)
        iv = bytes.fromhex(iv_hex)
        ct = bytes.fromhex(ct_hex)
        mac = bytes.fromhex(mac_hex)
    except (ValueError, TypeError):
        return ""
    key = _relay_key()
    expected = hmac.new(key, iv + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        return ""
    try:
        return _xor_sha256_stream(key, iv, ct).decode("utf-8")
    except UnicodeDecodeError:
        return ""


# ── the resend gate: whose clock the countdown actually is ─────────────────
#
# Everything about «may another code be asked for yet» is decided here, in the
# database, from absolute wall-clock deadlines. The phone is told the deadline
# and never trusted with it: a reload, a second device, an edited script or a
# wound-forward clock all arrive back at this table.


def _gate_key(kind, value):
    """One opaque key per gate. An identifier is HASHED into it.

    A row keyed by the literal «zargar@shop.ir» would make this table a list
    of everyone who has ever asked for a code — and of every address somebody
    guessed. The HMAC keeps the table a set of anonymous counters.
    """
    if kind == "uid":
        return "u:%d" % int(value)
    # Spelled out rather than derived from `kind[0]`: «ident» and «ip» share a
    # first letter, and two kinds of gate sharing a namespace is the sort of
    # thing that works until the day it silently does not.
    prefix = {"ident": "i", "ip": "p"}[kind]
    digest = hmac.new(_secret(),
                      ("gold-reset-gate:%s:%s" % (kind, value)).encode("utf-8"),
                      hashlib.sha256).hexdigest()
    return "%s:%s" % (prefix, digest[:32])


def _gate_ident(ident):
    """The identifier, spelled the ONE way that shares a gate with itself.

    «Zargar@Shop.IR», «zargar@shop.ir» and «۰۹۱۲ ۳۴۵ ۶۷۸۹» must not each buy
    a fresh two minutes, so the string is canonicalised exactly the way the
    lookup canonicalises it before it is hashed.
    """
    kind = ident_kind(ident)
    v = _s(ident, 120).strip()
    if kind == "phone":
        try:
            v = clean_phone(v, required=False) or v
        except GoldError:
            pass
    return "%s:%s" % (kind, v.lower())


def _gate_wait(row, now):
    """When this gate opens: the cooldown, or the hourly cap if that is later."""
    if not row:
        return 0.0
    wait = float(row["resend_at"] or 0)
    if int(row["hits"] or 0) >= _OTP_PER_HOUR:
        window_end = float(row["window_start"] or 0) + 3600
        if window_end > now and window_end > wait:
            wait = window_end
    return wait


def _gate_prune(conn, now):
    """Drop rows that can no longer refuse anything. Bounded by one hour."""
    conn.execute("DELETE FROM gs_reset_gate WHERE resend_at < ? "
                 "AND window_start < ?", (now, now - 3600))


def _gate_look(conn, keys, now):
    """The LATEST wall any of these gates puts up, and the row that put it up."""
    best_at, best_row = 0.0, None
    for key in keys:
        row = conn.execute("SELECT * FROM gs_reset_gate WHERE key=?",
                           (key,)).fetchone()
        wait = _gate_wait(row, now)
        if wait > best_at:
            best_at, best_row = wait, row
    return best_at, best_row


def _gate_claim(conn, keys, now, ticket):
    """Spend a request against every gate it answers to."""
    for key in keys:
        row = conn.execute("SELECT * FROM gs_reset_gate WHERE key=?",
                           (key,)).fetchone()
        hits, window_start = 1, now
        if row and float(row["window_start"] or 0) > now - 3600:
            hits = int(row["hits"] or 0) + 1
            window_start = float(row["window_start"] or 0)
        conn.execute(
            "INSERT INTO gs_reset_gate(key,ticket,hits,window_start,"
            "issued_at,resend_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET ticket=excluded.ticket,"
            "hits=excluded.hits,window_start=excluded.window_start,"
            "issued_at=excluded.issued_at,resend_at=excluded.resend_at",
            (key, ticket, hits, window_start, now, now + _RESEND_COOLDOWN))


def _gate_clear(conn, keys):
    for key in keys:
        conn.execute("DELETE FROM gs_reset_gate WHERE key=?", (key,))


def _ip_flood(conn, ip, now):
    """A blunt per-address cap, so one script cannot fill the gate table.

    Nothing about an ACCOUNT is decided here, so this one is allowed to say
    plainly what happened — it is the same sentence signup gives, and it
    describes the caller, never the caller's target.
    """
    if not ip:
        return False
    key = _gate_key("ip", ip)
    row = conn.execute("SELECT * FROM gs_reset_gate WHERE key=?",
                       (key,)).fetchone()
    hits, window_start = 1, now
    if row and float(row["window_start"] or 0) > now - 3600:
        hits = int(row["hits"] or 0) + 1
        window_start = float(row["window_start"] or 0)
    conn.execute(
        "INSERT INTO gs_reset_gate(key,ticket,hits,window_start,issued_at,"
        "resend_at) VALUES(?,'',?,?,0,0) ON CONFLICT(key) DO UPDATE SET "
        "hits=excluded.hits,window_start=excluded.window_start",
        (key, hits, window_start))
    return hits > _RESET_PER_IP_HOUR


def _reset_answer(ticket, channel, issued, issued_at, resend_at, now):
    """The ONE shape every recovery request answers with.

    Identical for an account that exists, an account that does not, an account
    with no address on the channel that was asked for, and a request that
    arrived too soon — because any difference between those four is a
    directory. In particular there is no «sent» flag: the day a real sender is
    plugged in, whether delivery succeeded is a fact ABOUT the account and
    must not travel back down this wire.

    `server_now` is what makes the countdown honest across a backgrounded PWA
    and a wrong device clock: the client is handed the server's own reading of
    the same instant, and every remaining-time it ever draws is the difference
    between two absolute numbers rather than a variable it decrements.
    """
    expires_at = issued_at + _OTP_TTL
    return {
        "ticket": ticket,
        "channel": channel,
        "dest": "",
        # True when THIS request was allowed through the gate — which is not
        # the same as «a message went out», and says nothing about anybody.
        "issued": bool(issued),
        "server_now": round(now, 3),
        "resend_at": round(resend_at, 3),
        "resend_in": max(0, int(math.ceil(resend_at - now))),
        "expires_at": round(expires_at, 3),
        "expires_in": max(0, int(math.ceil(expires_at - now))),
        "cooldown": _RESEND_COOLDOWN,
    }


def request_reset(body, ip=""):
    """Mint a one-time code. Answers the same whether or not the account exists.

    Three questions, answered in this order and for three different reasons:

      0. Is the CHANNEL open? SMS has no gateway yet, so asking for a code by
         SMS is refused out loud and nothing is minted — see `channel_live`.
      1. Does the CHANNEL agree with what was typed? A mobile number is not an
         email address, and asking for «the code by email» while holding one is
         a mistake worth naming out loud. It is decided from the string alone,
         so it is safe to be specific about.
      2. Is the gate open? That is the two-minute cooldown, and it lives in the
         database — see `_gate_claim`. A refusal here is NOT an error: the same
         ticket and the same deadline come back, so a phone that reloaded, or a
         second device, simply resynchronises onto the wait already running.

    The ticket is opaque and random, so holding one proves nothing about who it
    belongs to. The JSON never carries a destination (masked or not) and never
    a distinct error for «no such account» / «no address on that channel» /
    «too many»: those would be a directory.
    """
    conn = db()
    ident = _s(body.get("ident"), 120).strip()
    want = "phone" if str(body.get("channel") or "") == "phone" else "email"
    # Before ANY of that: is this channel open at all? Checked first — ahead of
    # the empty box and ahead of the mismatch — because it is the more
    # fundamental fact and the other two sentences would misdirect. Telling
    # somebody to «enter a mobile number» for a channel that cannot send is
    # advice that leads nowhere. Nothing below this line runs: no ticket, no
    # code, no gate claimed, and the database is not touched, so this cannot be
    # an oracle and cannot be a way to spend somebody else's cooldown.
    if not channel_live(want):
        raise GoldError(_CHANNEL_DOWN.get(
            want, "این روش موقتاً در دسترس نیست."))
    if not ident:
        raise GoldError("شمارهٔ موبایل یا ایمیل خود را بنویس.")
    kind = ident_kind(ident)
    if kind not in ("email", "phone"):
        raise GoldError("فقط شمارهٔ موبایل یا ایمیل برای بازیابی رمز پذیرفته می‌شود.")
    mismatch = _CHANNEL_MISMATCH.get((want, kind))
    if mismatch:
        raise GoldError(mismatch)

    now = time.time()
    row = find_user(ident)
    if row is not None and not row["active"]:
        row = None
    keys = [_gate_key("ident", _gate_ident(ident))]
    if row is not None:
        keys.append(_gate_key("uid", row["id"]))

    pending_send = None
    with _DB_LOCK:
        _gate_prune(conn, now)
        flooded = _ip_flood(conn, ip, now)
        conn.commit()
        if flooded:
            raise GoldError("تعداد درخواست‌ها زیاد شد؛ کمی بعد دوباره "
                            "امتحان کن.")

        open_at, gate_row = _gate_look(conn, keys, now)
        if open_at > now and gate_row is not None:
            # Too soon. Hand back the deadline that is already running and the
            # ticket it was minted with, so the screen the person is looking at
            # is right again without a second code existing.
            return _reset_answer(gate_row["ticket"], want, False,
                                 float(gate_row["issued_at"] or now),
                                 open_at, now)

        ticket = secrets.token_urlsafe(18)
        # The channel the person CHOSE, and no other. Falling back to the
        # other address when this one is empty used to look helpful and was
        # in fact a code sent somewhere nobody was waiting for it.
        dest = ""
        if row is not None:
            dest = (row["email"] if want == "email" else row["phone"]) or ""
        if row is not None and dest:
            code = _otp_code()
            salt, hsh, iters = _hash_password(code, iters=60_000)
            # Sealed unconditionally, and unsealed again by nobody unless the
            # send FAILS: the worker wipes this column the moment a provider
            # accepts the message. Writing it up front is what makes a
            # provider outage a code the admin can still read out loud rather
            # than a code that never existed.
            conn.execute(
                "INSERT INTO gs_otp(ticket,uid,channel,dest,salt,hash,iters,"
                "relay,delivery,created_at,expires,resend_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (ticket, row["id"], want, dest, salt, hsh, iters,
                 _seal_relay(code), "queued", now_iso(),
                 now + _OTP_TTL, now + _RESEND_COOLDOWN))
            # Handed over AFTER this block commits, never inside the lock and
            # never on this thread — see `_queue_delivery`.
            pending_send = (row, want, dest, code, ticket)
        else:
            # Nothing was minted — and the difference has to be invisible from
            # the outside, including with a stopwatch. Hashing a code nobody
            # will ever see pays the same PBKDF2 bill the real path just paid.
            _hash_password(_otp_code(), iters=60_000)
        # The gate is spent either way: a request for an address that is not
        # there costs exactly what a real one costs, or the difference is the
        # oracle.
        _gate_claim(conn, keys, now, ticket)
        conn.commit()
    if pending_send is not None:
        _queue_delivery(*pending_send)
    return _reset_answer(ticket, want, True, now, now + _RESEND_COOLDOWN, now)


def confirm_reset(body):
    """Spend the code and set the new password, in one step.

    One step on purpose: a two-step «verify, then set» hands out a second
    token that is itself a password-equivalent, and there is no screen in this
    app that needs the gap between them.
    """
    conn = db()
    ticket = _s(body.get("ticket"), 64)
    code = re.sub(r"\D", "", _s(body.get("code"), 12).translate(_FA_DIGITS))
    new = _check_password(body.get("password"), "رمز تازه")
    row = conn.execute("SELECT * FROM gs_otp WHERE ticket=?",
                       (ticket,)).fetchone()
    bad = GoldError("کد درست نیست یا منقضی شده.")
    if not row or row["used_at"] or row["expires"] < time.time() \
            or row["channel"] not in ("email", "phone"):
        # A code minted inside settings (`acct:*`) is not a recovery code: the
        # login page must never be a second door for it.
        # A ticket nobody minted (or one already spent) must cost the same
        # wall-clock as a real one, or the difference between «this ticket is
        # live» and «this ticket is fiction» is readable with a stopwatch.
        _burn_hash(code)
        raise bad
    if row["tries"] >= _OTP_MAX_TRIES:
        raise GoldError("تعداد تلاش‌ها زیاد شد؛ یک کد تازه بگیر.")
    if not _verify_password(code, row["salt"], row["hash"], row["iters"]):
        with _DB_LOCK:
            conn.execute("UPDATE gs_otp SET tries=tries+1 WHERE ticket=?",
                         (ticket,))
            # Out of guesses is out of code. Leaving a burnt challenge alive
            # keeps it in the admin console and keeps a six-digit secret in
            # the file for nine more minutes, for nothing.
            conn.execute("UPDATE gs_otp SET expires=0, relay='' "
                         "WHERE ticket=? AND tries >= ?",
                         (ticket, _OTP_MAX_TRIES))
            conn.commit()
        raise bad
    user = user_row(row["uid"])
    if not user or not user["active"]:
        raise GoldError("دسترسی این حساب بسته است؛ با مدیر تماس بگیر.")
    salt, hsh, iters = _hash_password(new)
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET salt=?,hash=?,iters=? WHERE id=?",
                     (salt, hsh, iters, row["uid"]))
        _bump_token_ver(conn, row["uid"])
        # Spent, and the relay goes with it. Every OTHER outstanding code for
        # this account dies too: a password just changed hands, and any code
        # minted before that is now a key to a door that moved.
        conn.execute("UPDATE gs_otp SET used_at=?, relay='' WHERE ticket=?",
                     (now_iso(), ticket))
        conn.execute("UPDATE gs_otp SET expires=0, relay='' WHERE uid=? "
                     "AND used_at=''", (row["uid"],))
        # The cooldown was protecting an account whose password just changed
        # hands. Holding the owner off for another minute now protects nobody,
        # and the identifier gate goes with it so the same box works again.
        _gate_clear(conn, [_gate_key("uid", row["uid"])]
                    + [_gate_key("ident", _gate_ident(v))
                       for v in (user["username"], user["email"],
                                 user["phone"]) if v])
        if row["channel"] == "email" \
                and (row["dest"] or "").lower() == (user["email"] or "").lower():
            _mark_email_verified(conn, row["uid"], user["email"])
        conn.commit()
    # Somebody who just proved they hold the account's contact channel is not
    # the attacker the lockout is for, and locking them out of the password
    # they set thirty seconds ago is the worst moment to be strict. Cleared
    # under all three identifiers because `login` keys the lockout on whatever
    # was TYPED — username, email, or phone all reach the same account.
    for ident in (user["username"], user["email"], user["phone"]):
        if ident:
            _lockout_clear("user", str(ident).lower())
    return row["uid"], user["username"]


# ── «تغییر رمز»، «فراموشی» و «تغییر ایمیل» در تنظیمات (update account_security) ──
#
# Mohsen, 2026-09-15: «تغییر رمز فقط باید با تأیید ایمیل باشه … دقیقاً مثل
# سیستم فراموشی رمز», and beside it «فراموشی» for somebody who is signed in but
# no longer knows the password. Every rule the recovery page has holds here too
# — ten-minute code, two-minute resend, four an hour — and the resend wall is
# the SAME wall (`u:<uid>` in `gs_reset_gate`), so the login page and settings
# cannot be alternated to buy extra codes.
#
# The piece he did not ask for and that makes the rest mean something: the
# account's EMAIL. A code sent to the account's address proves nothing if the
# address itself can be swapped from an unlocked phone, so changing it now
# needs the current password and a code sent to the NEW address, and the old
# address is told.

_ACCT_CHANNEL = {"password": "acct:password", "forgot": "acct:forgot",
                 "email": "acct:email", "verify": "acct:verify"}
_PWCHECK_AFTER = 5
_PWCHECK_WINDOW = 15 * 60


def account_security_on(session=None):
    return release_on("account_security", session)


def _check_current_password(row, password):
    """The current password, with its own lockout: a signed-in session must not
    become a place to guess it at leisure."""
    key = "u:%d" % int(row["id"])
    if _lockout_blocked("pwcheck", key, _PWCHECK_AFTER, _PWCHECK_WINDOW):
        raise GoldError("رمز فعلی چند بار اشتباه وارد شد؛ ۱۵ دقیقه بعد دوباره امتحان کن.")
    if not _verify_password(str(password or "")[:_PASSWORD_MAX], row["salt"],
                            row["hash"], row["iters"]):
        _lockout_fail("pwcheck", key, _PWCHECK_AFTER, _PWCHECK_WINDOW)
        raise GoldError("رمز فعلی درست نیست.")
    _lockout_clear("pwcheck", key)


def _account_answer(ticket, dest, issued, issued_at, resend_at, now):
    out = _reset_answer(ticket, "email", issued, issued_at, resend_at, now)
    # Unlike the login page, this is the person's OWN address shown inside
    # their OWN session — masked, so a screen seen over a shoulder gives
    # nothing away, but present, so they know where to look.
    out["dest"] = mask_email(dest)
    return out


def request_account_code(uid, body, ip=""):
    """Mint a code for «password», «forgot» or «email». Returns the timers."""
    body = body or {}
    purpose = str(body.get("purpose") or "")
    channel = _ACCT_CHANNEL.get(purpose)
    if not channel:
        raise GoldError("درخواست نامعتبر است.")
    row = user_row(uid)
    if not row or not row["active"]:
        raise GoldError("این حساب پیدا نشد.")
    conn = db()
    if purpose == "email":
        dest = clean_email(body.get("email"))
        if dest.lower() == (row["email"] or "").lower():
            raise GoldError("این همان ایمیل فعلی حساب است.")
        if _taken(conn, "email", dest, uid):
            raise GoldError("این ایمیل برای حساب دیگری ثبت شده.")
        if row["email"]:
            _check_current_password(row, body.get("current"))
    else:
        dest = row["email"] or ""
        if not dest:
            raise GoldError("روی حسابت ایمیلی ثبت نشده؛ اول ایمیل را ثبت کن.")
        if purpose == "password":
            _check_current_password(row, body.get("current"))
    now = time.time()
    keys = [_gate_key("uid", row["id"])]
    with _DB_LOCK:
        _gate_prune(conn, now)
        flooded = _ip_flood(conn, ip, now)
        conn.commit()
        if flooded:
            raise GoldError("تعداد درخواست‌ها زیاد شد؛ کمی بعد دوباره امتحان کن.")
        open_at, gate_row = _gate_look(conn, keys, now)
        if open_at > now and gate_row is not None:
            prev = conn.execute("SELECT channel, dest, expires, used_at FROM gs_otp "
                                "WHERE ticket=?", (gate_row["ticket"],)).fetchone()
            if prev is not None and prev["channel"] == channel and not prev["used_at"] \
                    and (prev["dest"] or "").lower() == dest.lower() and prev["expires"] > now:
                # The same request again (a reload, a second tap): the code
                # already on its way, with the deadline already running.
                return _account_answer(gate_row["ticket"], dest, False,
                                       float(gate_row["issued_at"] or now), open_at, now)
            raise GoldError("یک کد همین تازگی فرستاده شده؛ %s ثانیهٔ دیگر می‌شود کد تازه خواست."
                            % _q(int(math.ceil(open_at - now))))
        ticket = secrets.token_urlsafe(18)
        code = _otp_code()
        salt, hsh, iters = _hash_password(code, iters=60_000)
        conn.execute(
            "INSERT INTO gs_otp(ticket,uid,channel,dest,salt,hash,iters,relay,delivery,"
            "created_at,expires,resend_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (ticket, row["id"], channel, dest, salt, hsh, iters, _seal_relay(code),
             "queued", now_iso(), now + _OTP_TTL, now + _RESEND_COOLDOWN))
        _gate_claim(conn, keys, now, ticket)
        conn.commit()
    _queue_delivery(row, channel, dest, code, ticket)
    return _account_answer(ticket, dest, True, now, now + _RESEND_COOLDOWN, now)


def _spend_account_code(uid, body, channels):
    """Check a settings code. Wrong guesses count; a spent code is refused."""
    return _spend_code(body, lambda row: int(row["uid"]) == int(uid)
                       and row["channel"] in channels)


def _spend_code(body, belongs):
    """Check one code against its ticket; `belongs(row)` says whose it is."""
    conn = db()
    ticket = _s(body.get("ticket"), 64)
    code = re.sub(r"\D", "", _s(body.get("code"), 12).translate(_FA_DIGITS))
    if len(code) != 6:
        raise GoldError("کد ۶ رقمی ایمیل را وارد کن.")
    row = conn.execute("SELECT * FROM gs_otp WHERE ticket=?", (ticket,)).fetchone()
    bad = GoldError("کد درست نیست یا منقضی شده.")
    if not row or not belongs(row) \
            or row["used_at"] or row["expires"] < time.time():
        _burn_hash(code)
        raise bad
    if row["tries"] >= _OTP_MAX_TRIES:
        raise GoldError("تعداد تلاش‌ها زیاد شد؛ یک کد تازه بگیر.")
    if not _verify_password(code, row["salt"], row["hash"], row["iters"]):
        with _DB_LOCK:
            conn.execute("UPDATE gs_otp SET tries=tries+1 WHERE ticket=?", (ticket,))
            conn.execute("UPDATE gs_otp SET expires=0, relay='' WHERE ticket=? AND tries >= ?",
                         (ticket, _OTP_MAX_TRIES))
            conn.commit()
        raise bad
    return row


def _spent(conn, row, uid, extra_idents=()):
    conn.execute("UPDATE gs_otp SET used_at=?, relay='' WHERE ticket=?",
                 (now_iso(), row["ticket"]))
    conn.execute("UPDATE gs_otp SET expires=0, relay='' WHERE uid=? AND used_at=''", (uid,))
    _gate_clear(conn, [_gate_key("uid", uid)]
                + [_gate_key("ident", _gate_ident(v)) for v in extra_idents if v])


def change_password_verified(uid, body, forgot=False):
    """«تغییر رمز» (current password + email code) or «فراموشی» (code only)."""
    body = body or {}
    row = user_row(uid)
    if not row or not row["active"]:
        raise GoldError("این حساب پیدا نشد.")
    new = _check_password(body.get("password"), "رمز تازه")
    if not forgot:
        _check_current_password(row, body.get("current"))
    otp = _spend_account_code(uid, body, ("acct:password", "acct:forgot"))
    salt, hsh, iters = _hash_password(new)
    conn = db()
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET salt=?,hash=?,iters=? WHERE id=?",
                     (salt, hsh, iters, int(uid)))
        _bump_token_ver(conn, uid)
        _spent(conn, otp, int(uid), (row["username"], row["email"], row["phone"]))
        if (otp["dest"] or "").lower() == (row["email"] or "").lower():
            _mark_email_verified(conn, uid, row["email"])
        conn.commit()
    for ident in (row["username"], row["email"], row["phone"]):
        if ident:
            _lockout_clear("user", str(ident).lower())
    _lockout_clear("pwcheck", "u:%d" % int(uid))
    send_account_notice(row["email"], "password", row)
    return True


def change_email_verified(uid, body):
    """A new account email: current password (when there was one) + a code
    that reached the NEW address. The old address is told."""
    body = body or {}
    row = user_row(uid)
    if not row or not row["active"]:
        raise GoldError("این حساب پیدا نشد.")
    new_email = clean_email(body.get("email"))
    if new_email.lower() == (row["email"] or "").lower():
        return row["email"]
    if row["email"]:
        _check_current_password(row, body.get("current"))
    otp = _spend_account_code(uid, body, ("acct:email",))
    if (otp["dest"] or "").lower() != new_email.lower():
        raise GoldError("این کد برای ایمیل دیگری فرستاده شده بود.")
    conn = db()
    if _taken(conn, "email", new_email, uid):
        raise GoldError("این ایمیل برای حساب دیگری ثبت شده.")
    old = row["email"] or ""
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET email=? WHERE id=?", (new_email, int(uid)))
        _spent(conn, otp, int(uid), (row["username"], old))
        _mark_email_verified(conn, uid, new_email)
        conn.commit()
    if old:
        send_account_notice(old, "email", row, new_email=new_email)
    return new_email


def set_contact_verified(uid, body):
    """The contact gate with `account_security` on: the phone as before, the
    email only through a code (see `change_email_verified`)."""
    body = body or {}
    row = user_row(uid)
    if not row:
        raise GoldError("این حساب پیدا نشد.")
    email = clean_email(body.get("email"))
    phone = clean_phone(body.get("phone"))
    conn = db()
    if _taken(conn, "phone", phone, uid):
        raise GoldError("این شماره برای حساب دیگری ثبت شده.")
    if email.lower() != (row["email"] or "").lower():
        if not body.get("ticket"):
            raise GoldError("برای ثبت ایمیل، اول کد تأیید را از همان ایمیل بگیر.")
        change_email_verified(uid, dict(body, email=email))
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET phone=? WHERE id=?", (phone, int(uid)))
        conn.commit()
    return {"email": email, "phone": phone}


# ── «تأیید ایمیل» ─────────────────────────────────────────────────────────
#
# Mohsen, 2026-09-19: «بعضی کاربران ممکنه اشتباهی ایمیل ثبت کرده باشند …
# باید همه‌ی کاربران رو مجبور کنیم که یه بار ایمیل خودشون رو تایید کنن», and
# «ثبت نام هم باید از این به بعد با تایید ایمیل باشه».
#
# The record is one `gs_meta` row per account under the SYSTEM owner (−1),
# holding the address that was proven — never a column. A column is a schema
# change, and the published build refuses a ledger whose schema moved
# ([[gold-migration-publish-gate]]); a row under −1 is also out of reach of the
# wipe button, account-owned exports and «بازگردانی دفتر», none of which may
# un-verify anybody. Because the ADDRESS is stored and not a yes/no, an email
# changed by any path at all (the admin console included) is simply not the
# proven one any more — nothing has to remember to clear a flag.
#
# Every code that reached the account's address and was spent counts as proof:
# signup, this card, «تغییر ایمیل», «تغییر رمز»/«فراموشی» and the login page's
# recovery. The ones spent before this existed are read from `gs_otp`, so a
# shop that already proved its address is not asked again.

_EMAIL_OK_KEY = "email_ok:%d"
_EMAIL_PROOF_CHANNELS = ("email", "acct:password", "acct:forgot", "acct:email",
                         "acct:verify")


def email_verify_off():
    """True only on an isolated test server.

    `scripts/_test_server_harness.py` sets `AYAR_EMAIL_VERIFY_OFF=1` so the
    hundred suites that are about something else can sign up in one step and
    reach a screen without the card; the suites ABOUT verification clear it.
    A release lane can never honour it: `ayar_lanes` builds every lane's
    environment from an allow-list that does not carry it, and every lane sets
    `AYAR_LANE`, which switches it off here even if one ever did.
    """
    return (os.environ.get("AYAR_EMAIL_VERIFY_OFF") == "1"
            and not os.environ.get("AYAR_LANE"))


def email_verified(row):
    """Has THIS account's CURRENT email been proven by a code that reached it?"""
    email = ((row["email"] if row else "") or "").strip().lower()
    if not email:
        return False
    conn = db()
    got = conn.execute("SELECT value FROM gs_meta WHERE owner=? AND key=?",
                       (_SYSTEM_OWNER, _EMAIL_OK_KEY % int(row["id"]))).fetchone()
    if got is not None and (got["value"] or "").strip().lower() == email:
        return True
    marks = ",".join("?" * len(_EMAIL_PROOF_CHANNELS))
    return conn.execute(
        "SELECT 1 FROM gs_otp WHERE uid=? AND used_at<>'' AND lower(dest)=? "
        "AND channel IN (%s) LIMIT 1" % marks,
        (int(row["id"]), email) + _EMAIL_PROOF_CHANNELS).fetchone() is not None


def needs_email_verify(row):
    """Must this shopkeeper see the «تأیید ایمیل» card before anything else?

    Not without an email at all — the contact gate owns that account and its
    email step already goes through a code. Not the GOLD_ADMINS account."""
    if not row or email_verify_off():
        return False
    if not (row["email"] or "").strip():
        return False
    if (row["username"] or "").lower() in GOLD_ADMINS:
        return False
    return not email_verified(row)


def _mark_email_verified(conn, uid, email):
    """Write the proof. The caller holds `_DB_LOCK` and commits."""
    conn.execute(
        "INSERT INTO gs_meta(owner,key,value) VALUES(?,?,?) "
        "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
        (_SYSTEM_OWNER, _EMAIL_OK_KEY % int(uid), (email or "").strip().lower()))


def confirm_email_verify(uid, body):
    """Spend the «تأیید ایمیل» card's code (sent by `request_account_code`
    with purpose «verify» to the address already on the account)."""
    body = body or {}
    row = user_row(uid)
    if not row or not row["active"]:
        raise GoldError("این حساب پیدا نشد.")
    if not (row["email"] or ""):
        raise GoldError("روی حسابت ایمیلی ثبت نشده.")
    otp = _spend_account_code(uid, body, ("acct:verify",))
    if (otp["dest"] or "").lower() != (row["email"] or "").lower():
        # The email moved (settings, or the admin) after this code was sent.
        raise GoldError("این کد برای ایمیل قبلی حسابت بود؛ کد تازه بگیر.")
    conn = db()
    with _DB_LOCK:
        _spent(conn, otp, int(uid), (row["username"], row["email"]))
        _mark_email_verified(conn, uid, row["email"])
        conn.commit()
    return True


# ── the signup code ─────────────────────────────────────────────────────────
#
# Minted before any account exists, so the row carries `_SYSTEM_OWNER` for a
# uid — never 0, which is the admin's ledger — and is never passed to `_spent`,
# which would expire every other pending signup code with it. Its resend wall
# is its own gate key per address, so a signup and somebody's password
# recovery for the same address never share two minutes.

def _signup_gate(email):
    return _gate_key("ident", "signup:" + (email or "").strip().lower())


def _signup_answer(ticket, email, issued, issued_at, resend_at, now):
    out = _reset_answer(ticket, "email", issued, issued_at, resend_at, now)
    # In full: the person typed it seconds ago, and seeing it written out is
    # exactly how a typo is caught before an account is built on it.
    out["dest"] = email
    return out


def request_signup_code(body, ip=""):
    """Step one of «ساخت حساب»: check the whole form, mail a code to its email."""
    conn = db()
    _username, email, _phone, _password = _signup_fields(conn, body or {})
    now = time.time()
    keys = [_signup_gate(email)]
    with _DB_LOCK:
        _gate_prune(conn, now)
        flooded = _ip_flood(conn, ip, now)
        conn.commit()
        if flooded:
            raise GoldError("تعداد درخواست‌ها زیاد شد؛ کمی بعد دوباره امتحان کن.")
        open_at, gate_row = _gate_look(conn, keys, now)
        if open_at > now and gate_row is not None:
            prev = conn.execute("SELECT channel, dest, expires, used_at FROM gs_otp "
                                "WHERE ticket=?", (gate_row["ticket"],)).fetchone()
            if prev is not None and prev["channel"] == "signup" and not prev["used_at"] \
                    and (prev["dest"] or "").lower() == email.lower() and prev["expires"] > now:
                # A reload, or «ساختن حساب» tapped again: the code already on
                # its way, with the deadline already running.
                return _signup_answer(gate_row["ticket"], email, False,
                                      float(gate_row["issued_at"] or now), open_at, now)
            raise GoldError("یک کد همین تازگی فرستاده شده؛ %s ثانیهٔ دیگر می‌شود کد تازه خواست."
                            % _q(int(math.ceil(open_at - now))))
        ticket = secrets.token_urlsafe(18)
        code = _otp_code()
        salt, hsh, iters = _hash_password(code, iters=60_000)
        conn.execute(
            "INSERT INTO gs_otp(ticket,uid,channel,dest,salt,hash,iters,relay,delivery,"
            "created_at,expires,resend_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (ticket, _SYSTEM_OWNER, "signup", email, salt, hsh, iters, _seal_relay(code),
             "queued", now_iso(), now + _OTP_TTL, now + _RESEND_COOLDOWN))
        _gate_claim(conn, keys, now, ticket)
        conn.commit()
    _queue_delivery(None, "signup", email, code, ticket)
    return _signup_answer(ticket, email, True, now, now + _RESEND_COOLDOWN, now)


def _spend_signup_code(body, email):
    """The code from step one, for THIS email. Raises on anything else."""
    if not _s(body.get("ticket"), 64):
        raise GoldError("برای ساختن حساب، اول کد تأیید را از ایمیلت بگیر.")
    otp = _spend_code(body, lambda row: row["channel"] == "signup")
    if (otp["dest"] or "").lower() != (email or "").lower():
        raise GoldError("این کد برای ایمیل دیگری فرستاده شده بود؛ کد تازه بگیر.")
    return otp


def _account_notice_bodies(kind, row, new_email=""):
    moment = datetime.now(TEHRAN_TZ)
    jy, jm, jd = _g2j(moment.year, moment.month, moment.day)
    months = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
              "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
    fa = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
    when = ("%d %s %d، ساعت %s" % (jd, months[jm - 1], jy, moment.strftime("%H:%M"))).translate(fa)
    who = row["username"] or ""
    if kind == "password":
        subject = "رمز حساب عیار شما عوض شد"
        heading = "رمز حساب عوض شد"
        lines = ["رمز حساب «%s» در عیار در %s عوض شد." % (who, when),
                 "همهٔ دستگاه‌های دیگر از حساب خارج شدند."]
        warn = ("اگر این کار را خودتان انجام نداده‌اید، همین حالا در صفحهٔ ورود عیار "
                "«رمزم را فراموش کردم» را بزنید و رمز تازه بگذارید.")
    else:
        subject = "ایمیل حساب عیار شما عوض شد"
        heading = "ایمیل حساب عوض شد"
        lines = ["ایمیل حساب «%s» در عیار در %s به %s تغییر کرد." % (who, when, mask_email(new_email)),
                 "از این به بعد کدهای تأیید و بازیابی به ایمیل تازه فرستاده می‌شود."]
        warn = ("اگر این تغییر را خودتان انجام نداده‌اید، فوراً از داخل عیار یا "
                "همین آدرس به پشتیبانی عیار خبر دهید.")
    text = "عیار\n%s\n\n%s\n\n%s\n\nعیار — ayardevelop.com\n" % (
        heading, "\n".join(lines), warn)
    esc = lambda v: html.escape(str(v), quote=True)  # noqa: E731
    body = (
        '<div dir="rtl" lang="fa" style="margin:0;padding:24px 12px;background:#f5f2ec;'
        'font-family:Tahoma,Vazirmatn,\'Segoe UI\',Arial,sans-serif;color:#2b2b2b">'
        '<div style="max-width:460px;width:100%;box-sizing:border-box;margin:0 auto;background:#ffffff;'
        'border-radius:18px;padding:28px 22px;border:1px solid #ece5d8">'
        '<div style="font-size:22px;font-weight:bold;color:#9a7b1f">عیار</div>'
        '<div style="font-size:15px;color:#6f6a60;margin-top:2px">' + esc(heading) + '</div>'
        '<hr style="border:none;border-top:1px solid #efe9dd;margin:18px 0">'
        + "".join('<p style="font-size:15px;line-height:2;margin:0 0 10px">%s</p>' % esc(x) for x in lines)
        + '<div style="margin:16px 0 0;padding:12px 14px;border-radius:12px;background:#fff6e5;'
          'border:1px solid #f0dcae;font-size:13.5px;line-height:2;color:#6b5418">' + esc(warn) + '</div>'
        '<hr style="border:none;border-top:1px solid #efe9dd;margin:18px 0">'
        '<div style="font-size:12px;color:#9b948a">عیار — ayardevelop.com</div>'
        '</div></div>')
    return subject, body, text


def send_account_notice(dest, kind, row, new_email=""):
    """Send «رمز عوض شد» / «ایمیل عوض شد» after the account commit.

    This deliberately completes the provider hand-off before returning.  The
    old daemon thread could disappear during a worker restart and still let
    the email change look successful.  Callers invoke this outside the ledger
    lock, so waiting for the bounded Resend request cannot hold the database.
    A provider failure still does not roll back an already-verified change.
    """
    try:
        to = clean_email(dest)
    except GoldError:
        return False
    if not _resend_key():
        _otp_log("notice-skipped", kind=kind, error="no-api-key")
        return False
    subject, body_html, body_text = _account_notice_bodies(kind, row, new_email)
    payload = {"from": _email_from(), "to": [to], "subject": subject,
               "html": body_html, "text": body_text}
    idem = "notice-" + hashlib.sha256(("%s:%s:%s:%s" % (kind, row["id"], to, time.time()))
                                      .encode()).hexdigest()[:32]

    for attempt in range(1, _EMAIL_ATTEMPTS + 1):
        status, parsed, neterr = _resend_post(payload, idem, _email_timeout())
        if 200 <= status < 300:
            _otp_log("notice-sent", kind=kind, dest=_mask_email(to), attempts=attempt)
            return True
        if not (status == 0 or status == 429 or 500 <= status < 600):
            break
        if attempt < _EMAIL_ATTEMPTS:
            time.sleep(min(6.0, _EMAIL_BACKOFF * (2 ** (attempt - 1))))
    _otp_log("notice-failed", kind=kind, dest=_mask_email(to),
             error=neterr or _resend_error_tag(status, parsed))
    return False


#: «عیار پرو فعال شد» — the mail a buyer gets the moment a payment turns into
#: Pro (Mohsen, 2026-09-23: «یک ایمیل بسیار زیبا و جذاب»). Table layout and
#: inline styles only: Gmail, Outlook and the phone mail apps drop <style>
#: blocks and flexbox. No remote image — first mail from a new domain loads
#: none — so the badge and the seal are drawn with type and borders.
_PRO_MAIL_PLAN = {"monthly": "اشتراک ماهانه", "yearly": "اشتراک سالانه",
                  "lifetime": "اشتراک مادام‌العمر"}


def _pro_activated_bodies(row, plan, until_jalali="", price_toman=0, invoice_id=0):
    esc = lambda v: html.escape(str(v), quote=True)  # noqa: E731
    fa = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
    who = (row["display"] if "display" in row.keys() else "") or row["username"] or ""
    plan_fa = _PRO_MAIL_PLAN.get(plan, "اشتراک پرو")
    until_fa = "مادام‌العمر" if plan == "lifetime" or not until_jalali else until_jalali
    price_fa = ("{:,}".format(int(price_toman or 0)).replace(",", "٬").translate(fa)
                + " تومان") if price_toman else ""
    subject = "تبریک! عیار پرو شما فعال شد ✨"
    facts = [("پلن", plan_fa), ("اعتبار تا", until_fa)]
    if price_fa:
        facts.append(("مبلغ", price_fa))
    if invoice_id:
        facts.append(("شمارهٔ فاکتور", ("#%d" % int(invoice_id)).translate(fa)))
    text = ("عیار پرو\n\nتبریک%s! اشتراک پرو شما فعال شد.\nعیار در دست شماست.\n\n%s\n\n"
            "همهٔ امکانات پرو همین حالا برای دفتر شما باز است.\n"
            "ورود: https://ayardevelop.com\n\nعیار — ayardevelop.com\n") % (
        (" " + who) if who else "", "\n".join("%s: %s" % f for f in facts))
    rows = "".join(
        '<tr><td style="padding:11px 0;border-bottom:1px solid #f1e9d6;font-size:14px;color:#8a7f6b">%s</td>'
        '<td style="padding:11px 0;border-bottom:1px solid #f1e9d6;font-size:15px;font-weight:bold;'
        'color:#2b261c;text-align:left" dir="rtl">%s</td></tr>' % (esc(k), esc(v))
        for k, v in facts)
    body = (
        '<div dir="rtl" lang="fa" style="margin:0;padding:28px 12px;background:#f4efe4;'
        'font-family:Vazirmatn,Tahoma,\'Segoe UI\',Arial,sans-serif;color:#2b261c">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="max-width:480px;margin:0 auto;border-collapse:separate">'
        # the hero: dark, gold type, a seal drawn in borders
        '<tr><td style="background:#16130d;background-image:linear-gradient(160deg,#241d10 0%,#0f0d09 70%);'
        'border-radius:22px 22px 0 0;padding:34px 24px 30px;text-align:center">'
        '<div style="font-size:13px;letter-spacing:3px;color:#b8973f">AYAR PRO</div>'
        '<div style="margin:18px auto 0;width:84px;height:84px;border-radius:50%;'
        'border:2px solid #d9b45a;background:#1d1810;line-height:84px;font-size:38px;'
        'color:#f3d27a;font-weight:bold">✓</div>'
        '<div style="margin-top:20px;font-size:26px;font-weight:bold;color:#f7e3a6">تبریک' + (
            (" " + esc(who) + "\u200f") if who else "") + '!</div>'
        '<div style="margin-top:8px;font-size:17px;color:#e9dcc0">اشتراک پرو شما فعال شد</div>'
        '<div style="margin:18px auto 0;display:inline-block;padding:7px 16px;border-radius:999px;'
        'border:1px solid #6d5a2a;color:#e6c66d;font-size:14px">عیار در دست شماست</div>'
        '</td></tr>'
        # the facts
        '<tr><td style="background:#ffffff;padding:22px 24px 6px;border-left:1px solid #ece3cf;'
        'border-right:1px solid #ece3cf">'
        '<div style="font-size:15px;line-height:2;color:#4a4335">'
        'از همین لحظه همهٔ امکانات «عیار پرو» برای دفتر شما باز است — بدون محدودیت، '
        'روی همهٔ دستگاه‌هایتان.</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin-top:14px">' + rows + '</table></td></tr>'
        # the button
        '<tr><td style="background:#ffffff;padding:22px 24px 28px;text-align:center;'
        'border-left:1px solid #ece3cf;border-right:1px solid #ece3cf;border-bottom:1px solid #ece3cf;'
        'border-radius:0 0 22px 22px">'
        '<a href="https://ayardevelop.com" style="display:inline-block;padding:14px 34px;'
        'border-radius:14px;background:#c9a24a;background-image:linear-gradient(135deg,#e3c16e,#b88a2c);'
        'color:#1b160c;font-size:16px;font-weight:bold;text-decoration:none">ورود به عیار</a>'
        '<div style="margin-top:16px;font-size:12.5px;line-height:1.9;color:#9b917f">'
        'پیش از پایان اشتراک، در خود عیار یادآوری می‌کنیم.</div>'
        '</td></tr>'
        '<tr><td style="padding:18px 8px 0;text-align:center;font-size:12px;color:#a39a88">'
        'این ایمیل به‌خاطر خرید اشتراک در عیار فرستاده شد — ayardevelop.com</td></tr>'
        '</table></div>')
    return subject, body, text


def send_pro_activated_email(user_id, plan, until_iso="", price_toman=0, invoice_id=0):
    """The «عیار پرو فعال شد» mail. Never raises; True when the provider took it.

    Called on its own thread after the payment is written: a slow or failed
    mail must never hold, or undo, a purchase."""
    try:
        row = user_row(user_id)
        if not row or not (row["email"] or "").strip():
            return False
        to = clean_email(row["email"])
    except Exception:
        return False
    if not _resend_key():
        _otp_log("pro-mail-skipped", error="no-api-key")
        return False
    until_jalali = ""
    if until_iso:
        try:
            d = datetime.strptime(str(until_iso)[:10], "%Y-%m-%d")
            jy, jm, jd = _g2j(d.year, d.month, d.day)
            until_jalali = ("%04d/%02d/%02d" % (jy, jm, jd)).translate(
                str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
        except Exception:
            until_jalali = ""
    subject, body_html, body_text = _pro_activated_bodies(row, plan, until_jalali,
                                                          price_toman, invoice_id)
    payload = {"from": _email_from(), "to": [to], "subject": subject,
               "html": body_html, "text": body_text}
    # One mail per invoice, even if a retry or a second worker gets here too.
    idem = "pro-" + hashlib.sha256(("%s:%s:%s" % (user_id, invoice_id, to)).encode()).hexdigest()[:32]
    for attempt in range(1, _EMAIL_ATTEMPTS + 1):
        status, parsed, neterr = _resend_post(payload, idem, _email_timeout())
        if 200 <= status < 300:
            _otp_log("pro-mail-sent", dest=_mask_email(to), attempts=attempt)
            return True
        if not (status == 0 or status == 429 or 500 <= status < 600):
            break
        if attempt < _EMAIL_ATTEMPTS:
            time.sleep(min(6.0, _EMAIL_BACKOFF * (2 ** (attempt - 1))))
    _otp_log("pro-mail-failed", dest=_mask_email(to), error=neterr or _resend_error_tag(status, parsed))
    return False


def reset_requests(limit=25):
    """What the admin console shows: live challenges and how they went out.

    `code` is empty for a challenge a provider ACCEPTED — the worker wiped the
    relay, and the six digits now live only in one inbox and in a hash. What
    is left readable here is exactly what still needs a human: an SMS (no
    gateway yet) and a send that failed.
    """
    conn = db()
    now = time.time()
    out = []
    for row in conn.execute(
            "SELECT o.*, u.username FROM gs_otp o LEFT JOIN gs_user u "
            "ON u.id=o.uid WHERE o.used_at='' AND o.expires > ? "
            "ORDER BY o.created_at DESC LIMIT ?", (now, int(limit))):
        out.append({"ticket": row["ticket"], "uid": row["uid"],
                    "username": row["username"] or "؟",
                    "channel": row["channel"], "dest": row["dest"],
                    "code": _open_relay(row["relay"]), "tries": row["tries"],
                    "created_at": row["created_at"],
                    "delivery": row["delivery"] or "",
                    "provider": row["provider"] or "",
                    "seconds_left": max(0, int(row["expires"] - now))})
    return out


# ── the admin's controls over one account ──────────────────────────────────

def set_user_active(uid, active):
    conn = db()
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET active=? WHERE id=?",
                     (1 if active else 0, int(uid)))
        conn.commit()


def set_user_plan(uid, plan, days=None, until=None, stack=False):
    """Move an account between the two plans, or extend the one it is on.

    Without `stack`, `days` counts from TODAY — the rule this console had
    before «نشان عیار پرو». With it (the `pro_badge` update), days land on top
    of whatever the account still has, exactly the way a purchase does: 25
    days left plus «۳۰ روز» is 55, never 30. One rule for the whole system, so
    a customer who paid and a customer the admin extended by hand can never be
    counted two different ways. `until` is still the way to set an exact date
    on purpose. An empty `days` on the pro plan means no expiry at all.
    """
    plan = "pro" if str(plan or "").lower() == "pro" else "demo"
    if until is not None:
        stamp = _s(until, 10)
        if stamp and not _parse_day(stamp):
            raise GoldError("تاریخ درست نیست.")
        if not stamp and plan == "demo":
            raise GoldError("نسخهٔ دمو بدون تاریخ پایان معنی ندارد.")
    elif days in (None, "", 0) and plan == "pro":
        stamp = ""
    else:
        n = _i(days) or (DEMO_DAYS if plan == "demo" else 365)
        if n < 1 or n > 3650:
            raise GoldError("تعداد روز بین ۱ تا ۳۶۵۰ باشد.")
        start = tehran_today()
        if stack:
            row = user_row(uid)
            current = _parse_day((row["plan_until"] or "") if row else "")
            was = ((row["plan"] if row else "") or "demo").lower()
            # A demotion is not an extension: «دمو، ۷ روز» on a pro account
            # means seven days of demo from today, not seven days on top of
            # the pro time it is being taken out of.
            if current and current > start and not (plan == "demo"
                                                    and was == "pro"):
                start = current
        stamp = (start + timedelta(days=n)).isoformat()
    conn = db()
    if not user_row(uid):
        raise GoldError("این حساب پیدا نشد.")
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET plan=?, plan_until=? WHERE id=?",
                     (plan, stamp, int(uid)))
        conn.commit()
    return {"plan": plan, "plan_until": stamp}


#: How many days each purchasable plan is. `None` is the lifetime plan.
PURCHASE_DAYS = {"monthly": 30, "yearly": 365, "lifetime": None}


def extend_plan_for_purchase(uid, plan_key):
    """Apply ONE paid purchase to an account and say exactly what it did.

    The returned record is what makes the purchase reversible and the whole
    operation idempotent: `prev_*` is the account before, `new_*` after. A
    billing process that crashed between writing the ledger and marking the
    invoice paid can compare `new_until` with the row and know which side of
    the write it died on.

    Days always land on top of what is left, demo days included — «۲۰ روز
    دمو + ماهانه = ۵۰ روز پرو». An expired account starts from today.
    """
    if plan_key not in PURCHASE_DAYS:
        raise GoldError("پلن ناشناخته است.")
    conn = db()
    with _DB_LOCK:
        row = user_row(uid)
        if not row:
            raise GoldError("این حساب پیدا نشد.")
        prev_plan = ((row["plan"] or "demo").lower())
        prev_until = row["plan_until"] or ""
        if prev_plan == "pro" and not prev_until:
            raise GoldError("این حساب همین حالا عیار پرو دائمی است.")
        days = PURCHASE_DAYS[plan_key]
        if days is None:
            new_until = ""
        else:
            start = tehran_today()
            current = _parse_day(prev_until)
            if current and current > start:
                start = current
            new_until = (start + timedelta(days=days)).isoformat()
        conn.execute("UPDATE gs_user SET plan='pro', plan_until=? WHERE id=?",
                     (new_until, int(uid)))
        conn.commit()
    return {"uid": int(uid), "plan_key": plan_key, "days": days,
            "prev_plan": prev_plan, "prev_until": prev_until,
            "new_plan": "pro", "new_until": new_until,
            "applied_at": now_iso()}


def revoke_plan_purchase(uid, applied, later_purchases=0, back_to_demo=None):
    """Take ONE purchase back out of an account, leaving every other one.

    A dated purchase removes its own days from the CURRENT end date, so a
    month bought after it survives the revoke. A lifetime purchase, or the
    only purchase since a demo, returns the account to what it was before.
    Nothing here ever extends anybody: the worst a bad `applied` can do is
    shorten an account, and the admin is the only caller who can reach it.
    """
    applied = applied or {}
    conn = db()
    with _DB_LOCK:
        row = user_row(uid)
        if not row:
            raise GoldError("این حساب پیدا نشد.")
        plan = (row["plan"] or "demo").lower()
        until = row["plan_until"] or ""
        days = applied.get("days")
        prev_plan = (applied.get("prev_plan") or "demo").lower()
        prev_until = applied.get("prev_until") or ""
        if days is None:
            # Lifetime. Only undone if the account still IS that lifetime.
            if plan == "pro" and not until:
                plan = prev_plan
                until = prev_until
        else:
            current = _parse_day(until)
            if current is not None:
                after = current - timedelta(days=int(days))
                # The purchase DAY in Tehran, like every other day here: the
                # stamp is UTC, and between 00:00 and 03:30 Tehran its first
                # ten characters are still yesterday.
                try:
                    bought = datetime.fromisoformat(
                        str(applied.get("applied_at") or "")).astimezone(TEHRAN_TZ).date()
                except (TypeError, ValueError):
                    bought = _parse_day(str(applied.get("applied_at") or "")[:10])
                before = _parse_day(prev_until)
                # Bought on an account that had ALREADY run out: the days
                # started on the purchase day, so taking them away lands
                # exactly on that day — which `plan_state` still counts as
                # «امروز آخرین روز». The account goes back to the end it
                # really had instead of getting the rest of the day free.
                if (bought and before and before < bought and after <= bought):
                    after = before
                until = after.isoformat()
            # `back_to_demo` is the caller's knowledge that NO purchase is left
            # at all and the account was a demo before the first one — which
            # this record alone cannot see when an earlier purchase was the
            # one that turned the demo into pro and has already been revoked.
            if back_to_demo if back_to_demo is not None else (
                    not later_purchases and prev_plan == "demo"):
                plan = "demo"
        if not until and (plan == "demo" or days is not None):
            # A demo never lasts forever, and a DATED purchase can never have
            # produced a lifetime account.
            until = (tehran_today() - timedelta(days=1)).isoformat()
        conn.execute("UPDATE gs_user SET plan=?, plan_until=? WHERE id=?",
                     (plan, until, int(uid)))
        conn.commit()
    return {"plan": plan, "plan_until": until}


def release_on(key, session=None):
    """Is one «مرکز انتشار» update switched on for THIS process?

    The test site answers yes to everything; a customer build answers from the
    control plane; anything unreadable answers no. Background jobs that reach
    customers must use `update_is_public` instead — the test site says yes to
    everything, and a reminder sent from it lands on a real shop."""
    try:
        return bool(__import__("ayar_releases").feature_state(session).get(key))
    except Exception:
        return False


def admin_update_user(uid, body):
    """Edit the parts of an account that are facts about a person, not secrets."""
    conn = db()
    row = user_row(uid)
    if not row:
        raise GoldError("این حساب پیدا نشد.")
    sets, args = [], []
    if "username" in body:
        name = _clean_username(body.get("username"))
        if _taken(conn, "username", name, uid):
            raise GoldError("این نام کاربری قبلاً گرفته شده.")
        sets.append("username=?"), args.append(name)
    if "email" in body:
        email = clean_email(body.get("email"), required=False)
        if _taken(conn, "email", email, uid):
            raise GoldError("این ایمیل برای حساب دیگری ثبت شده.")
        sets.append("email=?"), args.append(email)
    if "phone" in body:
        phone = clean_phone(body.get("phone"), required=False)
        if _taken(conn, "phone", phone, uid):
            raise GoldError("این شماره برای حساب دیگری ثبت شده.")
        sets.append("phone=?"), args.append(phone)
    if "display" in body:
        sets.append("display=?"), args.append(_s(body.get("display"), 60))
    if "note" in body:
        sets.append("note=?"), args.append(_s(body.get("note"), 300))
    if not sets:
        return {}
    args.append(int(uid))
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET %s WHERE id=?" % ",".join(sets), args)
        conn.commit()
    return {}


def admin_set_password(uid, password):
    """A password the admin typed, for the person who cannot receive a code.

    It is written the same way any other password is — hashed, salted — so
    even here the stored form cannot be read back. What the admin knows is
    what they just typed, and they have to hand it over for it to be useful.
    """
    conn = db()
    if not user_row(uid):
        raise GoldError("این حساب پیدا نشد.")
    salt, hsh, iters = _hash_password(_check_password(password, "رمز تازه"))
    with _DB_LOCK:
        conn.execute("UPDATE gs_user SET salt=?,hash=?,iters=? WHERE id=?",
                     (salt, hsh, iters, int(uid)))
        _bump_token_ver(conn, uid)
        conn.execute("UPDATE gs_otp SET expires=0, relay='' WHERE uid=? "
                     "AND used_at=''", (int(uid),))
        conn.commit()
    return True


def admin_create_user(body):
    """Make an account on someone's behalf, already on the plan they paid for."""
    conn = db()
    username = _clean_username(body.get("username"))
    email = clean_email(body.get("email"), required=False)
    phone = clean_phone(body.get("phone"), required=False)
    password = _check_password(body.get("password"))
    if _taken(conn, "username", username):
        raise GoldError("این نام کاربری قبلاً گرفته شده.")
    if _taken(conn, "email", email):
        raise GoldError("این ایمیل برای حساب دیگری ثبت شده.")
    if _taken(conn, "phone", phone):
        raise GoldError("این شماره برای حساب دیگری ثبت شده.")
    plan = "pro" if str(body.get("plan") or "demo").lower() == "pro" else "demo"
    days = _i(body.get("days"))
    if plan == "pro" and not days:
        until = ""
    else:
        until = (tehran_today()
                 + timedelta(days=days or DEMO_DAYS)).isoformat()
    salt, hsh, iters = _hash_password(password)
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_user(username,salt,hash,iters,display,created_at,"
            "email,phone,plan,plan_until,note,active) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            (username, salt, hsh, iters, _s(body.get("display"), 60),
             now_iso(), email, phone, plan, until, _s(body.get("note"), 300)))
        uid = cur.lastrowid
        conn.commit()
    return uid


# Every table whose rows belong to ONE ledger. Written once and read by both
# the wipe button and account deletion, because it was written twice and they
# drifted the day `gs_melt` arrived: melts outlived the wipe that was supposed
# to remove them and pointed at customers and shelves that no longer existed.
# A table added below and not added here is a leak, so there is one list.
OWNED_TABLES = ("gs_investment_settlement", "gs_investment", "gs_txn_gem",
                "gs_txn", "gs_customer", "gs_bank", "gs_cat", "gs_item",
                "gs_folder", "gs_cheque", "gs_rate", "gs_close", "gs_balance",
                "gs_melt", "gs_meta", "gs_brand")

# Created by gold_ai the first time a shop opens عیار AI, so a ledger may not
# have them yet — but they are the ledger's all the same: a wiped book must not
# keep a «نبض دفتر» about entries it no longer has, nor a conversation quoting
# them.
LAZY_OWNED_TABLES = ("gs_ai_chat", "gs_ai_doc")


def _delete_owned(conn, owner):
    """Every row of one ledger. The caller holds `_DB_LOCK` and commits."""
    for t in OWNED_TABLES:
        conn.execute("DELETE FROM %s WHERE owner=?" % t, (owner,))
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    for t in LAZY_OWNED_TABLES:
        if t in have:
            conn.execute("DELETE FROM %s WHERE owner=?" % t, (owner,))


def delete_user(uid):
    """Remove an account AND the whole private ledger behind it."""
    conn = db()
    uid = int(uid)
    if uid == ADMIN_OWNER:
        raise GoldError("دفتر مدیر حذف‌شدنی نیست.")
    with _DB_LOCK:
        _delete_owned(conn, uid)
        conn.execute("DELETE FROM gs_otp WHERE uid=?", (uid,))
        conn.execute("DELETE FROM gs_meta WHERE owner=? AND key=?",
                     (_SYSTEM_OWNER, _EMAIL_OK_KEY % uid))
        # Everything that is ABOUT the person rather than in their books.
        # Left behind, a deleted account keeps a row in every notification's
        # read/unread tally and a live push endpoint that still buzzes a
        # phone belonging to somebody this system has forgotten.
        conn.execute("DELETE FROM gs_notification_recipient "
                     "WHERE recipient_user_id=?", (uid,))
        conn.execute("DELETE FROM gs_push_sub WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM gs_push_pref WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM gs_user WHERE id=?", (uid,))
        conn.commit()


# ── small helpers ───────────────────────────────────────────────────────────

def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def tehran_today():
    # The shop business day: Asia/Tehran, not the process local date.
    return datetime.now(TEHRAN_TZ).date()


def today():
    return tehran_today().isoformat()


def _f(v, default=0.0):
    """Numbers arrive from a phone keyboard: Persian digits, commas, spaces."""
    if v is None or v == "":
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")
    s = s.translate(trans).replace(",", "").replace("،", "").replace(" ", "")
    s = re.sub(r"[^\d.\-]", "", s)
    if s in ("", "-", ".", "-."):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _i(v, default=0):
    return int(_f(v, default))


def _s(v, limit=200):
    return str(v or "").strip()[:limit]


def _day(v):
    d = _s(v, 10)
    return d if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) else today()


def r2(x):
    return round(float(x or 0) + 0.0, 2)


def rm(x):
    """Money, and money is a WHOLE number of ریال/تومان in this trade.

    Mohsen's rule, and it is a rule about the thing rather than about the
    display: nobody in a bazaar writes half a ریال, so a rate, an اجرت, a
    مالیات and a total that carry two decimals are carrying two digits that
    can only ever disagree with the paper the customer is holding. Rounded
    HERE — where the number is computed and stored — rather than only in the
    formatter, because a stored ۷٬۴۴۹٬۸۹۹٫۲۳ comes back into an input box the
    next time the row is opened and the decimals are typed into the ledger a
    second time.

    Weights keep their decimals (`r3`/`r6`); a gram genuinely has thousandths.

    Half rounds AWAY FROM ZERO. Python's `round` goes to the even neighbour,
    so a سود of ۵۳۰٬۵۱۲٫۵ was stored as ۵۳۰٬۵۱۲ while the form showed
    ۵۳۰٬۵۱۳, and the receipt disagreed with the screen by one ریال. The form
    prints through `money()` — `Math.round(Math.abs(n))` — which is half away
    from zero on both sides of it, so a refund's ۵۳۰٬۵۱۲٫۵− is ۵۳۰٬۵۱۳− there
    too. The rule the customer sees is the rule the row keeps.
    """
    x = float(x or 0)
    n = math.floor(abs(x) + 0.5)
    return float(-n if x < 0 else n) + 0.0


def r3(x):
    return round(float(x or 0) + 0.0, 3)


def r6(x):
    """For a stored cost basis, never for a displayed weight.

    Three decimals is what a shop reads and what a scale shows, and rounding to
    it is right at the edge of the screen. Rounding to it in the MIDDLE is not:
    a melt's profit is the difference between two ~10g numbers and lands in the
    third decimal, so a basis rounded before the subtraction moves the answer
    by a whole unit of the thing being measured. 10g at 740 is 9.86667 grams of
    750, and the melt that follows is judged against all five of those digits.
    """
    return round(float(x or 0) + 0.0, 6)


# ── the arithmetic of the trade ─────────────────────────────────────────────

def to750(weight, purity):
    """Any weight at any purity, expressed as grams of 750 — to THREE decimals.

    This is the ONLY place a purity is allowed to disappear. Every stored
    `gold` delta is already in this unit, so no report ever has to know what
    carat a ten-year-old entry was written at.

    **Three decimals is the unit, not the formatting.** Mohsen's rule: «سیستم
    باید تا سه رقم اعشار را بشناسد و فقط تا همان حد حساب کند». A scale reads
    milligrams and the screen prints milligrams, so a ledger weight that
    carries more than that carries digits nobody can check — and worse, the
    money is computed FROM it: ۱٫۱۱۱ گرم at ۲۰ میلیون must be ۲۲٬۲۲۰٬۰۰۰ and
    not ۲۲٬۲۲۲٬۲۲۲, which is what an unrounded ۱٫۱۱۱۱۱۱ produces while the
    box on screen still says ۱٫۱۱۱. Rounding HERE — the single point every
    purity conversion goes through — is what keeps the printed weight and the
    charged amount the same arithmetic.
    """
    return r3(to750_exact(weight, purity))


def to750_exact(weight, purity):
    """The same conversion, UNROUNDED — for a cost basis and nothing else.

    A pile's `real750`/`cost750` are running totals that get poured, split
    proportionally and melted, and the answer a melt reports is the difference
    between two nearly equal ~10g numbers. Rounding a basis before that
    subtraction moves the answer by a whole milligram — Mohsen's own ۰٫۰۴۴
    becomes ۰٫۰۴۳ — so the basis keeps `r6` and only what a customer is
    CHARGED or CREDITED goes through the three-decimal `to750` above.
    """
    return (_f(weight) * _f(purity, BASE_PURITY)) / BASE_PURITY


def gram18_from_mesghal(mesghal):
    return _f(mesghal) / MESGHAL_TO_GRAM18


def mesghal_from_gram18(gram18):
    return _f(gram18) * MESGHAL_TO_GRAM18


def price_pure_gram(gram18):
    """Toman for one gram of PURE gold, derived from the 18-carat gram."""
    return _f(gram18) / 0.750


def coin_bubble(coin_key, market_price, gram18):
    """How much of a coin's price is NOT the gold inside it.

    The number every dealer watches, and the one nobody's accounting software
    shows them: a coin bought at a fat premium is a bet on the premium, not on
    gold, and it is the part of the position that can evaporate overnight.
    """
    spec = COINS.get(coin_key)
    if not spec:
        raise GoldError("این سکه را نمی‌شناسم.")
    intrinsic = spec["g"] * (spec["purity"] / 1000.0) * price_pure_gram(gram18)
    market = _f(market_price)
    return {
        "coin": coin_key, "fa": spec["fa"],
        "intrinsic": rm(intrinsic),
        "market": rm(market),
        "bubble": rm(market - intrinsic),
        "bubble_pct": r2(((market - intrinsic) / market * 100) if market else 0),
    }


# ── the third book: things owed in kind ─────────────────────────────────────
#
# A customer can owe money, owe weight, and owe THREE SILVER COINS, and none of
# those three settles the others. Coins, currency and silver therefore get
# their own column rather than being flattened into grams: a coin is a coin
# until it is delivered, and pricing it into gold at the moment of the sale
# would silently turn a delivery obligation into a bet on the bubble.

def unit_item(owner, unit):
    """The stock row an «item:N» unit points at.

    A shop does not trade «ربع سکه» in the abstract, it trades ربع ۸۶ and
    ربع ۸۹, and those two do not have the same price. So a coin obligation is
    denominated in a ROW OF THE SHELF, not in a generic coin type — which is
    also what makes a trade move the right pile without anybody picking it
    from a list.
    """
    unit = _s(unit, 24)
    if not unit.startswith("item:"):
        return None
    try:
        iid = int(unit[5:])
    except ValueError:
        return None
    row = db().execute("SELECT * FROM gs_item WHERE id=? AND owner=?",
                       (iid, owner)).fetchone()
    return dict(row) if row else None


def item_cls(owner, item_id):
    """The shelf class of a stock row — «silver», «coin», «gold»… or ''.

    A row picked off the shelf already answers «سکه یا ارز یا نقره؟», and the
    validation reads it here rather than making the form ask the question a
    second time in a box that does not exist for every mode.
    """
    iid = _i(item_id)
    if not iid:
        return ""
    row = db().execute("SELECT cls FROM gs_item WHERE id=? AND owner=?",
                       (iid, owner)).fetchone()
    return _s(row["cls"], 16) if row else ""


def unit_base(owner, unit):
    """The generic type behind a unit: «item:7» → «coin:rob», or itself."""
    row = unit_item(owner, unit) if _s(unit, 24).startswith("item:") else None
    if row:
        return _s(row.get("unit"), 24)
    return _s(unit, 24)


def silver_unit(value=""):
    """Return the canonical silver book for a unit, assay or legacy value.

    Returns '' if empty, legacy bare 'silver', or an unsupported assay.
    Never silently defaults to 999.9 or any guessed assay.
    """
    raw = _s(value, 24).strip()
    if raw in SILVER_UNITS:
        return raw
    if raw.startswith("silver:"):
        raw = raw[7:].strip()
    if not raw or raw == SILVER_UNIT:
        return ""
    try:
        assay = float(raw)
    except (TypeError, ValueError):
        return ""
    if abs(assay - 925.0) <= 0.5:
        return "silver:925"
    if abs(assay - 995.0) <= 0.5:
        return "silver:995"
    if abs(assay - 999.9) <= 1.0 or abs(assay - 999.0) <= 0.5:
        return "silver:999.9"
    return ""


def is_silver_unit(unit):
    return _s(unit, 24) in SILVER_UNITS


def silver_purity(unit):
    unit = silver_unit(unit)
    return SILVER_TYPES.get(unit[7:] if unit else "", 0.0)


def silver_prices(base):
    """Prices per actual gram, rounded exactly like every other money value."""
    base = _f(base)
    return {key: rm(base * purity / 999.9) if base else 0.0
            for key, purity in SILVER_TYPES.items()}


def unit_fa(unit, owner=None):
    """«coin:emami» → «سکه امامی». The label a person reads on a balance."""
    unit = _s(unit, 24)
    if unit.startswith("item:"):
        row = unit_item(owner, unit) if owner is not None else None
        return row["name"] if row else "جنس"
    if unit.startswith("coin:"):
        spec = COINS.get(unit[5:])
        return spec["fa"] if spec else unit[5:]
    if unit.startswith("cur:"):
        code = unit[4:]
        return CURRENCIES.get(code, code)
    if is_silver_unit(unit):
        return "نقره " + unit[7:]
    if unit == SILVER_UNIT:
        return "نقره (قدیمی)"
    return "طلا"


def unit_suffix(unit):
    """What the quantity is counted in — «عدد» for things, «گرم» for metal."""
    return "گرم" if (_s(unit, 24) in ("", SILVER_UNIT)
                      or is_silver_unit(unit)) else "عدد"


def unit_qty(unit, weight=0.0, purity=0.0, count=0.0):
    """How much of `unit` an entry moves, in that unit's own measure.

    Each supported silver assay has its own book, so its quantity is the
    actual scale weight.  The legacy bare unit remains pure-normalised only
    for a row that predates the migration.
    """
    unit = _s(unit, 24)
    if (unit.startswith("coin:") or unit.startswith("cur:")
            or unit.startswith("item:")):
        return r3(_f(count))
    if unit == SILVER_UNIT:
        return r3(_f(weight) * _f(purity, 925) / 1000.0)
    if is_silver_unit(unit):
        return r3(_f(weight))
    return 0.0


def unit_price_of(unit, st, rate_row, owner=None):
    """Today's price for one of `unit`, in the shop's money.

    Falls back through the day's rate stamp, then the settings, then zero —
    and zero is honest: an unpriced holding must read as «I don't know», never
    as «worth nothing», which is the mistake that makes a balance sheet lie.
    """
    unit = _s(unit, 24)
    rate_row = rate_row or {}
    if unit.startswith("item:"):
        # A named variety («ربع ۸۶») is worth what the shop says it is worth.
        # Today's stamp wins over the number typed onto the row months ago —
        # that is what «نرخ امروز» is for — and the row is the fallback.
        row = unit_item(owner, unit) if owner is not None else None
        if not row:
            return 0.0
        if row.get("cls") == "coin":
            # Use the same mapping-aware resolver as the inventory and
            # balance; a stale per-item stamp cannot outlive a remapping.
            return _coin_price(row, rate_row, st)[0]
        stamped = _f((rate_row.get("coins") or {}).get(unit))
        if stamped:
            return stamped
        return (_f(row.get("unit_price"))
                or unit_price_of(_s(row.get("unit"), 24), st, rate_row, owner))
    if unit.startswith("coin:"):
        return _f((rate_row.get("coins") or {}).get(unit[5:]))
    if unit.startswith("cur:"):
        code = unit[4:]
        cur = _f((rate_row.get("currencies") or {}).get(code))
        if not cur and code == "USD":
            cur = _f(rate_row.get("usd"))
        return cur
    if is_silver_unit(unit):
        base = _f(rate_row.get("silver")) or _f((st or {}).get("silver_gram"))
        return silver_prices(base).get(unit[7:], 0.0)
    if unit == SILVER_UNIT:
        return _f(rate_row.get("silver")) or _f((st or {}).get("silver_gram"))
    return _f((st or {}).get("gram18"))


def auto_item(owner, unit):
    """The shelf row a trade in `unit` should move, without anyone picking it.

    «هر معامله‌ی ربع ۸۶ از موجودی ربع ۸۶ کم و زیاد شود» — the whole point of
    entering the coin types once. For a variety the unit IS the row; for a
    generic unit (a currency, silver) the first matching row wins.
    """
    unit = _s(unit, 24)
    if not unit:
        return None
    row = unit_item(owner, unit)
    if row:
        return row["id"]
    row = db().execute(
        "SELECT id FROM gs_item WHERE owner=? AND unit=? AND archived=0 "
        "ORDER BY id LIMIT 1", (owner, unit)).fetchone()
    return row["id"] if row else None


def _melted_label(purity, tag, lab, conditional=0):
    """What a parcel of آبشده is called when nobody named it.

    Everything that TELLS TWO BARS APART goes in the name, because the name is
    what a person reads off the shelf: «آبشده ۷۵۲ • انگ ۲۵ • خواجوی». The عیار
    alone is not an identity — two bars assayed at 752 by two different labs
    are two different objects with two different weights.

    A شرطی bar says so IN ITS NAME, first, before the number — because that
    number is not an assay yet, it is a placeholder, and a row called
    «آبشده ۷۵۰» that is really «unknown» is the one row on this shelf that
    could quietly be believed.
    """
    out = "آبشده %s%s" % ("شرطی " if conditional else "", _q(purity))
    tag, lab = _s(tag, 40), _s(lab, 60)
    if tag:
        out += " • انگ %s" % tag
    if lab:
        out += " • %s" % lab
    return out[:80]


def melted_item(owner, name="", purity=0.0, tag="", lab="", create=True,
                conditional=0, return_created=False, disallow_existing=False):
    """The آبشده pile a parcel belongs to — a NEW one for every parcel taken in.

    «امیر بهم آبشده داده با این وزن و عیار» must not begin with a trip to the
    inventory tab to declare a row first, so the parcel still names its own
    pile. What changed (2026-08-20, on Mohsen's report) is that it no longer
    JOINS one: a bar arriving at 752 from خواجوی used to be poured onto the
    row an earlier 752 bar from another lab had opened, and after that the two
    were one weight nobody could take apart again. A bar on the counter is a
    physical object — its own انگ, its own آزمایشگاه, its own weight — and the
    only thing the two share is a number that happens to match.

    So an empty name opens its OWN pile for every parcel, and never reuses one
    from yesterday. A name typed by hand is different: that is an explicit
    instruction — «این را به آبشدهٔ فلانی اضافه کن» — and finds the existing
    pile off the list, which is a decision rather than an accident.

    `create=False` for metal going OUT, and that is not symmetry for its own
    sake: this row is written and committed BEFORE the entry it belongs to, so
    an outgoing entry that the stock guard then refuses would otherwise leave
    an empty folder standing where the refusal happened. Going out, the pile
    must already exist — matched on عیار plus انگ plus lab, or on عیار alone
    when the entry names neither.
    """
    conn = db()
    purity = _f(purity) or BASE_PURITY
    tag, lab = _s(tag, 40), _s(lab, 60)
    name = _s(name, 80)
    conditional = 1 if conditional else 0
    rows = list(conn.execute(
        "SELECT id, name, cls, purity, tag, lab, conditional FROM gs_item "
        "WHERE owner=? AND archived=0", (owner,)))

    # A name typed by hand is an instruction: that pile, or a new one by that
    # name. One name is one pile — including across classes, because quietly
    # opening a second «آبشده ۹۹۵» beside a row of another kind with the same
    # name is exactly the split `merge_item` exists to repair.
    if name:
        key = _norm_name(name)
        for row in conn.execute(
                "SELECT id, name, cls, purity, tag, lab, conditional FROM gs_item "
                "WHERE owner=?", (owner,)):
            if _norm_name(row["name"]) != key:
                continue
            if disallow_existing:
                raise GoldError("این اسم قبلاً در موجودی ثبت شده؛ اسم دیگری بگذار یا از لیست انتخاب کن.")
            if row["cls"] not in ("melted", "gold"):
                raise GoldError("«%s» توی موجودی هست ولی آبشده/طلا نیست؛ "
                                "یا اسم دیگری بگذار یا همان ردیف را انتخاب کن."
                                % row["name"])
            if create:
                conn.execute("UPDATE gs_item SET archived=0, archive_folder_id=NULL WHERE id=?",
                             (row["id"],))
            return (row["id"], False) if return_created else row["id"]
        if not create:
            raise GoldError("«%s» پیدا نشد — از لیست انتخاب کن." % name)
    elif not create:
        # Metal leaving without a pile chosen: find the one it can only mean.
        # …and a شرطی pile is never «the ۷۵۰ pile»: its number is a
        # placeholder, so it may only be taken from deliberately.
        piles = [r for r in rows if r["cls"] == "melted"
                 and abs(_f(r["purity"]) - purity) < 0.5
                 and int(_key(r, "conditional") or 0) == conditional]
        exact = [r for r in piles
                 if _norm_name(r["tag"] or "") == _norm_name(tag)
                 and _norm_name(r["lab"] or "") == _norm_name(lab)]
        if exact:
            return (exact[0]["id"], False) if return_created else exact[0]["id"]
        # No انگ and no lab on the entry is «the 752 pile», whichever it is —
        # which is how every آبشده sale written before this rule read.
        if piles and not tag and not lab:
            return (piles[0]["id"], False) if return_created else piles[0]["id"]
        raise GoldError("این آبشده توی موجودی‌ات نیست — پوشه‌اش را انتخاب کن.")
    else:
        name = _melted_label(purity, tag, lab, conditional)
        # Two parcels that are alike down to the انگ are still two parcels.
        taken = {_norm_name(r["name"]) for r in rows}
        if _norm_name(name) in taken:
            base, n = name, 2
            while _norm_name(name) in taken:
                name = "%s (%s)" % (base, _q(n))
                n += 1
            name = name[:80]

    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_item(owner,name,cls,code,purity,weight,count,"
            "wage_pct,unit_price,unit,tag,lab,conditional,note,archived,"
            "created_at) VALUES(?,?,'melted','',?,0,0,0,0,'',?,?,?,'',0,?)",
            (owner, name, purity, tag, lab, conditional, now_iso()))
        conn.commit()
    return (cur.lastrowid, True) if return_created else cur.lastrowid


def scrap_item(owner, name="", create=True, return_created=False, disallow_existing=False):
    """The shelf broken gold lands on. The exact opposite of `melted_item`.

    An آبشده bar is an object and gets a row of its own, because two bars that
    share a number are still two bars. Scrap is the reverse: it is mixed, and
    the whole point of pooling it is that everything in it is one weight. A
    shop that opened a folder per bracelet would be asked, at the furnace,
    which of ninety folders went in — and the answer is «all of them», which is
    not a list anybody should have to tick.

    So a name — «شکسته‌های طلافروشی X» — opens or finds its own pile for a shop
    that keeps its scrap in separate boxes, and no name means the one pile.

    What this row is NOT, since 2026-08-28, is a «قوطی ذوب». It used to be
    named that, and Mohsen's objection is exactly right: naming it after the
    furnace says the metal is on its way there, and it is not. Broken gold is
    stock. It may be sold on as it is, and it goes to the furnace only when he
    decides — which is a choice made in the ذوب tab, off ANY shelf, not a fate
    the row was given the day it was bought.

    Unlike a bar's row this one is not perishable: an empty pile is still the
    pile. It is where tomorrow's gold goes.
    """
    conn = db()
    name = _s(name, 80) or SCRAP_POT
    key = _norm_name(name)
    for row in conn.execute("SELECT id, name, cls FROM gs_item WHERE owner=?",
                            (owner,)):
        if _norm_name(row["name"]) != key:
            continue
        if disallow_existing:
            raise GoldError("این اسم قبلاً در موجودی ثبت شده؛ اسم دیگری بگذار یا از لیست انتخاب کن.")
        if row["cls"] != "scrap":
            raise GoldError("«%s» توی موجودی هست ولی طلای شکسته نیست؛ "
                            "اسم دیگری بگذار." % row["name"])
        # A pot that emptied itself out of sight comes straight back: it was
        # hidden by an old rule or by a merge, and it is about to hold gold.
        if create:
            conn.execute("UPDATE gs_item SET archived=0, archive_folder_id=NULL WHERE id=?",
                         (row["id"],))
        return (row["id"], False) if return_created else row["id"]
    if not create:
        raise GoldError("«%s» توی موجودی‌ات نیست." % name)
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_item(owner,name,cls,code,purity,weight,count,"
            "wage_pct,unit_price,unit,tag,lab,note,archived,created_at) "
            "VALUES(?,?,'scrap','',?,0,0,0,0,'','','','',0,?)",
            (owner, name, BASE_PURITY, now_iso()))
        conn.commit()
    return (cur.lastrowid, True) if return_created else cur.lastrowid


# The classes a trade mode puts a brand-new shelf row into. آبشده and شکسته
# are missing on purpose — they have `melted_item`/`scrap_item`, which know how
# to NAME a row rather than merely open one.
_TRADE_CLS = {"item": "gold", "gold": "gold", "coin": "coin",
              "currency": "currency", "silver": "silver"}


def _named_item(owner, name, trade, purity=0.0, unit="", create=True,
                folder_id=None, return_created=False):
    """Find — or open — the shelf row called `name`, for a trade that needs one.

    Since 2026-09-05 a خرید or a فروش may not be written without saying which
    piece moved, and a rule like that is only humane if the piece can be named
    from inside the form. «امیر بهم یک النگو داده» must not begin with a trip
    to the موجودی tab; that was already true of آبشده and it is the same
    lesson, so the same answer: the row opens itself, under the shop's own
    «یک اسم، یک پیله» rule.

    Metal going OUT never opens anything (`create=False`) — you cannot sell a
    piece you have not got, and inventing an empty folder for the attempt
    leaves a name on the shelf standing for nothing.
    """
    conn = db()
    name = _s(name, 80)
    if not name:
        return (None, False) if return_created else None
    cls = _TRADE_CLS.get(trade, "gold")
    key = _norm_name(name)
    for row in conn.execute("SELECT id, name, cls FROM gs_item WHERE owner=?",
                            (owner,)):
        if _norm_name(row["name"]) != key:
            continue
        if row["cls"] != cls:
            raise GoldError("«%s» توی موجودی هست ولی از این جنس نیست؛ "
                            "اسم دیگری بگذار." % row["name"])
        if create:
            conn.execute("UPDATE gs_item SET archived=0, archive_folder_id=NULL WHERE id=?",
                         (row["id"],))
        return (row["id"], False) if return_created else row["id"]
    if not create:
        raise GoldError("«%s» توی موجودی‌ات نیست." % name)
    # Only a کار ساخته is filed, and only into a folder this shop owns. The
    # folder is a LABEL: it never becomes the piece, and the piece stays its
    # own independent row with its own weight and its own history.
    folder_id = _folder_owned(owner, folder_id, "active", "gold") if cls == "gold" else None
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_item(owner,name,cls,code,purity,weight,count,"
            "wage_pct,unit_price,unit,tag,lab,note,folder_id,archived,"
            "created_at) VALUES(?,?,?,'',?,0,0,0,0,?,'','','',?,0,?)",
            (owner, name, cls, _f(purity, BASE_PURITY) or BASE_PURITY,
             _s(unit, 24) if cls in ("currency", "silver") else "",
             folder_id, now_iso()))
        conn.commit()
    return (cur.lastrowid, True) if return_created else cur.lastrowid


def invoice(weight, purity, rate, wage_kind="pct", wage_val=0.0,
            profit_pct=0.0, vat_pct=0.0, count=0, unit_price=0.0,
            disc_pct=0.0, disc_amt=0.0, wage_weight=None, base=None):
    """The one true breakdown of a sale, and the shape every screen displays.

    Order matters and is not a matter of taste — it is Iranian tax law since
    ۱۴۰۲: VAT is charged on the WORK (اجرت plus سود), never on the gold itself,
    because the metal is not being consumed, only reshaped. Software that taxes
    the whole invoice overcharges the customer by roughly the VAT rate times
    the gold value, which on a ten-gram ring is real money.

    **اجرت is not always a percentage.** Silver is the plain case Mohsen names:
    a two-gram piece at ۵۰۰ the gram is ۱٬۰۰۰ of metal and ۱٬۵۰۰ of اجرت, and
    ۱٬۵۰۰ is not a percentage of anything — it is what the work cost. So
    `wage_kind` is `pct` | `fixed` (a flat amount) | `gram` (an amount per
    gram), and `wage_weight` says which grams the per-gram one counts: for
    silver the priced quantity is grams of PURE metal while the اجرت is charged
    on the piece the customer is holding.

    **تخفیف comes off the اجرت side, never off the metal.** `disc_pct` is
    percentage POINTS — «اجرت ۵٪ بود، ۱٪ تخفیف دادم» is a discount of one
    percent of the gold value, which is exactly the difference between a 5%
    and a 4% اجرت — and `disc_amt` is a flat amount. Together they are capped
    at اجرت+سود — the WORK — so a mistyped discount can never sell the gold
    itself for less than it is worth; a shopkeeper who really means to do that
    types the final total, which still wins over everything here.

    **`base` is «مبلغ کل»: the metal money, said in money.** A weight is three
    decimals because a scale reads milligrams, so ۵٬۰۰۰٬۰۰۰ at مظنه
    ۱۰۲٬۰۰۰٬۰۰۰ is ۰٫۲۱۲ گرم — and ۰٫۲۱۲ گرم back at that rate is ۴٬۹۹۱٬۹۲۰.
    When the price was said as an amount, THAT amount is the price and the
    weight beside it is a statement of what it buys, never a second source to
    multiply back out. This is the same rule `metalBase` applies in the form,
    said in the one place the invoice is costed.
    """
    weight, purity, rate = _f(weight), _f(purity, BASE_PURITY), _f(rate)
    count, unit_price = _f(count), _f(unit_price)

    # Counted goods (coins, stones) have a price, not a weight-times-rate.
    if base:
        gold_value = _f(base)
    elif count and unit_price:
        gold_value = count * unit_price
    else:
        gold_value = to750(weight, purity) * rate

    wage_basis = weight if wage_weight is None else _f(wage_weight)
    if wage_kind == "gram":
        wage = wage_basis * _f(wage_val)
    elif wage_kind == "fixed":
        wage = _f(wage_val)
    else:
        wage = gold_value * _f(wage_val) / 100.0

    profit_gross = (gold_value + wage) * _f(profit_pct) / 100.0
    # تخفیف comes off the WORK — اجرت first, then سود — and stops there. The
    # metal is the floor, which is the whole reason the discount is a box of
    # its own instead of «just type a smaller total»: a slip of the thumb can
    # give away the اجرت and can never give away the gold.
    work = wage + profit_gross
    discount = max(0.0, gold_value * _f(disc_pct) / 100.0 + _f(disc_amt))
    if discount > work:
        discount = work
    off_wage = min(discount, wage)
    wage_net = wage - off_wage
    profit = profit_gross - (discount - off_wage)
    # …and مالیات is charged on what is actually charged. Taxing the اجرت that
    # was given away would hand the customer a discount and then bill them for
    # part of it.
    vat = (wage_net + profit) * _f(vat_pct) / 100.0
    total = gold_value + wage_net + profit + vat
    return {
        "gold_value": rm(gold_value), "wage": rm(wage_net),
        "wage_gross": rm(wage), "profit_gross": rm(profit_gross),
        "discount": rm(discount), "profit": rm(profit),
        "vat": rm(vat), "total": rm(total), "w750": r3(to750(weight, purity)),
    }


# ── settings ────────────────────────────────────────────────────────────────
#
# From here down, EVERY function takes `owner` as its first argument and every
# statement is scoped by it. `owner` is never read from the request body — the
# router derives it from the session — so there is no shape of API call that
# can reach another user's ledger.

def settings(owner):
    conn = db()
    out = dict(DEFAULT_SETTINGS)
    for row in conn.execute("SELECT key, value FROM gs_meta WHERE owner=?",
                            (owner,)):
        try:
            out[row["key"]] = json.loads(row["value"])
        except (ValueError, TypeError):
            out[row["key"]] = row["value"]
    return out


def save_settings(owner, patch):
    conn = db()
    with _DB_LOCK:
        for k, v in (patch or {}).items():
            if k not in DEFAULT_SETTINGS:
                continue
            conn.execute(
                "INSERT INTO gs_meta(owner,key,value) VALUES(?,?,?) "
                "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
                (owner, k, json.dumps(v, ensure_ascii=False)))
        conn.commit()
    return settings(owner)


def brand(owner):
    row = db().execute("SELECT digest,updated_at FROM gs_brand WHERE owner=?", (owner,)).fetchone()
    return {"has_logo": bool(row), "logo_version": (row["digest"] if row else ""),
            "logo_url": ("/api/gold/brand-logo?v=" + row["digest"]) if row else ""}


def brand_logo(owner):
    row = db().execute("SELECT logo_png FROM gs_brand WHERE owner=?", (owner,)).fetchone()
    return bytes(row["logo_png"]) if row else None


def save_brand_logo(owner, body):
    raw = str((body or {}).get("data") or "")
    if raw.startswith("data:"):
        raw = raw.split(",", 1)[-1]
    try: blob = base64.b64decode(raw, validate=True)
    except Exception: raise GoldError("فایل لوگو معتبر نیست.")
    if not blob: raise GoldError("فایل لوگو معتبر نیست.")
    if len(blob) > 10 * 1024 * 1024: raise GoldError("حجم فایل ارسالی بیش از حد مجاز است.")
    try:
        from PIL import Image, ImageOps
        import io
        im = Image.open(io.BytesIO(blob)); im.verify()
        im = Image.open(io.BytesIO(blob))
        if im.width * im.height > 30_000_000: raise ValueError("large")
        im = ImageOps.exif_transpose(im).convert("RGBA")
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
        target_dim = 512
        final_w, final_h = im.width, im.height
        while True:
            cur = im.copy()
            cur.thumbnail((target_dim, target_dim), resample)
            out = io.BytesIO()
            cur.save(out, "PNG", optimize=True)
            png = out.getvalue()
            final_w, final_h = cur.width, cur.height
            if len(png) <= 180 * 1024 or target_dim <= 160:
                break
            target_dim = max(160, int(target_dim * 0.8))
    except Exception: raise GoldError("تصویر لوگو معتبر نیست.")
    digest = hashlib.sha256(png).hexdigest()[:16]
    with _DB_LOCK:
        db().execute("INSERT INTO gs_brand(owner,logo_png,width,height,digest,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET logo_png=excluded.logo_png,width=excluded.width,height=excluded.height,digest=excluded.digest,updated_at=excluded.updated_at", (owner, png, final_w, final_h, digest, now_iso()))
        db().commit()
    return brand(owner)



def delete_brand_logo(owner):
    with _DB_LOCK:
        db().execute("DELETE FROM gs_brand WHERE owner=?", (owner,)); db().commit()
    return brand(owner)


# ── the day's rate ──────────────────────────────────────────────────────────

def _online_rate_enabled():
    """Production defaults online; isolated/offline installs can opt out."""
    return str(os.environ.get("GOLD_RATE_ONLINE", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _parse_tgju_prices(page):
    """Return TGJU market slugs and prices from its public market table.

    The `data-title` attribute contains literal HTML (and therefore `>`), so a
    usual ``<tr[^>]+>`` expression cuts the tag before reaching `data-price`.
    This small quote-aware tag scanner is deliberately tested with that exact
    shape; it is the difference between a parser that works in a shell sample
    and one that survives the real page.
    """
    if isinstance(page, bytes):
        page = page.decode("utf-8", "replace")
    rows = {}
    tag_re = re.compile(r"<tr\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.I | re.S)
    attr_re = re.compile(r"([\w:-]+)\s*=\s*([\"'])(.*?)\2", re.S)
    for match in tag_re.finditer(page or ""):
        attrs = {name.lower(): html.unescape(value)
                 for name, _quote, value in attr_re.findall(match.group(0))}
        slug = attrs.get("data-market-row") or attrs.get("data-market-nameslug")
        price = _f(attrs.get("data-price"))
        if slug and price:
            rows[slug] = price

    # TGJU also publishes summary widgets.  They are a useful fallback while
    # the site is rolling out a table markup change, but never override the
    # more explicit `data-price` table value.
    for slug in set(TGJU_MARKETS.values()):
        if slug in rows:
            continue
        hit = re.search(
            r"data-market-row\s*=\s*([\"'])" + re.escape(slug) +
            r"\1[\s\S]{0,1200}?summary-widget-price[^>]*>\s*([0-9,.]+)",
            page or "", re.I)
        if hit and _f(hit.group(2)):
            rows[slug] = _f(hit.group(2))
    return rows


def _validate_tgju_prices(rows):
    """Reject a valid-looking error/interstitial before it reaches invoices."""
    gram = _f(rows.get("geram18"))
    mesghal = _f(rows.get("mesghal"))
    dollar = _f(rows.get("price_dollar_rl"))
    if not (100_000 <= gram <= 10_000_000_000):
        raise ValueError("نرخ گرم ۱۸ عیار در پاسخ معتبر نبود")
    if not (100_000 <= mesghal <= 50_000_000_000):
        raise ValueError("نرخ مثقال در پاسخ معتبر نبود")
    if not (100 <= dollar <= 1_000_000_000):
        raise ValueError("نرخ دلار در پاسخ معتبر نبود")
    ratio = mesghal / gram
    if abs(ratio - MESGHAL_TO_GRAM18) / MESGHAL_TO_GRAM18 > 0.035:
        raise ValueError("نسبت مثقال و گرم در پاسخ معتبر نبود")
    # The three core markets above are mandatory. Optional rows are range
    # checked one by one and simply omitted if TGJU temporarily hides them;
    # refresh_online_rate preserves yesterday's value for that commodity.
    clean = {}
    coin_slugs = {"sekee", "sekeb", "nim", "rob", "gerami"}
    currency_slugs = {slug for name, slug in TGJU_MARKETS.items()
                      if name.startswith("cur:")}
    for key, value in rows.items():
        value = _f(value)
        if not value:
            continue
        if key == "ons" and not (100 <= value <= 1_000_000):
            continue
        if key in currency_slugs and not (1 <= value <= 1_000_000_000):
            continue
        if key in coin_slugs and not (1_000_000 <= value <= 100_000_000_000):
            continue
        if key == "silver_999" and not (1_000 <= value <= 1_000_000_000):
            continue
        if (key not in currency_slugs | coin_slugs | {"ons", "silver_999"}
                and not (1 <= value <= 100_000_000_000)):
            continue
        clean[key] = value
    return clean


def _fetch_chartix_abshode():
    """Fetch live Mazaneh (ABSHODETABLO) from Chartix and calculate gram 18K.
    Returns (mesghal_rial, gram18_rial) or (None, None) on failure.
    """
    timeout = max(2, min(10, _i(os.environ.get("GOLD_RATE_TIMEOUT", 4)) or 4))
    req = urllib.request.Request(CHARTIX_API_URL, headers={
        "User-Agent": "Mozilla/5.0 (compatible; AyarRateMonitor/1.0)",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.getcode() == 200:
                raw = resp.read(2_000_000).decode("utf-8")
                data = json.loads(raw)
                price_toman = _f(data.get("price"))
                if 1_000_000 <= price_toman <= 1_000_000_000:
                    mesghal_rial = price_toman * 10.0
                    gram18_rial = gram18_from_mesghal(mesghal_rial)
                    return mesghal_rial, gram18_rial
    except Exception:
        pass
    return None, None


def _fetch_chartix_silver():
    """Fetch Chartix SILVER_GRAM_IRT and return the 999.9 gram price in Rial."""
    timeout = max(2, min(10, _i(os.environ.get("GOLD_RATE_TIMEOUT", 4)) or 4))
    req = urllib.request.Request(CHARTIX_SILVER_API_URL, headers={
        "User-Agent": "Mozilla/5.0 (compatible; AyarRateMonitor/1.0)",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.getcode() == 200:
                data = json.loads(resp.read(500_000).decode("utf-8"))
                price_toman = _f(data.get("price"))
                if 1_000 <= price_toman <= 1_000_000_000:
                    return rm(price_toman * 10.0)
    except Exception:
        pass
    return None


def _get_chartix_history():
    """The market's own last hundred days, for the چارت on «تحلیل».

    Two things this must never do, both learned the hard way elsewhere in this
    file. It must not reach the network when the install has said it is
    offline — `GOLD_RATE_ONLINE=0` means no outbound rate call, and every
    isolated test runs that way. And a provider that is DOWN must cost one
    request, not one per reader: `state()` calls this, `state()` is built on
    almost every tap, and without a negative cache a dead chartix.ir would put
    the full timeout on every single one of them.
    """
    if not _online_rate_enabled():
        return list(_CHARTIX_HISTORY_CACHE.get("data") or [])
    now = time.monotonic()
    with _CHARTIX_HISTORY_LOCK:
        if _CHARTIX_HISTORY_CACHE["data"] and now - _CHARTIX_HISTORY_CACHE["at"] < 3600:
            return list(_CHARTIX_HISTORY_CACHE["data"])
        if now - _CHARTIX_HISTORY_CACHE.get("failed_at", 0) < _CHARTIX_RETRY_AFTER:
            return list(_CHARTIX_HISTORY_CACHE.get("data") or [])
        try:
            req = urllib.request.Request(CHARTIX_HISTORY_URL, headers={
                "User-Agent": "Mozilla/5.0 (compatible; AyarRateMonitor/1.0)",
                "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.getcode() == 200:
                    raw = resp.read(2_000_000).decode("utf-8")
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        items = []
                        for row in parsed:
                            ts = _i(row.get("time"))
                            close = _f(row.get("close"))
                            if ts and close > 0:
                                d_str = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
                                items.append({"day": d_str, "close_toman": close})
                        if items:
                            _CHARTIX_HISTORY_CACHE["data"] = items
                            _CHARTIX_HISTORY_CACHE["at"] = now
                            _CHARTIX_HISTORY_CACHE["failed_at"] = 0.0
                            return list(items)
        except Exception:
            pass
        # Reached only when the fetch produced nothing usable.
        _CHARTIX_HISTORY_CACHE["failed_at"] = time.monotonic()
        return list(_CHARTIX_HISTORY_CACHE.get("data") or [])


def _fetch_tgju_quote():
    timeout = max(2, min(20, _i(os.environ.get("GOLD_RATE_TIMEOUT", 4)) or 4))
    ch_mesghal, ch_gram = None, None
    try:
        ch_mesghal, ch_gram = _fetch_chartix_abshode()
    except Exception:
        pass
    try:
        ch_silver = _fetch_chartix_silver()
    except Exception:
        ch_silver = None
    # TGJU's front page sits behind a CDN. A unique half-minute query plus
    # explicit no-cache headers prevents a successful poll from repeatedly
    # receiving an old edge copy while the market has already moved.
    fetch_url = TGJU_URL + "?_ayar=" + str(int(time.time() // 30))
    request = urllib.request.Request(fetch_url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; AyarRateMonitor/1.0)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.5",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    })
    rows = {}
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.getcode() != 200:
                raise ValueError("پاسخ نامعتبر از TGJU")
            page = response.read(6_000_001)
        if len(page) > 6_000_000:
            raise ValueError("پاسخ TGJU بیش از حد بزرگ بود")
        rows = _validate_tgju_prices(_parse_tgju_prices(page))
    except Exception:
        # Chartix publishes both mandatory domestic gold rows and the silver
        # base through its JSON API.  A TGJU outage may hide optional currency
        # and coin quotes, but it must not block a valid Chartix silver update.
        if not (ch_mesghal and ch_gram):
            raise
    values = {name: rows[slug] for name, slug in TGJU_MARKETS.items()
              if rows.get(slug)}
    # The silver contract is tied to this exact Chartix symbol.  TGJU remains
    # only a stale-safe fallback when Chartix temporarily has no valid quote.
    if ch_silver:
        values["silver"] = ch_silver
    if not values.get("gram18") or not values.get("mesghal"):
        raise ValueError("نرخ پایهٔ طلا در پاسخ معتبر نبود")
    # Lower case, like every other place that writes or reads this field. The
    # capitalised spelling that used to be here was not a source any reader
    # recognised: `save_rate` quietly coerced it back, and `_rate_status`
    # would have labelled a perfectly live quote «دستی».
    source = "tgju"
    source_url = TGJU_URL
    if ch_mesghal and ch_gram:
        values["mesghal"] = ch_mesghal
        values["gram18"] = ch_gram
        source = "chartix"
        source_url = CHARTIX_URL
    return {
        "values": values,
        "fetched_at": now_iso(),
        "source": source,
        "source_url": source_url,
        "unit": "ریال",
        "missing": [name for name, slug in TGJU_MARKETS.items()
                    if not values.get(name)],
        "stale": False,
    }


def _get_tgju_quote(force=False):
    """One external fetch serves all ledgers; stale-good beats fresh-zero."""
    ttl = max(30, min(300, _i(os.environ.get("GOLD_RATE_TTL", 60)) or 60))
    now = time.monotonic()
    cached = _TGJU_CACHE.get("quote")
    # Negative-cache a brief outage too. Without this, twenty ledgers opened
    # while TGJU is down become twenty simultaneous nine-second requests.
    if (not force and _TGJU_CACHE.get("error") and
            now - _TGJU_CACHE.get("failed_at", 0) < 30):
        if cached:
            stale = dict(cached)
            stale.update(stale=True, error="دریافت تازه ممکن نشد؛ آخرین نرخ حفظ شد")
            return stale
        raise ValueError("TGJU موقتاً در دسترس نیست")
    if cached and not force and now - _TGJU_CACHE.get("at", 0) < ttl:
        return dict(cached)
    with _TGJU_LOCK:
        now = time.monotonic()
        cached = _TGJU_CACHE.get("quote")
        if (not force and _TGJU_CACHE.get("error") and
                now - _TGJU_CACHE.get("failed_at", 0) < 30):
            if cached:
                stale = dict(cached)
                stale.update(stale=True,
                             error="دریافت تازه ممکن نشد؛ آخرین نرخ حفظ شد")
                return stale
            raise ValueError("TGJU موقتاً در دسترس نیست")
        if cached and not force and now - _TGJU_CACHE.get("at", 0) < ttl:
            return dict(cached)
        try:
            quote = _fetch_tgju_quote()
            _TGJU_CACHE.update(at=now, failed_at=0.0, quote=quote, error="")
            return dict(quote)
        except Exception as exc:
            _TGJU_CACHE.update(error=str(exc)[:180], failed_at=now)
            # A short outage must never replace a sound number with zero. A
            # cached quote can be displayed for six hours, visibly marked old.
            if cached and now - _TGJU_CACHE.get("at", 0) < 6 * 3600:
                stale = dict(cached)
                stale.update(stale=True, error="دریافت تازه ممکن نشد؛ آخرین نرخ حفظ شد")
                return stale
            raise ValueError("پاسخ تازه‌ای از TGJU دریافت نشد") from exc


def _coin_market_for_name(name):
    """Map only standard contemporary coins; never guess historical issues."""
    name = _norm_name(name)
    if "تاریخ پایین" in name or "قدیم" in name:
        return ""
    if "امامی" in name:
        return "coin:emami"
    if "بهار" in name and "آزادی" in name:
        return "coin:bahar"
    has_year = bool(re.search(r"[0-9۰-۹]{2,4}", name))
    modern_year = "۸۶" in name or "86" in name
    if "نیم" in name and (not has_year or modern_year):
        return "coin:nim"
    if "ربع" in name and (not has_year or modern_year):
        return "coin:rob"
    if "گرمی" in name and not has_year:
        return "coin:gerami"
    return ""


def _coin_price(item, rate_row, st):
    """The one valuation rule for every coin surface.

    Legacy NULL is deliberately intrinsic until a person reviews it; no name
    guessing happens here.  This also prevents an old per-item TGJU stamp from
    surviving a mapping change.
    """
    market = _key(item, "coin_market", None)
    coins = rate_row.get("coins") or {}
    if market in COINS:
        price = _f(coins.get(market) or coins.get("coin:" + market))
        if price:
            return price, "tgju", COINS[market]["fa"], False
    gram = _f(rate_row.get("gram18") or st.get("gram18"))
    intrinsic = to750(_f(_key(item, "weight")), _f(_key(item, "purity"))) * gram
    if intrinsic:
        return intrinsic, "intrinsic", "", market is None
    manual = _f(_key(item, "unit_price"))
    return manual, "manual", "", market is None


def _rate_status(owner, attempt=None):
    row = rate_row_for(owner, today())
    source = row.get("source") or "legacy"
    source_at = row.get("source_at") or ""
    is_online = source in ("tgju", "chartix")
    source_label = "چارتیس" if source == "chartix" else ("TGJU" if source == "tgju" else "دستی")
    out = {
        "enabled": _online_rate_enabled(),
        "ok": is_online,
        "source": source_label,
        "source_at": source_at,
        "source_url": row.get("source_url") or "",
        "stale": False,
        "error": "",
        "currency": settings(owner).get("currency") or "ریال",
    }
    if source_at:
        try:
            age = (datetime.now(timezone.utc) -
                   datetime.fromisoformat(source_at).astimezone(timezone.utc)).total_seconds()
            out["stale"] = age > 10 * 60
            out["age_seconds"] = max(0, int(age))
        except (TypeError, ValueError):
            out["stale"] = True
    if attempt:
        out.update({k: v for k, v in attempt.items()
                    if k in ("stale", "error", "missing", "fetched")})
    return out


def _store_online_rate(owner, quote):
    """Apply one already-fetched quote while the caller owns `_DB_LOCK`."""
    values = quote["values"]
    current = rate_row_for(owner, today())
    todays = next((r for r in rates(owner, 2) if r["day"] == today()), {})
    # TGJU's domestic rows are Rial. Ounce is a global USD quote and must
    # not be divided; all other rows follow the ledger's chosen unit.
    unit = settings(owner).get("currency") or "ریال"
    factor = 0.1 if unit == "تومان" else 1.0
    domestic = lambda value: rm(_f(value) * factor)
    if (todays.get("source") in ("tgju", "chartix") and
            todays.get("source_at") == quote.get("fetched_at") and
            abs(_f(todays.get("gram18")) - domestic(values["gram18"])) < 0.5):
        return _rate_status(owner, {
            "stale": bool(quote.get("stale")),
            "error": quote.get("error", ""),
            "missing": quote.get("missing", []), "fetched": False})

    coins = dict(current.get("coins") or {})
    for code in COINS:
        market = "coin:" + code
        if values.get(market):
            coins[code] = domestic(values[market])
    for item in db().execute(
            "SELECT id,coin_market FROM gs_item WHERE owner=? AND cls='coin'",
            (owner,)):
        market = _key(item, "coin_market", "")
        if market in COINS and values.get("coin:" + market):
            coins["item:%d" % item["id"]] = domestic(values["coin:" + market])
    currencies = dict(current.get("currencies") or {})
    for code in CURRENCIES:
        market = "cur:" + code
        if values.get(market):
            currencies[code] = domestic(values[market])

    body = {
        "day": today(),
        "gram18": domestic(values["gram18"]),
        "mesghal": domestic(values["mesghal"]),
        # The ounce is quoted in DOLLARS and genuinely has cents;
        # it is the one price on this page that is not ریال.
        "ounce": r2(values.get("ounce") or current.get("ounce") or 0),
        "usd": currencies.get("USD", 0),
        "silver": (domestic(values["silver"]) if values.get("silver")
                   else _f(current.get("silver"))),
        "coins": coins, "currencies": currencies,
    }
    rate_source = quote.get("source") or "tgju"
    if rate_source not in ("tgju", "chartix"):
        rate_source = "tgju"
    rate_url = quote.get("source_url") or (CHARTIX_URL if rate_source == "chartix" else TGJU_URL)
    save_rate(owner, body, source=rate_source,
              source_at=quote.get("fetched_at") or now_iso(),
              source_url=rate_url)
    return _rate_status(owner, {
        "stale": bool(quote.get("stale")),
        "error": quote.get("error", ""),
        "missing": quote.get("missing", []), "fetched": True})


def refresh_online_rate(owner, force=False):
    """Fetch, convert and atomically stamp today's complete market snapshot."""
    if not _online_rate_enabled():
        with _DB_LOCK:
            return _rate_status(owner, {"error": "دریافت آنلاین غیرفعال است"})
    try:
        # Never hold the ledger lock over the external request. The TGJU cache
        # has its own lock, and a provider timeout must not freeze the books.
        quote = _get_tgju_quote(bool(force))
        with _DB_LOCK:
            return _store_online_rate(owner, quote)
    except (ValueError, urllib.error.URLError, TimeoutError):
        # The ledger remains fully usable at the last valid snapshot. Keep the
        # network/library detail server-side and show a stable Persian reason.
        with _DB_LOCK:
            return _rate_status(owner, {
                "error": "ارتباط با شبکه برقرار نشد؛ آخرین نرخ معتبر حفظ شد",
                "stale": True, "fetched": False})


def request_online_rate(owner, body):
    """Interactive refresh reports an outage; background refresh stays quiet."""
    forced = bool((body or {}).get("force"))
    result = refresh_online_rate(owner, forced)
    if forced and result.get("error"):
        raise GoldError(result["error"])
    return {"online_rate": result}


def save_rate(owner, body, source="manual", source_at="", source_url=""):
    """Stamp today's price once; every invoice after it freezes its own copy.

    An invoice that recalculates itself from «the current rate» is a bug with a
    delay fuse — last month's sale silently changes value when gold moves, and
    the customer's statement stops matching the paper they were handed. So the
    rate is stamped onto the row at write time and never read again.
    """
    conn = db()
    day = _day(body.get("day") or today())
    mesghal = _f(body.get("mesghal"))
    gram18 = _f(body.get("gram18"))
    if mesghal and not gram18:
        gram18 = gram18_from_mesghal(mesghal)
    elif gram18 and not mesghal:
        mesghal = mesghal_from_gram18(gram18)
    # The shop quotes ITS OWN coins — «ربع ۸۶», «ربع تاریخ پایین» — so the key
    # is that row («item:7»). The five old names are still accepted so a stamp
    # written by an older build keeps reading back.
    own = {"item:%d" % r["id"] for r in conn.execute(
        "SELECT id FROM gs_item WHERE owner=? AND cls='coin'", (owner,))}
    coins = {k: _f(v) for k, v in (body.get("coins") or {}).items()
             if (k in COINS or k in own) and _f(v)}
    curs = {k: _f(v) for k, v in (body.get("currencies") or {}).items()
             if k in CURRENCIES}
    if _f(body.get("usd")) and not curs.get("USD"):
        curs["USD"] = _f(body.get("usd"))
    # ``silver`` is the Chartix 999.9 base.  The other two prices are always
    # derived, never entered independently, so they cannot drift apart.
    silver = rm(_f(body.get("silver")))
    with _DB_LOCK:
        source = source if source in ("manual", "tgju", "chartix") else "manual"
        conn.execute(
            "INSERT INTO gs_rate(owner,day,mesghal,gram18,ounce,usd,coins,"
            "currencies,silver,source,source_at,source_url,saved_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(owner,day) DO UPDATE SET "
            "mesghal=excluded.mesghal, gram18=excluded.gram18, "
            "ounce=excluded.ounce, usd=excluded.usd, coins=excluded.coins, "
            "currencies=excluded.currencies, silver=excluded.silver, "
            "source=excluded.source, source_at=excluded.source_at, "
            "source_url=excluded.source_url, "
            "saved_at=excluded.saved_at",
            (owner, day, rm(mesghal), rm(gram18), _f(body.get("ounce")),
             _f(body.get("usd")) or curs.get("USD", 0),
             json.dumps(coins, ensure_ascii=False),
             json.dumps(curs, ensure_ascii=False), silver, source,
             _s(source_at, 80), _s(source_url, 300), now_iso()))
        conn.commit()
    # The live settings mirror the newest stamp so a form opens pre-filled.
    if day == today():
        patch = {"gram18": rm(gram18), "mesghal": rm(mesghal)}
        if silver:
            patch["silver_gram"] = rm(silver)
        save_settings(owner, patch)
    return rates(owner, 30)


def rates(owner, limit=30):
    conn = db()
    # The module deliberately owns one SQLite connection.  Two simultaneous
    # state requests used to iterate this cursor on that shared connection at
    # the same time and, rarely, sqlite3 returned either ``bad parameter or
    # other API misuse`` or a Row whose tuple/description no longer matched.
    # Keep the complete cursor lifetime under the same lock used by writes;
    # locking only ``execute`` would still release it while rows are consumed.
    with _DB_LOCK:
        out = []
        for row in conn.execute(
                "SELECT * FROM gs_rate WHERE owner=? ORDER BY day DESC LIMIT ?",
                (owner, limit)):
            d = dict(row)
            for key in ("coins", "currencies"):
                try:
                    d[key] = json.loads(d.get(key) or "{}")
                except ValueError:
                    d[key] = {}
            d["silver_rates"] = silver_prices(d.get("silver"))
            d["silver_source_url"] = CHARTIX_SILVER_URL
            out.append(d)
        return out


def market_rates(owner, limit=60):
    """Rates series for charts and analysis, complementing ledger rates with Chartix daily history."""
    out = list(rates(owner, limit))
    try:
        ch_hist = _get_chartix_history()
        if ch_hist:
            existing_days = {r["day"] for r in out}
            unit = (settings(owner).get("currency") or "ریال")
            for item in reversed(ch_hist):
                d_day = item["day"]
                if d_day not in existing_days and d_day <= today():
                    close_toman = item["close_toman"]
                    if unit == "تومان":
                        m_val = rm(close_toman)
                        g_val = rm(close_toman / MESGHAL_TO_GRAM18)
                    else:
                        m_val = rm(close_toman * 10.0)
                        g_val = rm((close_toman * 10.0) / MESGHAL_TO_GRAM18)
                    out.append({
                        "id": 0,
                        "owner": owner,
                        "day": d_day,
                        "mesghal": m_val,
                        "gram18": g_val,
                        "ounce": 0.0,
                        "usd": 0.0,
                        "coins": {},
                        "currencies": {},
                        "silver": 0.0,
                        "source": "chartix",
                        "source_at": d_day + "T00:00:00+00:00",
                        "source_url": CHARTIX_URL,
                        "saved_at": d_day + "T00:00:00+00:00",
                    })
            out.sort(key=lambda r: r["day"], reverse=True)
            out = out[:limit]
    except Exception:
        pass
    return out


def rate_row_for(owner, day=None):
    """The whole rate stamp in force on a day, not just the gold gram.

    The balance sheet prices coins, dollars and silver too, and every one of
    them has to come from the SAME morning as the gram — a sheet that mixes
    today's gold with last week's dollar is not a sheet, it is a mood.
    """
    day = _day(day or today())
    for row in rates(owner, 400):
        if row["day"] <= day:
            return row
    return {}


def rate_for(owner, day):
    """The rate in force on a day: that day's stamp, else the newest before it."""
    conn = db()
    row = conn.execute(
        "SELECT gram18 FROM gs_rate WHERE owner=? AND day<=? AND gram18>0 "
        "ORDER BY day DESC LIMIT 1", (owner, _day(day))).fetchone()
    if row:
        return float(row["gram18"])
    return float(settings(owner).get("gram18") or 0)


# ── customers ───────────────────────────────────────────────────────────────

def save_customer(owner, body):
    conn = db()
    cid = _i(body.get("id"))
    name = _s(body.get("name"), 80)
    if not name:
        raise GoldError("اسم مشتری را بنویس.")
    kind = _s(body.get("kind"), 20) or "مشتری"
    if kind not in CUSTOMER_KINDS:
        kind = "مشتری"
    prev = None
    if cid:
        prev = conn.execute("SELECT * FROM gs_customer WHERE id=? AND owner=?",
                            (cid, owner)).fetchone()
        if not prev:
            raise GoldError("این مشتری پیدا نشد.")
    # Absent means «this form never asked», exactly like `open_units` below:
    # a save that carries only a name or a phone must not read silence as
    # «he owes nothing» and zero an opening balance the shopkeeper typed.
    open_money = (_f(body.get("open_money")) if "open_money" in body
                  else _f(prev["open_money"]) if prev else 0.0)
    open_gold = (_f(body.get("open_gold")) if "open_gold" in body
                 else _f(prev["open_gold"]) if prev else 0.0)
    # ── سکه و ارزِ اول دوره ─────────────────────────────────────────────────
    # Validated BEFORE the customer row is written, so a mistyped unit cannot
    # leave a half-registered customer behind. `None` means «this form never
    # asked» — the importer and every older tab — and those must never be read
    # as «he owes no coins», which would silently delete real opening rows.
    open_units = (_clean_open_units(owner, body.get("open_units"))
                  if "open_units" in body else None)
    fields = (name, kind, _s(body.get("phone"), 30), _s(body.get("note"), 500),
              _s(body.get("color"), 20), open_money, open_gold,
              _f(body.get("credit_limit")),
              1 if body.get("archived") else 0)
    with _DB_LOCK:
        if cid:
            conn.execute(
                "UPDATE gs_customer SET name=?,kind=?,phone=?,note=?,color=?,"
                "open_money=?,open_gold=?,credit_limit=?,archived=? "
                "WHERE id=? AND owner=?", fields + (cid, owner))
        else:
            cur = conn.execute(
                "INSERT INTO gs_customer(owner,name,kind,phone,note,color,"
                "open_money,open_gold,credit_limit,archived,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (owner,) + fields + (now_iso(),))
            cid = cur.lastrowid
        conn.commit()
    # The lock above is not re-entrant; the opening document is written
    # after the row exists so add_txn/update_txn can take it themselves.
    _sync_opening_doc(owner, cid, open_money, open_gold)
    if open_units is not None:
        _sync_opening_units(owner, cid, open_units)
    return cid


def _open_unit_ok(owner, unit):
    """The units an opening balance may be stated in, checked against reality.

    Mohsen's rule, and it is the reason there is no second list in this file:
    «سکه‌ها و ارزها همان‌هایی‌اند که توی موجودی تعریف شده». A coin is a ROW of
    this shop's shelf — «ربع ۸۶», not «a quarter coin» — so the only coins a
    customer can open a balance in are the coin rows this ledger actually
    has. A currency is a published code, and it too has to be one the shop
    keeps, or the balance sheet has nothing to price it with tomorrow.
    """
    unit = _s(unit, 24)
    if unit.startswith("item:"):
        row = unit_item(owner, unit)
        if not row or row.get("cls") != "coin":
            raise GoldError("این سکه توی موجودی‌ات نیست.")
        return unit
    if unit.startswith("cur:"):
        code = unit[4:]
        have = db().execute(
            "SELECT id FROM gs_item WHERE owner=? AND cls='currency' AND unit=?",
            (owner, unit)).fetchone()
        if not have and code not in CURRENCIES:
            raise GoldError("این ارز توی موجودی‌ات نیست.")
        return unit
    if is_silver_unit(unit):
        return unit
    raise GoldError("مانده اول دوره فقط برای سکه، ارز و نوع مشخص نقره است.")


def _clean_open_units(owner, rows):
    """The opening coin/currency lines, deduplicated and signed.

    Positive is «he owes us», exactly like every other figure in this ledger.
    A zero line is not an error — it is the shopkeeper clearing one — so it
    survives to `_sync_opening_units`, which deletes the document it stood for.
    """
    out = {}
    for row in (rows or []):
        if not isinstance(row, dict):
            continue
        unit = _open_unit_ok(owner, row.get("unit"))
        qty = r3(_f(row.get("qty")))
        out[unit] = r3(out.get(unit, 0.0) + qty)
    return [{"unit": u, "qty": q} for u, q in out.items()]


def _sync_opening_units(owner, cid, rows):
    """One افتتاحیه document per coin or currency already owed, kept in step.

    Separate rows rather than extra columns on the money one, because the
    third book is already a row-per-unit everywhere else in this ledger — so
    a customer's card, «مطالبات», the بیلان and the statement all read an
    opening coin balance without being taught anything new.
    """
    conn = db()
    cid = int(cid)
    have = {}
    for row in conn.execute(
            "SELECT id, unit, day FROM gs_txn WHERE owner=? AND customer_id=? "
            "AND kind='open' AND unit<>'' ORDER BY id", (owner, cid)):
        have.setdefault(row["unit"], dict(row))
    wanted = {r["unit"]: r["qty"] for r in rows}
    for unit, qty in wanted.items():
        old = have.get(unit)
        if abs(qty) < 0.0005:
            if old:
                with _DB_LOCK:
                    conn.execute("DELETE FROM gs_txn WHERE id=? AND owner=?",
                                 (old["id"], owner))
                    conn.commit()
            continue
        body = {
            "kind": "open", "customer_id": cid,
            "title": "افتتاحیه — " + unit_fa(unit, owner),
            "open_money": 0, "open_gold": 0,
            "open_unit": unit, "open_qty": qty, "total": 0,
        }
        if old:
            body["day"] = old["day"]
            update_txn(owner, old["id"], body)
        else:
            add_txn(owner, body)
    # Lines the form no longer carries are lines the shopkeeper removed.
    for unit, old in have.items():
        if unit not in wanted:
            with _DB_LOCK:
                conn.execute("DELETE FROM gs_txn WHERE id=? AND owner=?",
                             (old["id"], owner))
                conn.commit()


def _sync_opening_doc(owner, cid, money, gold):
    """Every customer has an افتتاحیه as their first history row.

    Zero-balance customers get one too: registration is itself a document.
    The signed opening amounts (طلبکار / بدهکار) live on that same row.
    Editing the customer form updates the existing document in place so it
    keeps its original day and stays first.
    """
    conn = db()
    # The money/weight document is the one with NO unit on it. Since a
    # customer may also carry an opening coin or currency balance — each its
    # own افتتاحیه row — «the first open row» is no longer a safe way to find
    # it, and picking the wrong one would rewrite a coin line as a money one.
    existing = conn.execute(
        "SELECT id, day FROM gs_txn WHERE owner=? AND customer_id=? "
        "AND kind='open' AND (unit IS NULL OR unit='') "
        "ORDER BY id LIMIT 1", (owner, int(cid))).fetchone()
    body = {
        "kind": "open",
        "customer_id": int(cid),
        "title": "افتتاحیه",
        "open_money": _f(money),
        "open_gold": _f(gold),
        "total": _f(money),
    }
    if existing:
        body["day"] = existing["day"]
        update_txn(owner, existing["id"], body)
    else:
        add_txn(owner, body)


def delete_customer(owner, cid):
    conn = db()
    with _DB_LOCK:
        # Investment profit rows are intentionally not attached to the
        # customer on the income/expense side, otherwise paying cash would
        # create a second debt on their card. Remove those generated rows
        # explicitly before the contracts cascade away with the customer.
        settlement_ids = [r["id"] for r in conn.execute(
            "SELECT s.id FROM gs_investment_settlement s "
            "JOIN gs_investment i ON i.id=s.investment_id AND i.owner=s.owner "
            "WHERE s.owner=? AND i.customer_id=?", (owner, cid))]
        if settlement_ids:
            marks = ",".join("?" for _ in settlement_ids)
            conn.execute(
                "DELETE FROM gs_txn WHERE owner=? AND "
                "investment_settlement_id IN (" + marks + ")",
                (owner,) + tuple(settlement_ids))
        conn.execute("DELETE FROM gs_investment WHERE customer_id=? AND owner=?",
                     (cid, owner))
        # A حواله is two rows that only balance together. Dropping one side
        # and leaving the other would move the shop's own position by the
        # amount of the transfer — out of nowhere, and permanently.
        _drop_links(conn, owner, "customer_id", cid)
        conn.execute("DELETE FROM gs_txn WHERE customer_id=? AND owner=?",
                     (cid, owner))
        conn.execute("DELETE FROM gs_customer WHERE id=? AND owner=?",
                     (cid, owner))
        conn.commit()


def customer_balances(owner):
    """Both books for everybody, in one pass.

    Opening amounts used to live only on the customer row. They now also
    sit on an افتتاحیه document so the history is a complete book. When that
    document exists, its money/gold ARE the opening — adding the row's
    open_* fields on top would count them twice. Ledgers that predate the
    document still fall back to the fields, so old shops keep their totals.
    """
    conn = db()
    agg = {}
    for row in conn.execute(
            "SELECT customer_id, SUM(money) m, SUM(gold) g, COUNT(*) n, "
            "MAX(day) last_day, "
            "SUM(CASE WHEN kind='open' THEN 1 ELSE 0 END) n_open "
            "FROM gs_txn WHERE owner=? AND "
            "customer_id IS NOT NULL GROUP BY customer_id", (owner,)):
        agg[row["customer_id"]] = (row["m"] or 0, row["g"] or 0,
                                   row["n"] or 0, row["last_day"],
                                   row["n_open"] or 0)
    # The third book, one bucket per unit. A settled unit (a coin bought and
    # then delivered) nets to zero and is dropped, so a customer's card shows
    # only what is genuinely still owed in kind.
    pend = {}
    for row in conn.execute(
            "SELECT customer_id, unit, SUM(pend) q FROM gs_txn WHERE owner=? "
            "AND customer_id IS NOT NULL AND unit<>'' GROUP BY customer_id, "
            "unit", (owner,)):
        if abs(row["q"] or 0) < 0.0005:
            continue
        pend.setdefault(row["customer_id"], {})[row["unit"]] = r3(row["q"])
    # The opening lines in KIND, kept apart from the pend buckets above. A
    # bucket is «what is owed today», the sum of every trade ever written; an
    # opening line is one DOCUMENT, and it is the only one the customer form
    # may edit — offering a bucket there would write a second document for an
    # obligation a real trade already created.
    opens = {}
    for row in db().execute(
            "SELECT customer_id, unit, pend FROM gs_txn WHERE owner=? AND "
            "kind='open' AND unit<>'' AND customer_id IS NOT NULL "
            "ORDER BY id", (owner,)):
        opens.setdefault(row["customer_id"], []).append(
            {"unit": row["unit"], "qty": r3(row["pend"])})
    out = []
    for row in conn.execute("SELECT * FROM gs_customer WHERE owner=? "
                            "ORDER BY name COLLATE NOCASE", (owner,)):
        m, g, n, last, n_open = agg.get(row["id"], (0, 0, 0, None, 0))
        d = dict(row)
        d["money"] = rm(m if n_open else row["open_money"] + m)
        d["gold"] = r3(g if n_open else row["open_gold"] + g)
        d["pend"] = pend.get(row["id"], {})
        d["open_units"] = opens.get(row["id"], [])
        d["txn_count"] = n
        d["last_day"] = last
        out.append(d)
    return out


# ── banks ───────────────────────────────────────────────────────────────────

def save_bank(owner, body):
    conn = db()
    bid = _i(body.get("id"))
    name = _s(body.get("name"), 60)
    if not name:
        raise GoldError("اسم حساب را بنویس.")
    kind = "cash" if _s(body.get("kind")) == "cash" else "bank"
    fields = (name, kind, _s(body.get("card"), 40), _s(body.get("color"), 20),
              _f(body.get("opening")), 1 if body.get("archived") else 0)
    with _DB_LOCK:
        if bid:
            conn.execute("UPDATE gs_bank SET name=?,kind=?,card=?,color=?,"
                         "opening=?,archived=? WHERE id=? AND owner=?",
                         fields + (bid, owner))
        else:
            cur = conn.execute(
                "INSERT INTO gs_bank(owner,name,kind,card,color,opening,"
                "archived,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (owner,) + fields + (now_iso(),))
            bid = cur.lastrowid
        conn.commit()
    return bid


def _drop_links(conn, owner, column, value):
    """Take both halves of every حواله that touches this account.

    One half of a transfer left standing alone is worse than no record: the
    other side's card still shows a movement whose counterpart has vanished,
    and the two no longer sum to what actually happened.
    """
    links = [r["link"] for r in conn.execute(
        "SELECT DISTINCT link FROM gs_txn WHERE owner=? AND %s=? AND link<>''"
        % column, (owner, value))]
    for link in links:
        conn.execute("DELETE FROM gs_txn WHERE owner=? AND link=?",
                     (owner, link))


def delete_impact(owner, kind, oid):
    """What a delete would take with it, counted — read-only (update
    `delete_guard`). The words match what `delete_bank` / `delete_customer` /
    `delete_cat` actually do, which the old one-line confirm did not: «حذف
    بانک» said «تراکنش‌ها می‌مانند» while every حواله through it was deleted."""
    conn = db()
    q = lambda sql, *args: conn.execute(sql, args).fetchone()[0]  # noqa: E731
    fa = lambda n: _fa_int(int(n or 0))  # noqa: E731
    lines = []
    with _DB_LOCK:
        if kind == "bank":
            row = conn.execute("SELECT name FROM gs_bank WHERE id=? AND owner=?", (oid, owner)).fetchone()
            if not row:
                raise GoldError("این حساب پیدا نشد.")
            links = q("SELECT COUNT(*) FROM gs_txn WHERE owner=? AND link<>'' AND link IN "
                      "(SELECT link FROM gs_txn WHERE owner=? AND bank_id=? AND link<>'')", owner, owner, oid)
            loose = q("SELECT COUNT(*) FROM gs_txn WHERE owner=? AND bank_id=? AND link=''", owner, oid)
            closes = q("SELECT COUNT(*) FROM gs_close WHERE owner=? AND bank_id=?", owner, oid)
            if loose:
                lines.append({"kind": "unlink", "text": "%s سند به این حساب وصل است؛ می‌مانند ولی دیگر به هیچ حسابی وصل نیستند." % fa(loose)})
            if links:
                lines.append({"kind": "delete", "text": "%s ردیف حواله که از این حساب گذشته کامل پاک می‌شود (هر دو طرف)." % fa(links)})
            if closes:
                lines.append({"kind": "delete", "text": "%s «بستن روز» این حساب پاک می‌شود." % fa(closes)})
        elif kind == "customer":
            row = conn.execute("SELECT name FROM gs_customer WHERE id=? AND owner=?", (oid, owner)).fetchone()
            if not row:
                raise GoldError("این طرف حساب پیدا نشد.")
            txns = q("SELECT COUNT(*) FROM gs_txn WHERE owner=? AND customer_id=?", owner, oid)
            other_halves = q("SELECT COUNT(*) FROM gs_txn WHERE owner=? AND link<>'' AND (customer_id IS NULL "
                             "OR customer_id<>?) AND link IN (SELECT link FROM gs_txn WHERE owner=? "
                             "AND customer_id=? AND link<>'')", owner, oid, owner, oid)
            invest = q("SELECT COUNT(*) FROM gs_investment WHERE owner=? AND customer_id=?", owner, oid)
            cheques = q("SELECT COUNT(*) FROM gs_cheque WHERE owner=? AND customer_id=?", owner, oid)
            if txns:
                lines.append({"kind": "delete", "text": "%s سند و گردش حساب این طرف حساب پاک می‌شود." % fa(txns)})
            if other_halves:
                lines.append({"kind": "delete", "text": "%s ردیف طرفِ دیگرِ حواله‌هایش هم پاک می‌شود." % fa(other_halves)})
            if invest:
                lines.append({"kind": "delete", "text": "%s قرارداد سرمایه‌گذار و تسویه‌هایش پاک می‌شود." % fa(invest)})
            if cheques:
                lines.append({"kind": "unlink", "text": "%s چک می‌ماند ولی بی‌نام می‌شود." % fa(cheques)})
        elif kind == "cat":
            row = conn.execute("SELECT name FROM gs_cat WHERE id=? AND owner=?", (oid, owner)).fetchone()
            if not row:
                raise GoldError("این ستون پیدا نشد.")
            txns = q("SELECT COUNT(*) FROM gs_txn WHERE owner=? AND cat_id=?", owner, oid)
            if txns:
                lines.append({"kind": "delete", "text": "%s ثبت این ستون پاک می‌شود." % fa(txns)})
        else:
            raise GoldError("درخواست نامعتبر است.")
    return {"kind": kind, "id": int(oid), "name": row["name"], "lines": lines,
            "destroys": any(line["kind"] == "delete" for line in lines),
            "total": len(lines)}


def delete_bank(owner, bid):
    conn = db()
    with _DB_LOCK:
        _drop_links(conn, owner, "bank_id", bid)
        conn.execute("UPDATE gs_txn SET bank_id=NULL WHERE bank_id=? AND owner=?",
                     (bid, owner))
        conn.execute("DELETE FROM gs_close WHERE bank_id=? AND owner=?",
                     (bid, owner))
        conn.execute("DELETE FROM gs_bank WHERE id=? AND owner=?", (bid, owner))
        conn.commit()


def ensure_cash_box(owner):
    """Make sure the shop has somewhere to put physical cash.

    A jeweller's till is not a bank account and must not be one: it is counted
    by hand every night and it is the account most entries actually touch. The
    schema always allowed `kind='cash'`; this is the one tap that creates it.
    """
    conn = db()
    row = conn.execute("SELECT id FROM gs_bank WHERE owner=? AND kind='cash' "
                       "AND archived=0 LIMIT 1", (owner,)).fetchone()
    if row:
        return row["id"]
    return save_bank(owner, {"name": "صندوق نقد", "kind": "cash",
                             "color": "#e8b93b",
                             "opening": _f(0)})


def bank_balances(owner):
    """What the book says each account holds.

    Sign convention: a `money_in` entry is money the CUSTOMER paid, so their
    balance drops and the bank rises. The bank movement is therefore the
    negative of the customer movement — one number, entered once, moving both
    books in opposite directions, which is what double entry actually means.
    """
    conn = db()
    agg = {}
    for row in conn.execute(
            "SELECT bank_id, SUM(-money) v, MAX(day) last_day, COUNT(*) n "
            "FROM gs_txn WHERE owner=? AND bank_id IS NOT NULL "
            "GROUP BY bank_id", (owner,)):
        agg[row["bank_id"]] = (row["v"] or 0, row["last_day"], row["n"])
    closes_by_bank = {}
    for row in conn.execute(
            "SELECT bank_id, day, real, diff FROM gs_close WHERE owner=? "
            "ORDER BY day DESC", (owner,)):
        closes_by_bank.setdefault(row["bank_id"], dict(row))
    out = []
    for row in conn.execute("SELECT * FROM gs_bank WHERE owner=? "
                            "ORDER BY kind DESC, name", (owner,)):
        v, last, n = agg.get(row["id"], (0, None, 0))
        d = dict(row)
        d["balance"] = rm(row["opening"] + v)
        d["last_day"] = last
        d["txn_count"] = n
        d["last_close"] = closes_by_bank.get(row["id"])
        out.append(d)
    return out


# ── categories, inventory, cheques ──────────────────────────────────────────

def save_cat(owner, body):
    conn = db()
    cid = _i(body.get("id"))
    name = _s(body.get("name"), 60)
    side = "income" if _s(body.get("side")) == "income" else "expense"
    if not name:
        raise GoldError("اسم را بنویس.")
    if cid:
        old = conn.execute("SELECT side,name FROM gs_cat WHERE id=? AND owner=?",
                           (cid, owner)).fetchone()
        protected = conn.execute(
            "SELECT 1 FROM gs_investment_settlement WHERE owner=? AND cat_id=? "
            "LIMIT 1", (owner, cid)).fetchone()
        if protected and old and (old["side"] != side or old["name"] != name):
            raise GoldError("نام و سمت ستون سود سپرده خودکار است.")
    fields = (side, name, _s(body.get("icon"), 8), _s(body.get("color"), 20),
              _f(body.get("budget")), 1 if body.get("archived") else 0)
    with _DB_LOCK:
        if cid:
            conn.execute("UPDATE gs_cat SET side=?,name=?,icon=?,color=?,"
                         "budget=?,archived=? WHERE id=? AND owner=?",
                         fields + (cid, owner))
        else:
            cur = conn.execute(
                "INSERT INTO gs_cat(owner,side,name,icon,color,budget,archived)"
                " VALUES(?,?,?,?,?,?,?)", (owner,) + fields)
            cid = cur.lastrowid
        conn.commit()
    return cid


def delete_cat(owner, cid):
    conn = db()
    with _DB_LOCK:
        used = conn.execute(
            "SELECT 1 FROM gs_investment_settlement WHERE owner=? AND cat_id=? "
            "LIMIT 1", (owner, cid)).fetchone()
        if used:
            raise GoldError("این ستون بخشی از سابقهٔ سود سپرده است و حذف نمی‌شود.")
        _drop_links(conn, owner, "cat_id", cid)
        conn.execute("DELETE FROM gs_txn WHERE cat_id=? AND owner=?",
                     (cid, owner))
        conn.execute("DELETE FROM gs_cat WHERE id=? AND owner=?", (cid, owner))
        conn.commit()


def cats(owner):
    conn = db()
    spent = {}
    for row in conn.execute(
            "SELECT cat_id, SUM(ABS(money)) v, COUNT(*) n FROM gs_txn "
            "WHERE owner=? AND cat_id IS NOT NULL GROUP BY cat_id", (owner,)):
        spent[row["cat_id"]] = (row["v"] or 0, row["n"])
    month = today()[:7]
    m_spent = {}
    for row in conn.execute(
            "SELECT cat_id, SUM(ABS(money)) v FROM gs_txn WHERE owner=? AND "
            "cat_id IS NOT NULL AND day LIKE ? GROUP BY cat_id",
            (owner, month + "%")):
        m_spent[row["cat_id"]] = row["v"] or 0
    out = []
    for row in conn.execute("SELECT * FROM gs_cat WHERE owner=? "
                            "ORDER BY side, name", (owner,)):
        v, n = spent.get(row["id"], (0, 0))
        d = dict(row)
        d["total"] = rm(v)
        d["month"] = rm(m_spent.get(row["id"], 0))
        d["count"] = n
        d["is_investment"] = any(
            row["side"] == side and row["name"] == spec[0]
            for side, spec in INVESTMENT_CAT.items())
        out.append(d)
    return out


def _norm_name(name):
    """The shape of a name for COMPARING, never for storing.

    «ربع ۸۶» typed twice is one pile, and the two spellings that reach this
    function are rarely byte-identical: Arabic ي and ك, Persian and Arabic
    digits, a half-space, a double space. Every one of those would otherwise
    open a second pile that looks exactly like the first one on screen.
    """
    s = _s(name, 80).lower()
    s = s.translate(str.maketrans("يكـ٠١٢٣٤٥٦٧٨٩", "یک ۰۱۲۳۴۵۶۷۸۹"))
    s = s.replace("‌", " ").replace("‏", "").replace("‎", "")
    return " ".join(s.split())


def _unique_name(conn, owner, base, skip=0):
    """`base`, or `base (۲)` — the first spelling nothing on the shelf holds.

    Two parcels of آبشده alike down to the انگ are still two parcels, and both
    of them want the same self-chosen name. Only rows that are actually THERE
    are consulted: an emptied piece has released its name (see `save_item`).
    """
    taken = {_norm_name(r["name"]) for r in conn.execute(
        "SELECT id, name FROM gs_item WHERE owner=? AND archived=0", (owner,))
        if r["id"] != int(skip or 0)}
    name, n = base, 2
    while _norm_name(name) in taken:
        name = ("%s (%s)" % (base, _q(n)))[:80]
        n += 1
    return name


# ── پوشه‌های کارهای ساخته ───────────────────────────────────────────────────
#
# A folder is a CATEGORY and nothing else — «گردنبند», «کارخانه الماس». It
# never holds stock, so it can never be sold from, melted, valued or counted;
# the pieces filed under it stay independent rows with their own weight and
# their own history. See the `gs_folder` comment in the schema.
#
# Which is the whole point Mohsen was making: a گردنبند قلب taken in from علی
# is its own piece INSIDE «گردنبند», not another few grams poured onto a row
# called «گردنبند» that nobody can take apart again afterwards.

_ARCHIVE_CLASSES = ("gold", "scrap", "melted")
_STOCK_TOL = 0.0005


def folders(owner, purpose="active", item_cls="gold"):
    """Folders in one existing folder namespace, scoped by use and shelf."""
    conn = db()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM gs_folder WHERE owner=? AND purpose=? AND item_cls=? "
        "ORDER BY name COLLATE NOCASE", (owner, purpose, item_cls))]
    counts = {}
    col = "archive_folder_id" if purpose == "archive" else "folder_id"
    for r in conn.execute(
            "SELECT %s fid, COUNT(*) n FROM gs_item WHERE owner=? AND "
            "%s IS NOT NULL AND archived=? GROUP BY %s" % (col, col, col),
            (owner, 1 if purpose == "archive" else 0)):
        counts[r["fid"]] = r["n"]
    for row in rows:
        row["items"] = counts.get(row["id"], 0)
    return rows


def _folder_owned(owner, fid, purpose="active", item_cls="gold"):
    """`fid` if this shop really has that folder, else None."""
    fid = _i(fid)
    if not fid:
        return None
    row = db().execute("SELECT id FROM gs_folder WHERE id=? AND owner=? AND "
                       "purpose=? AND item_cls=?",
                       (fid, owner, purpose, item_cls)).fetchone()
    if not row:
        raise GoldError("این پوشه پیدا نشد.")
    return int(row["id"])


def save_folder(owner, body):
    """Open or rename a folder. One name, one folder — like every shelf name."""
    conn = db()
    fid = _i(body.get("id"))
    purpose = _s(body.get("purpose"), 12) or "active"
    item_cls = _s(body.get("item_cls"), 12) or "gold"
    if purpose not in ("active", "archive") or item_cls not in _ARCHIVE_CLASSES:
        raise GoldError("نوع پوشه معتبر نیست.")
    if purpose == "archive" and not release_on("inventory_archive"):
        raise GoldError("بایگانی موجودی هنوز فعال نشده است.")
    name = _s(body.get("name"), 60)
    if not name:
        raise GoldError("اسم پوشه را بنویس.")
    key = _norm_name(name)
    for row in conn.execute("SELECT id, name FROM gs_folder WHERE owner=? AND "
                            "purpose=? AND item_cls=?", (owner, purpose, item_cls)):
        if row["id"] != fid and _norm_name(row["name"]) == key:
            raise GoldError("پوشه‌ای به اسم «%s» داری." % row["name"])
    note = _s(body.get("note"), 300)
    with _DB_LOCK:
        if fid:
            hit = conn.execute("SELECT id FROM gs_folder WHERE id=? AND owner=? "
                               "AND purpose=? AND item_cls=?",
                               (fid, owner, purpose, item_cls)).fetchone()
            if not hit:
                raise GoldError("این پوشه پیدا نشد.")
            conn.execute("UPDATE gs_folder SET name=?, note=?, archived=? "
                         "WHERE id=? AND owner=?",
                         (name, note, 1 if body.get("archived") else 0,
                          fid, owner))
        else:
            cur = conn.execute(
                "INSERT INTO gs_folder(owner,name,note,purpose,item_cls,archived,created_at) "
                "VALUES(?,?,?,?,?,0,?)", (owner, name, note, purpose, item_cls, now_iso()))
            fid = cur.lastrowid
        conn.commit()
    return fid


def delete_folder(owner, fid):
    """Take the label away and leave every piece exactly where it was.

    A folder holds no gold, so deleting one can never lose any: the pieces
    filed under it simply become unfiled again.
    """
    fid = _i(fid)
    if not fid:
        return
    with _DB_LOCK:
        conn = db()
        row = conn.execute("SELECT purpose FROM gs_folder WHERE id=? AND owner=?",
                           (fid, owner)).fetchone()
        if not row:
            return
        col = "archive_folder_id" if row["purpose"] == "archive" else "folder_id"
        conn.execute("UPDATE gs_item SET %s=NULL WHERE %s=? AND owner=?" % (col, col),
                     (fid, owner))
        conn.execute("DELETE FROM gs_folder WHERE id=? AND owner=?",
                     (fid, owner))
        conn.commit()


def _sync_basis(conn, owner, iid, cls, weight, purity, was):
    """Keep a hand-edited shelf row's metal and cost basis honest.

    `save_item` DECLARES a weight rather than trading one, and the two numbers
    a melt is judged against would otherwise sit exactly where the last trade
    left them. A pot corrected from 100 grams to 102 would then be 102 grams
    that cost what 100 cost — and the melt after it would report two free
    grams of profit that never existed. Nothing on screen would look wrong.

    Three cases, and each is the least surprising reading of what was typed:
      • not a weighed pile → no basis at all, it would be a nonsense number
      • never tracked, or coming off zero → declare it: bought at its own عیار,
        which is all an opening balance can honestly claim
      • already tracked → the weight scales both; and if the عیار was edited
        too, that is a statement about the METAL, so `real750` follows it while
        `cost750` only scales. What we paid is history and does not move
        because we since learnt the pile is better or worse than we thought.
    """
    if cls not in _WEIGHED:
        conn.execute("UPDATE gs_item SET real750=0, cost750=0 WHERE id=? "
                     "AND owner=?", (iid, owner))
        return
    weight, purity = _f(weight), _f(purity) or BASE_PURITY
    old_w = _f(_key(was, "weight")) if was else 0.0
    old_real = _f(_key(was, "real750")) if was else 0.0
    old_cost = _f(_key(was, "cost750")) if was else 0.0
    if not was or old_real <= 0.0005 or old_w <= 0.0005:
        real = cost = to750_exact(weight, purity)
    else:
        scale = weight / old_w
        cost = old_cost * scale
        real = (to750_exact(weight, purity)
                if abs(_f(_key(was, "purity")) - purity) > 0.0005
                else old_real * scale)
    conn.execute("UPDATE gs_item SET real750=?, cost750=? WHERE id=? AND owner=?",
                 (r6(real), r6(cost), iid, owner))


def save_item(owner, body):
    conn = db()
    iid = _i(body.get("id"))
    name = _s(body.get("name"), 80)
    cls = _s(body.get("cls"), 12) or "gold"
    unit = _s(body.get("unit"), 24)
    coin_market = body.get("coin_market") if "coin_market" in body else None
    measure_unit = _s(body.get("measure_unit"), 4) or "g"
    tag, lab = ((_s(body.get("tag"), 40), _s(body.get("lab"), 60))
                if cls == "melted" else ("", ""))
    # ── قطعی یا شرطی ────────────────────────────────────────────────────────
    # Only آبشده has the question at all: a bar back from the lab whose assay
    # has not arrived is carried at a provisional ۷۵۰ until it does. Anything
    # else on the shelf was weighed and assayed before it got a row.
    #
    # A caller that does not ASK the question does not get to answer it: the
    # کالا price sheet, the importer and any older tab send no `conditional`
    # key at all, and reading that silence as «قطعی» would quietly un-mark a
    # bar nobody meant to touch. Same rule as `_keep` below, said earlier
    # because the row's NAME is built from it.
    if cls != "melted":
        conditional = 0
    elif "conditional" in body:
        conditional = 1 if body.get("conditional") else 0
    else:
        prev_cond = conn.execute(
            "SELECT conditional FROM gs_item WHERE id=? AND owner=?",
            (iid, owner)).fetchone() if iid else None
        conditional = 1 if (prev_cond and _key(prev_cond, "conditional")) else 0
    # آبشده is the one shelf where a name is a chore rather than information.
    # Nobody calls a bar anything — it is «the 995 with انگ ۲۵ from خواجوی» —
    # so the row names itself off exactly the three things that tell two bars
    # apart, and the box the shopkeeper actually wants there is a free note.
    if cls == "melted" and not name:
        name = _unique_name(conn, owner, _melted_label(
            _f(body.get("purity"), BASE_PURITY), tag, lab, conditional),
            skip=iid)
    if not name:
        raise GoldError("اسم جنس را بنویس.")
    if cls == "silver":
        unit = silver_unit(unit)
        if unit not in SILVER_UNITS:
            raise GoldError("نوع نقره را انتخاب کن: 925، 995 یا 999.9.")
        body = dict(body)
        body["purity"] = silver_purity(unit)
        tag, lab = "", ""
    if cls == "coin":
        # A coin is whatever THIS shop says it is. The name is the shop's own
        # («ربع تاریخ پایین»), and the weight and عیار typed beside it are the
        # standard every later trade in that name is measured against — so
        # there is no base type to pick, and no انگ or lab to fill in: those
        # belong to آبشده, which is assayed, not minted.
        unit, tag, lab = "", "", ""
        if _f(body.get("weight")) <= 0:
            raise GoldError("وزن یک دانه از این سکه را بنویس (مثلاً ۲٫۰۳ گرم)؛ "
                            "طلای داخلش از همین حساب می‌شود.")
        # Old API clients did not send the new explicit field. Keep them
        # usable without making the runtime resolver guess: choose only the
        # former conservative mapping once, otherwise store explicit intrinsic.
        if coin_market is None and "coin_market" not in body:
            guessed = _coin_market_for_name(name)
            coin_market = guessed[5:] if guessed.startswith("coin:") else ""
        if coin_market not in ("emami", "bahar", "nim", "rob", "gerami", ""):
            raise GoldError("نوع دقیق سکه را انتخاب کن.")
    if cls == "gem":
        if measure_unit not in ("g", "ct"):
            raise GoldError("واحد نگین فقط گرم یا قیراط است.")
        unit, tag, lab = "", "", ""
        # Only the opening amount belongs on creation.  Editing metadata must
        # never overwrite a live shelf that transactions have moved.
        opening = _f(body.get("opening_qty"))
        opening_unit = _s(body.get("opening_unit"), 4) or measure_unit
        if (opening_unit not in ("g", "ct") or not math.isfinite(opening)
                or opening < 0):
            raise GoldError("موجودی اولیهٔ نگین معتبر نیست.")
        if not iid:
            body = dict(body)
            body["weight"] = opening * (0.2 if opening_unit == "ct" else 1.0)
    # One name, one pile. Two rows called «ربع ۸۶» are the same coin entered
    # twice, and every count, every trade and every بیلان after that is split
    # between them for no reason a person can see on screen.
    # An emptied piece keeps its name in the database but no longer holds it:
    # once the last gram of «آبشده ۹۹۵» has gone out, the next parcel at 995 is
    # entitled to that name, and being refused it by a row nobody can see would
    # be the most baffling error this form could produce.
    twin = None
    for row in conn.execute("SELECT id, name FROM gs_item WHERE owner=? "
                            "AND archived=0", (owner,)):
        if row["id"] != iid and _norm_name(row["name"]) == _norm_name(name):
            twin = row
            break
    if twin and cls not in ("gold", "melted"):
        raise GoldError("«%s» را قبلاً وارد کرده‌ای. همان را ویرایش کن تا "
                        "همه‌چیزش یک‌کاسه بماند." % twin["name"])
    # The shop's own price list for this row. An old client — or the coin and
    # کالا forms, which do not ask — sends none of these keys at all, and a
    # missing key must mean «leave it alone», not «set it to zero»: wiping a
    # sale اجرت because a name was corrected is the kind of quiet loss nobody
    # notices until the wrong price is already on a receipt.
    prev = (conn.execute("SELECT * FROM gs_item WHERE id=? AND owner=?",
                         (iid, owner)).fetchone() if iid else None)

    def _keep(key, default=0.0):
        if key in body:
            return _f(body.get(key))
        return _f(_key(prev, key, default)) if prev is not None else default

    sale_kind = _s(body.get("sale_wage_kind"), 8) if "sale_wage_kind" in body \
        else _s(_key(prev, "sale_wage_kind", "pct") if prev is not None else "pct", 8)
    if sale_kind not in ("pct", "fixed", "gram"):
        sale_kind = "pct"
    # ── کدام پوشه ───────────────────────────────────────────────────────────
    # Filing is only a question for a کار ساخته; nothing else on the shelf has
    # folders. Silence means «leave it where it is» — the same rule `_keep`
    # follows — so a form that never asks (the coin sheet, the کالا sheet, an
    # older tab, the importer) can never unfile a piece by accident.
    if cls != "gold":
        folder_id = None
    elif "folder_id" in body:
        folder_id = _folder_owned(owner, body.get("folder_id"), "active", "gold")
    else:
        folder_id = ((_i(_key(prev, "folder_id", 0)) or None)
                     if prev is not None else None)
    archived = (1 if body.get("archived") else 0) if not release_on("inventory_archive") \
        else (1 if (prev is not None and _key(prev, "archived", 0)) else 0)
    archive_folder_id = ((_i(_key(prev, "archive_folder_id", 0)) or None)
                         if prev is not None else None)
    fields = (name, cls, _s(body.get("code"), 30), _f(body.get("purity"), 750),
              _f(body.get("weight")), _f(body.get("count")),
              _keep("wage_pct"), _f(body.get("unit_price")),
              unit, tag, lab, conditional,
              _s(body.get("note"), 300), archived,
              sale_kind, _keep("sale_wage_val"),
              _keep("sale_profit_pct"), _keep("sale_vat_pct"))
    with _DB_LOCK:
        if iid:
            was = conn.execute("SELECT * FROM gs_item WHERE id=? AND owner=?",
                               (iid, owner)).fetchone()
            if was is None:
                # Deleted from another tab, or somebody else's id: a sentence,
                # not a 500 from reading a column off None.
                raise GoldError("این جنس پیدا نشد؛ صفحه را تازه کن.")
            if cls == "gem":
                # keep the running canonical stock, while accepting metadata
                # and a new price/unit.
                fields = (name, cls, _s(body.get("code"), 30), _f(was["purity"]),
                          _f(was["weight"]), _f(was["count"]), _f(body.get("wage_pct")),
                          _f(body.get("unit_price")), unit, tag, lab, conditional,
                          _s(body.get("note"), 300), archived,
                          sale_kind, _keep("sale_wage_val"),
                          _keep("sale_profit_pct"), _keep("sale_vat_pct"))
            conn.execute(
                "UPDATE gs_item SET name=?,cls=?,code=?,purity=?,weight=?,"
                "count=?,wage_pct=?,unit_price=?,unit=?,tag=?,lab=?,"
                "conditional=?,note=?,"
                "archived=?,sale_wage_kind=?,sale_wage_val=?,"
                "sale_profit_pct=?,sale_vat_pct=?,"
                "coin_market=?,measure_unit=? WHERE id=? AND owner=?",
                fields + (coin_market if cls == "coin" else _key(was, "coin_market"),
                          measure_unit if cls == "gem" else _key(was, "measure_unit", "g"), iid, owner))
            _sync_basis(conn, owner, iid, cls, _f(body.get("weight")),
                        _f(body.get("purity"), 750), was)
        else:
            cur = conn.execute(
                "INSERT INTO gs_item(owner,name,cls,code,purity,weight,count,"
                "wage_pct,unit_price,unit,tag,lab,conditional,note,archived,"
                "sale_wage_kind,sale_wage_val,sale_profit_pct,sale_vat_pct,"
                "coin_market,measure_unit,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (owner,) + fields + (coin_market if cls == "coin" else None,
                                     measure_unit, now_iso()))
            iid = cur.lastrowid
            _sync_basis(conn, owner, iid, cls, _f(body.get("weight")),
                        _f(body.get("purity"), 750), None)
        conn.execute("UPDATE gs_item SET folder_id=?, archive_folder_id=? WHERE id=? AND owner=?",
                     (folder_id, archive_folder_id, iid, owner))
        conn.commit()
    return iid


def delete_item(owner, iid):
    conn = db()
    with _DB_LOCK:
        row = conn.execute("SELECT weight,count FROM gs_item WHERE id=? AND owner=?",
                           (iid, owner)).fetchone()
        if not row:
            return
        if not _archive_eligible(row):
            raise GoldError("فقط جنسِ صفر و بدون سابقه قابل حذف است.")
        refs = conn.execute(
            "SELECT 1 FROM gs_txn WHERE owner=? AND (item_id=? OR unit=?) LIMIT 1",
            (owner, iid, "item:%d" % iid)).fetchone()
        gem_ref = conn.execute(
            "SELECT 1 FROM gs_txn_gem WHERE owner=? AND item_id=? LIMIT 1",
            (owner, iid)).fetchone()
        if refs or gem_ref:
            raise GoldError("این جنس سابقه دارد و برای حفظ تاریخچه حذف نمی‌شود.")
        conn.execute("DELETE FROM gs_item WHERE id=? AND owner=?", (iid, owner))
        conn.commit()


def merge_item(owner, keep_id, drop_id):
    """Pour one pile into another — for the duplicates that already exist.

    Refusing new twins fixes tomorrow; a ledger that already holds two rows
    called «ربع ۸۶» needs the two halves put back together, with every trade
    that named either of them following along. A coin's `weight` is the weight
    of ONE coin, so it is never summed — only the count is.
    """
    conn = db()
    keep_id, drop_id = int(keep_id), int(drop_id)
    if keep_id == drop_id:
        raise GoldError("یک ردیف با خودش ادغام نمی‌شود.")
    rows = {r["id"]: dict(r) for r in conn.execute(
        "SELECT * FROM gs_item WHERE owner=? AND id IN (?,?)",
        (owner, keep_id, drop_id))}
    keep, drop = rows.get(keep_id), rows.get(drop_id)
    if not keep or not drop:
        raise GoldError("این ردیف‌ها پیدا نشدند.")
    with _DB_LOCK:
        count = _f(keep["count"]) + _f(drop["count"])
        weight = (_f(keep["weight"]) if keep["cls"] == "coin"
                  else _f(keep["weight"]) + _f(drop["weight"]))
        # The metal and the cost pour across with the weight. Left behind, the
        # merged pile would keep the SMALLER of the two bases against the sum
        # of the two weights, and read as though half of it had been free.
        real = _f(_key(keep, "real750")) + _f(_key(drop, "real750"))
        cost = _f(_key(keep, "cost750")) + _f(_key(drop, "cost750"))
        conn.execute("UPDATE gs_item SET count=?, weight=?, real750=?, "
                     "cost750=? WHERE id=? AND owner=?",
                     (r3(count), r3(weight), r6(real), r6(cost),
                      keep_id, owner))
        conn.execute("UPDATE gs_txn SET item_id=? WHERE item_id=? AND owner=?",
                     (keep_id, drop_id, owner))
        conn.execute("UPDATE gs_txn SET unit=? WHERE unit=? AND owner=?",
                     ("item:%d" % keep_id, "item:%d" % drop_id, owner))
        conn.execute("DELETE FROM gs_item WHERE id=? AND owner=?",
                     (drop_id, owner))
        conn.commit()
    return keep_id


def items(owner):
    conn = db()
    st = settings(owner)
    rate_row = rate_row_for(owner)
    # The day's stamp first and the settings mirror second — the same order
    # `balance()` reads them in, and the reason it is the same order is that
    # موجودی and بیلان must never price one shelf two ways. (The silver line
    # right below has always read them this way; the gram did not.)
    gram18 = float(rate_row.get("gram18") or st.get("gram18") or 0)
    silver = float(rate_row.get("silver") or st.get("silver_gram") or 0)
    out = []
    for row in conn.execute("SELECT * FROM gs_item WHERE owner=? "
                            "ORDER BY cls, name", (owner,)):
        d = dict(row)
        d["archive_eligible"] = bool(row["cls"] in _ARCHIVE_CLASSES and _archive_eligible(row))
        cls = row["cls"]
        # `w750` is a GOLD weight. Silver, currency and stones have one only as
        # a nonsense number, so they are given zero and valued their own way.
        d["w750"] = 0.0
        d["wsilver"] = 0.0
        # The key a customer's obligation is denominated in. Coins get one per
        # ROW, because the shop trades ربع ۸۶, never «a quarter coin».
        ledger_unit = ("item:%d" % row["id"] if cls == "coin"
                       else (row["unit"] or ""))
        d["ledger_unit"] = ledger_unit
        # The day's price wins over the one typed onto the row: a shelf priced
        # at last month's dollar — or last month's ربع — is worse than no
        # number at all. `unit_price_of` falls back to the row itself, so a
        # coin nobody has quoted today still shows the price it was given.
        source = ""
        if cls == "coin":
            live, source, base_fa, review = _coin_price(d, rate_row, st)
            d["price_source"], d["base_fa"], d["needs_market_review"] = source, base_fa, review
            d["coin_market"] = _key(row, "coin_market", None)
        else:
            live = (unit_price_of(ledger_unit, st, rate_row, owner)
                    if ledger_unit else 0.0)
        unit_p = live or float(row["unit_price"] or 0)
        d["live_price"] = rm(unit_p)
        # «(نرخ روز)» is a claim about where the number CAME FROM, and it was
        # being decided by whether somebody had stamped a price on this row —
        # which is not the question. A coin the shop set to «هیچ‌کدام — قیمت
        # بر اساس وزن و عیار» is priced off its own weight and عیار at TODAY's
        # gram (`_coin_price` → intrinsic): it moves every time gold moves, so
        # it is every bit as much «نرخ روز» as a TGJU quote. Only a coin with
        # no live basis at all falls back to the number the shop typed once —
        # and that one, and only that one, is the shop's own price.
        d["own_price"] = cls == "coin" and source == "manual"
        # What is genuinely free to sell: what is on the shelf, minus what has
        # already been sold and not yet handed over. The form shows this, and
        # `_assert_stock` is what actually enforces it.
        if cls in ("coin", "currency", "stone"):
            # A کالا carries no `unit` at all now — it is priced by the shop,
            # not off any published rate — and a blank one would have summed
            # every unit-less row in the ledger. What is owed in kind is only
            # ever recorded against a NAMED unit, so no unit means none owed;
            # the count is still what is free to sell.
            owed = conn.execute(
                "SELECT SUM(pend) q FROM gs_txn WHERE owner=? AND unit=?",
                (owner, ledger_unit)).fetchone() if ledger_unit else None
            d["owed"] = r3(max(0.0, -_f(owed["q"] if owed else 0)))
            d["free"] = r3(_f(row["count"]) - d["owed"])
        else:
            d["owed"] = 0.0
            d["free"] = r3(row["weight"])
        if cls != "coin":
            d["base_fa"] = ""
        # The gold inside ONE of them, straight off the weight and عیار the
        # shop typed on this row. No table of official mints is consulted:
        # «ربع تاریخ پایین» weighs what the scale says it weighs.
        d["gold_each"] = (r3(to750(row["weight"], row["purity"]))
                          if cls == "coin" and row["weight"] else 0.0)
        # Which folder this piece is filed under, and only ever for a کار
        # ساخته. Nothing values a folder, so this changes no number on this
        # row — it only tells the shelf where to draw it.
        d["folder_id"] = ((_i(_key(row, "folder_id", 0)) or None)
                          if cls == "gold" else None)
        if cls == "gem":
            d["gem_grams"] = r3(_f(row["weight"]))
            d["gem_carats"] = r3(_f(row["weight"]) / .2)
            d["value"] = rm(_f(row["weight"]) * _f(row["unit_price"]) *
                             (5 if _key(row, "measure_unit", "g") == "ct" else 1))
            d["free"] = r3(_f(row["weight"]))
        elif cls == "silver":
            d["silver_type"] = ledger_unit[7:] if is_silver_unit(ledger_unit) else ""
            d["wsilver"] = r3(row["weight"] * (row["purity"] or 925) / 1000.0)
            per_gram = live or float(row["unit_price"] or 0)
            d["value"] = rm(_f(row["weight"]) * per_gram)
        elif cls in ("coin", "currency", "stone") or row["unit_price"]:
            d["value"] = rm(row["count"] * unit_p)
        else:
            # A pot of scrap has no عیار, it has an AVERAGE — so the running
            # `real750` is what it really holds, and the row's `purity` is only
            # the default nobody edited. Using that default would price a pot
            # bought at 730 as if it were 750, and the بیلان would quietly read
            # a percent or two rich on the shop's own melting stock.
            real = _f(_key(row, "real750"))
            d["w750"] = r3(real if (real > 0.0005
                                    and cls in _WEIGHED)
                           else to750(row["weight"], row["purity"]))
            d["value"] = rm(d["w750"] * gram18)
            d["cost750"] = r3(_f(_key(row, "cost750")))
            if _f(row["weight"]) > 0.0005 and cls in _WEIGHED:
                d["avg_purity"] = r2(d["w750"] / _f(row["weight"])
                                     * BASE_PURITY)
        out.append(d)
    return out


def save_cheque(owner, body):
    conn = db()
    hid = _i(body.get("id"))
    amount = _f(body.get("amount"))
    if amount <= 0:
        raise GoldError("مبلغ چک را بنویس.")
    status = _s(body.get("status"), 12) or "pending"
    if status not in ("pending", "cashed", "returned"):
        status = "pending"
    cust = _i(body.get("customer_id")) or None
    if cust and not conn.execute(
            "SELECT 1 FROM gs_customer WHERE id=? AND owner=?",
            (cust, owner)).fetchone():
        raise GoldError("این مشتری پیدا نشد.")
    fields = (cust,
              "out" if _s(body.get("dir")) == "out" else "in",
              amount, _day(body.get("due_day")), _s(body.get("bank_name"), 60),
              _s(body.get("serial"), 40), status, _s(body.get("note"), 300))
    with _DB_LOCK:
        if hid:
            conn.execute(
                "UPDATE gs_cheque SET customer_id=?,dir=?,amount=?,due_day=?,"
                "bank_name=?,serial=?,status=?,note=? WHERE id=? AND owner=?",
                fields + (hid, owner))
        else:
            cur = conn.execute(
                "INSERT INTO gs_cheque(owner,customer_id,dir,amount,due_day,"
                "bank_name,serial,status,note,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (owner,) + fields + (now_iso(),))
            hid = cur.lastrowid
        conn.commit()
    return hid


def delete_cheque(owner, hid):
    conn = db()
    with _DB_LOCK:
        conn.execute("DELETE FROM gs_cheque WHERE id=? AND owner=?",
                     (hid, owner))
        conn.commit()


def cheques(owner):
    conn = db()
    return [dict(r) for r in conn.execute(
        "SELECT c.*, cu.name AS customer_name FROM gs_cheque c "
        "LEFT JOIN gs_customer cu ON cu.id=c.customer_id AND cu.owner=c.owner "
        "WHERE c.owner=? ORDER BY c.status='pending' DESC, c.due_day",
        (owner,))]


# ── the ledger entry: the one write that matters ────────────────────────────

# Which way the shop's own shelf moves. Goods arriving are goods arriving,
# whether they came in as a purchase or as weight dropped on account — so
# «ورود جنس» adds to stock exactly like a buy does, and «خروج جنس» removes it
# exactly like a sale. Kinds absent from this map never touch stock.
_STOCK_SIGN = {"sell": -1, "buy": +1, "gold_in": +1, "gold_out": -1}


def _deltas(kind, total, w750, direction=1, qty=0.0):
    """Turn a kind plus its magnitudes into the three signed deltas.

    Kept in one function on purpose. Sign errors in a multi-book system are
    silent — the totals still add up, they are just wrong about who owes whom —
    so there is exactly one place where a sign is decided, and it is tested.

    The caller decides WHETHER a book moves; this decides only which way. A
    sale that was handed over on the spot passes w750=0 and qty=0 and moves
    money alone; the same sale left undelivered passes the weight, and the
    customer walks out owed it.
    """
    money = gold = pend = 0.0
    if kind == "sell":            # goods out (or owed out), they owe us money
        money = +total
        gold = -w750
        pend = -qty
    elif kind == "buy":           # goods in (or owed in), we owe them money
        money = -total
        gold = +w750
        pend = +qty
    elif kind == "money_in":      # they paid us
        money = -total
    elif kind == "money_out":     # we paid them
        money = +total
    elif kind == "gold_in":       # goods arrived on their account
        gold = -w750
        pend = -qty
    elif kind == "gold_out":      # goods left to them
        gold = +w750
        pend = +qty
        # …and the سود on that delivery, if it was agreed in money rather than
        # in extra grams. A weight profit is already inside `w750`.
        money = +total
    elif kind == "discount":      # a balance written off, either way round
        # +1 is a discount GIVEN: whatever they owed drops toward zero, and the
        # shop is out that much. −1 is one RECEIVED and the mirror of it.
        money = -total * direction
        gold = -w750 * direction
        pend = -qty * direction
    elif kind == "settle":        # goods become money, or the reverse
        if qty and w750 and not total:
            pend = -qty * direction
            gold = +w750 * direction
            money = 0.0
        else:
            gold = -w750 * direction
            pend = -qty * direction
            money = +total * direction
    elif kind == "transfer":      # a حواله half: one side −A, the other +A
        money = total * direction
        gold = w750 * direction
        pend = qty * direction
    elif kind == "expense":       # shop money leaves
        money = +total
    elif kind == "income":        # shop money arrives
        money = -total
    elif kind == "damage":
        # «ضرر» — a charge worked out from a weight or a quantity and settled
        # in money alone. The metal it was computed on never moves, so the
        # weight and the third book are deliberately left where they are;
        # `direction` is +1 when the shop is owed the damage and −1 when it
        # owes it (see `DAMAGE_SIDES`).
        money = +total * direction
    elif kind in ("adjust", "open"):
        # Both are a POSITION stated directly rather than a trade to be worked
        # out: positive money means they owe us, and the weight is already
        # grams of 750 because that is what both forms ask for.
        money = total
        gold = w750
        pend = qty
    return rm(money), r3(gold), r3(pend)


#: How many stones one entry may carry. A ring with a زمرد and eight
#: برلیان is four or five lines at most; a hundred is a paste error.
GEMS_MAX = 12


def _gem_rows(body):
    """The stones the client sent, in one shape.

    Two spellings arrive here: `gems: [{item_id, qty, unit}, …]` from the form
    as it is today, and the flat `gem_item_id/gem_qty/gem_unit` trio that
    every caller wrote before stones could be counted — the invoice reader,
    the importer, and any row being re-saved by an older tab. Both mean the
    same thing and neither is privileged.
    """
    raw = body.get("gems")
    if isinstance(raw, (list, tuple)):
        out = []
        for g in raw[:GEMS_MAX]:
            if not isinstance(g, dict):
                continue
            if not _i(g.get("item_id") or g.get("gem_item_id")):
                continue
            out.append({"item_id": _i(g.get("item_id") or g.get("gem_item_id")),
                        "qty": _f(g.get("qty", g.get("gem_qty"))),
                        "unit": _s(g.get("unit", g.get("gem_unit")), 4)})
        return out
    if _i(body.get("gem_item_id")):
        return [{"item_id": _i(body.get("gem_item_id")),
                 "qty": _f(body.get("gem_qty")),
                 "unit": _s(body.get("gem_unit"), 4)}]
    return []


def _prepare_gems(owner, body, kind, trade):
    """Validate/freeze the stones on one entry; client values are never trusted.

    Returns a LIST — empty for an entry with no stone. Prices are frozen the
    way they always were: a row being re-saved keeps the price its stone was
    written at, because a ring sold in Farvardin is not repriced by editing
    its note in Mordad.
    """
    asked = _gem_rows(body)
    if not asked:
        return []
    # آبشده is a BAR. Whatever the stone was set in went into the pot long
    # before this row was written, so a stone box on an آبشده entry was one
    # more thing to leave empty — Mohsen: «حذف گزینهٔ نگین از بخش آبشده».
    if trade == "melted":
        raise GoldError("آبشده نگین ندارد.")
    physical = ((kind in ("buy", "sell") and trade in ("item", "scrap"))
                or (kind in ("gold_in", "gold_out")
                    and trade in ("item", "gold", "scrap")))
    if not physical:
        raise GoldError("نگین فقط همراه طلای فیزیکی ثبت می‌شود.")
    # The price a stone was already written at, keyed the way it is matched:
    # same stone, same unit. `_old_gems` is what `update_txn` hands over.
    frozen = {}
    for g in (body.get("_old_gems") or []):
        iid = _i(g.get("item_id") or g.get("gem_item_id"))
        unit = _s(g.get("unit", g.get("gem_unit")), 4)
        price = _f(g.get("unit_price", g.get("gem_unit_price")))
        if iid and price > 0:
            frozen[(iid, unit)] = price
    out, seen = [], set()
    for g in asked:
        iid, qty, unit = g["item_id"], g["qty"], g["unit"]
        if not math.isfinite(qty) or qty <= 0 or unit not in ("g", "ct"):
            raise GoldError("مقدار نگین باید مثبت و با واحد گرم یا قیراط باشد.")
        # The same stone twice is one line typed twice, and it would take the
        # shelf down by both. Asking for it to be one line is the fix a
        # shopkeeper can act on.
        if iid in seen:
            raise GoldError("یک نگین دو بار در همین ثبت آمده؛ "
                            "مقدارها را در یک ردیف جمع کن.")
        seen.add(iid)
        row = db().execute(
            "SELECT * FROM gs_item WHERE id=? AND owner=? AND cls='gem'",
            (iid, owner)).fetchone()
        if not row:
            raise GoldError("این نگین پیدا نشد.")
        unit_price = frozen.get((iid, unit))
        if not unit_price:
            per = _f(row["unit_price"])
            unit_price = (per if row["measure_unit"] == unit
                          else (per * .2 if unit == "ct" else per * 5))
        if kind in ("buy", "sell") and unit_price <= 0:
            raise GoldError("برای «%s» قیمت معتبر ثبت کن." % row["name"])
        out.append({
            "item_id": iid,
            "label": row["name"] + (" — کد " + row["code"] if row["code"] else ""),
            "qty": qty, "unit": unit,
            "weight": qty * (.2 if unit == "ct" else 1),
            "unit_price": unit_price, "value": rm(qty * unit_price)})
    return out


def _gem_summary(gems):
    """The seven `gem_*` columns, from the list.

    The first stone's identity, and the TOTALS for weight and money. Kept so
    that every reader written before stones could be counted — the customer
    card, the شرح line, the item index — still answers correctly for the
    common single-stone row, and answers «a stone, worth this much» rather
    than nothing for the rest.
    """
    if not gems:
        return {"gem_item_id": None, "gem_label": "", "gem_qty": 0.0,
                "gem_unit": "", "gem_weight": 0.0, "gem_unit_price": 0.0,
                "gem_value": 0.0}
    first = gems[0]
    return {"gem_item_id": first["item_id"],
            "gem_label": " + ".join(g["label"] for g in gems),
            "gem_qty": first["qty"], "gem_unit": first["unit"],
            "gem_weight": r3(sum(g["weight"] for g in gems)),
            "gem_unit_price": first["unit_price"],
            "gem_value": rm(sum(g["value"] for g in gems))}


def _write_gems(conn, owner, tid, gems):
    conn.execute("DELETE FROM gs_txn_gem WHERE txn_id=?", (int(tid),))
    for i, g in enumerate(gems or []):
        conn.execute(
            "INSERT INTO gs_txn_gem(owner,txn_id,seq,item_id,label,qty,unit,"
            "weight,unit_price,value) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (owner, int(tid), i, g["item_id"], g["label"], g["qty"],
             g["unit"], g["weight"], g["unit_price"], g["value"]))


def read_gems(conn, tid):
    """The stones on one stored entry, newest shape first.

    Falls back to the row's own `gem_*` columns for an entry the migration has
    not reached — a half-migrated database must not lose a stone.
    """
    rows = [dict(r) for r in conn.execute(
        "SELECT item_id,label,qty,unit,weight,unit_price,value "
        "FROM gs_txn_gem WHERE txn_id=? ORDER BY seq, id", (int(tid),))]
    return rows


def _gems_of_row(conn, row):
    gems = read_gems(conn, row["id"])
    if gems or not _i(_key(row, "gem_item_id")):
        return gems
    return [{"item_id": _i(row["gem_item_id"]), "label": _key(row, "gem_label", ""),
             "qty": _f(_key(row, "gem_qty")), "unit": _key(row, "gem_unit", ""),
             "weight": _f(_key(row, "gem_weight")),
             "unit_price": _f(_key(row, "gem_unit_price")),
             "value": _f(_key(row, "gem_value"))}]


def _attach_gems(conn, rows):
    """Hang each row's stones on it, in ONE query for the whole list."""
    ids = [r["id"] for r in rows if r.get("id")]
    if not ids:
        return rows
    by_txn = {}
    # SQLite's parameter ceiling is 999 by default and a day's log can be
    # longer than that, so the list is asked for in bites.
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        for g in conn.execute(
                "SELECT txn_id,item_id,label,qty,unit,weight,unit_price,value "
                "FROM gs_txn_gem WHERE txn_id IN (%s) ORDER BY seq, id"
                % ",".join("?" * len(chunk)), chunk):
            by_txn.setdefault(g["txn_id"], []).append(dict(g))
    for r in rows:
        r["gems"] = by_txn.get(r["id"]) or (
            [{"item_id": _i(r.get("gem_item_id")),
              "label": r.get("gem_label") or "",
              "qty": _f(r.get("gem_qty")), "unit": r.get("gem_unit") or "",
              "weight": _f(r.get("gem_weight")),
              "unit_price": _f(r.get("gem_unit_price")),
              "value": _f(r.get("gem_value"))}]
            if _i(r.get("gem_item_id")) else [])
    return rows


def _apply_gem_stock(conn, owner, kind, delivered, gems, factor=1):
    """Move every stone on an entry on or off the shelf."""
    if not gems:
        return
    if kind in ("buy", "sell") and not delivered:
        return
    sign = _STOCK_SIGN.get(kind, 0) * factor
    if not sign:
        return
    for g in gems:
        iid, weight = _i(g.get("item_id")), _f(g.get("weight"))
        if not iid or not weight:
            continue
        conn.execute("UPDATE gs_item SET weight=weight+? WHERE id=? "
                     "AND owner=? AND cls='gem'", (sign * weight, iid, owner))


def _assert_gem_stock(conn, owner, ids):
    for iid in {int(x) for x in ids if x}:
        row = conn.execute("SELECT name,weight FROM gs_item WHERE id=? AND owner=? AND cls='gem'", (iid, owner)).fetchone()
        if not row:
            raise GoldError("این نگین پیدا نشد.")
        if _f(row["weight"]) < -0.0005:
            raise GoldError("«%s» موجودی کافی ندارد." % row["name"])


def _prepare_txn(owner, body, fresh_tracker=None):
    """Everything a row needs, computed but not yet written.

    Shared by insert and update so an edited entry goes through exactly the
    same arithmetic as a new one — the alternative is two code paths that
    drift, and the edit path is the one nobody re-checks.
    """
    kind = _s(body.get("kind"), 16)
    if kind not in KINDS:
        raise GoldError("نوع تراکنش مشخص نیست.")

    # ── تبدیل تعهد سکه به وزن طلا ──────────────────────────────────────────
    # A coin owed becomes the gold WEIGHT that coin is made of, and nothing
    # else happens. No price is looked up, no rate is frozen onto the row and
    # not a rial moves — the coin book empties into the weight book and the
    # money book is not part of the sentence. Flagged here, at the top, so
    # every branch below can stay out of the way of it: the derived «تسویه»
    # total further down used to price the equivalent weight at the coin's
    # own rate, which turned a metal-for-metal restatement into a cash
    # settlement AND flipped the weight to the wrong side of the ledger.
    conv_to_gold = kind == "settle" and bool(
        body.get("to_gold") or body.get("target") == "gold")

    day = _day(body.get("day"))
    st = settings(owner)
    # A scale reads milligrams. Three decimals is the unit of a weight in this
    # ledger — see `to750` — so the raw gram figure is held to it too: a box
    # that was filled by dividing an amount by a rate arrives with fifteen
    # digits, and every اجرت-per-gram and every موجودی row after it would
    # inherit them.
    weight = r3(_f(body.get("weight")))
    purity = _f(body.get("purity"), st.get("purity", 750)) or 750
    # عیار واقعی — what the metal assays at, as opposed to the عیار the deal
    # was struck at. Only ever ABOVE the deal: a shop takes 750 gold at 740 to
    # leave itself room for the furnace, never the other way round, and a
    # `purity_real` below `purity` is a transposed pair of boxes rather than a
    # trade. It is dropped when equal so the common row stays the old shape.
    # ── آبشدهٔ شرطی ─────────────────────────────────────────────────────────
    # «بعضی آبشده‌ها که تازه از آزمایشگاه آمده‌اند هنوز عیارشان مشخص نیست.» The
    # bar is real, its weight is real, and its عیار is a placeholder — ۷۵۰ —
    # until the lab answers. Only آبشده has the question; nothing else on this
    # form is ever carried at a number nobody has measured.
    conditional = 1 if (_s(body.get("trade"), 12) == "melted"
                        and body.get("conditional")) else 0
    if conditional and "purity" not in body:
        purity = BASE_PURITY
    purity_real = _f(body.get("purity_real"))
    if purity_real and purity_real < purity - 0.0005:
        raise GoldError(
            "عیار واقعی (%s) از عیار خرید (%s) کمتر است — جایشان عوض نشده؟"
            % (_q(purity_real), _q(purity)))
    if abs(purity_real - purity) < 0.0005:
        purity_real = 0.0
    unit = _s(body.get("unit"), 24)
    picked_item = None
    if _i(body.get("item_id")):
        picked_item = db().execute(
            "SELECT cls,unit,purity FROM gs_item WHERE id=? AND owner=?",
            (_i(body.get("item_id")), owner)).fetchone()
        if picked_item and picked_item["cls"] == "silver" and not unit:
            unit = _s(picked_item["unit"], 24)
    trade = _s(body.get("trade"), 12)
    if trade not in TRADES:
        # An entry with a unit is about that unit; everything else is an
        # invoice, which is what every row written before today was.
        row_unit = unit_item(owner, unit) if unit.startswith("item:") else None
        if row_unit and row_unit.get("cls") == "coin":
            trade = "coin"
        elif row_unit and row_unit.get("cls") == "silver":
            trade = "silver"
        else:
            trade = ("coin" if unit.startswith("coin:")
                     else "currency" if unit.startswith("cur:")
                     else "silver" if (unit == SILVER_UNIT or is_silver_unit(unit))
                     # A row picked off the نقره shelf says what it is: the
                     # shelf class IS the classification, and asking the
                     # shopkeeper to state it a second time was the whole bug.
                     else "silver" if item_cls(owner, body.get("item_id")) == "silver"
                     else "item")
    if trade in ("gold", "melted", "scrap"):
        unit = ""
    if trade == "silver":
        unit = silver_unit(unit)
        if unit not in SILVER_UNITS:
            raise GoldError("نوع نقره را انتخاب کن: 925، 995 یا 999.9.")
        purity = silver_purity(unit)
        purity_real = 0.0
    if trade in ("coin", "currency") and not unit:
        raise GoldError("مشخص کن سکه یا ارز کدام است.")

    # ── عیارِ برداشتِ سکه ────────────────────────────────────────────────────
    # The same two numbers شکسته has, said about a coin: `purity` is what the
    # deal was struck at and `purity_real` is what the coin actually is. The
    # SHELF is never touched by either — a coin row's weight and عیار are the
    # coin's own specification and the بیلان weighs the shop's metal with them
    # — so this only ever changes what a count is worth in grams, on the day
    # somebody asks (see `convert_coin_to_gold`).
    #
    # A coin trade carries no weight at all (`w750` is zero for every unit
    # trade), so nothing here can move a gram by accident; it is recorded so
    # the receipt, the edit form and the conversion can all say the same
    # number.
    # Only the four kinds that ARE a coin deal — the ones whose form offers
    # the box. `adjust`, `settle` and the rest are internal movements that
    # never struck a عیار with anybody, and second-guessing the number they
    # happen to carry would refuse writes nobody made.
    if (trade == "coin" and unit
            and kind in ("sell", "buy", "gold_in", "gold_out")):
        coin_row = unit_item(owner, unit) if unit.startswith("item:") else None
        own = _f(coin_row.get("purity")) if coin_row else _f(
            (COINS.get(unit[5:]) or {}).get("purity")
            if unit.startswith("coin:") else 0)
        if own:
            # Silence means «at its own عیار» — which is what every coin row
            # written before this box existed meant, and what an importer or
            # an older tab still means today.
            if "purity" not in body:
                purity = own
            if purity > own + 0.0005:
                raise GoldError(
                    "عیار برداشت (%s) از عیار خودِ سکه (%s) بیشتر است — "
                    "جایشان عوض نشده؟" % (_q(purity), _q(own)))
            purity_real = own if abs(own - purity) > 0.0005 else 0.0

    count = _f(body.get("count"))
    unit_price = _f(body.get("unit_price"))
    rate_given = "rate" in body
    rate = _f(body.get("rate"))

    if conv_to_gold:
        # Deliberately no `unit_price_of` call: the conversion uses the coin's
        # intrinsic metal and must not depend on today's market at all.
        rate = 0.0
        unit_price = 0.0
    elif trade in ("coin", "currency"):
        # For coin and currency trades, the rate is the transaction's unit price.
        # It must NEVER inherit the 18k gold rate.
        if unit_price > 0:
            rate = unit_price
        elif not rate and count > 0 and _f(body.get("total")):
            rate = abs(_f(body.get("total"))) / count
        elif not rate and unit:
            rate = unit_price_of(unit, st, rate_row_for(owner, day), owner)
        unit_price = rate
    elif trade == "silver":
        if not rate and unit_price > 0:
            rate = unit_price
        if not rate:
            rate = unit_price_of(unit, st, rate_row_for(owner, day), owner)
    elif trade in ("item", "gold", "melted", "scrap") or weight > 0:
        if _f(body.get("mesghal")):
            rate = gram18_from_mesghal(_f(body.get("mesghal")))
        elif not rate and not (kind == "gold_out" and rate_given):
            rate = rate_for(owner, day)
    else:
        # Pure money or opening balance entries have no commodity rate.
        if not rate_given:
            rate = 0.0

    item_id = _i(body.get("item_id")) or None
    # ── پولی، یا نه ─────────────────────────────────────────────────────────
    # There used to be a «تحویل دادم / ندادم» box on the form AND a «پولی»
    # trade mode, and the two said the same thing twice: both ended with the
    # money and the weight on the customer's card and nothing off the shelf.
    # So the question is asked ONCE now, and it is asked as the شش عمل Mohsen
    # named — خرید / فروش move goods, خرید پولی / فروش پولی do not:
    #
    #   `cash=1`  →  no جنس moves, at all, in any trade mode.
    #   `cash=0`  →  the جنس moves, and the entry may not be written until it
    #                says WHICH — a فروش with nothing leaving the shop was the
    #                hole every «موجودی درست نیست» ended up in.
    #
    # `delivered` is still the stored column, because every row ever written is
    # in that language and a receipt from last month has to keep meaning what
    # it said. It is simply no longer a THIRD choice anybody makes.
    physical_kind = kind in ("sell", "buy", "gold_in", "gold_out")
    if kind in ("sell", "buy"):
        if "cash" in body or "money_only" in body:
            cash = bool(body.get("cash") or body.get("money_only"))
        else:
            # A plain buy/sell is physical by definition.  Only an explicit
            # ``cash``/``money_only`` flag may suppress shelf movement.  The
            # old fallback ran before auto_item(), so a normal currency trade
            # with a perfectly specific unit was silently misread as پولی.
            cash = False
    else:
        # ورود و خروج جنس are the metal actually moving; that IS the kind.
        cash = False

    if kind in ("sell", "buy") and cash:
        delivered = 0
        # …so no shelf may move with it either. A unit trade keeps its
        # ATTACHMENT though — «کدام سکه» is what the promise is denominated
        # in, and without it «بیشتر از موجودی نفروش» has nothing to count
        # against. `_apply_stock` returns early on an undelivered sale, so the
        # attachment can never move a coin.
        item_id = auto_item(owner, unit) if unit else None
    elif physical_kind:
        delivered = 1
        if kind in ("sell", "buy", "gold_in", "gold_out") and not cash:
            if not _i(body.get("customer_id")):
                raise GoldError("این تراکنش باید به یک مشتری وصل باشد.")
            if _f(body.get("weight")) <= 0 and trade not in ("coin", "currency"):
                raise GoldError("وزن را بنویس.")
        if trade == "melted":
            # The reason آبشده is not just «پولی» با دو extra boxes: the bar is
            # in the hand. It always lands on a pile, and it makes its own if
            # it has to, so the entry can never be a weight that exists on a
            # customer's card and nowhere on the shelf.
            if not item_id:
                fresh = _s(body.get("new_item"), 80)
                if kind == "gold_in" and not fresh and ("item_id" in body or "new_item" in body):
                    raise GoldError("جنس را انتخاب کن یا اسم قطعهٔ تازه را بنویس.")
                item_id, is_fresh = melted_item(owner, fresh or _s(body.get("pile"), 80), purity,
                                                _s(body.get("tag"), 40),
                                                _s(body.get("lab"), 60),
                                                create=kind in ("buy", "gold_in"),
                                                conditional=conditional,
                                                return_created=True,
                                                disallow_existing=bool(kind == "gold_in" and fresh))
                if is_fresh and fresh_tracker is not None:
                    fresh_tracker.append(item_id)
            # …and once the pile is known, IT decides. «شرطی» is a fact about
            # the bar on the shelf, not about the sentence that moved it, so an
            # entry onto a قطعی pile is قطعی whatever the form happened to say.
            shelf_cond = db().execute(
                "SELECT conditional FROM gs_item WHERE id=? AND owner=?",
                (item_id, owner)).fetchone() if item_id else None
            if shelf_cond is not None:
                conditional = 1 if int(_key(shelf_cond, "conditional") or 0) else 0
        elif trade == "scrap":
            # Broken gold is in the hand too — that is the entire difference
            # between «شکسته خریدم» and a پولی deal — so it lands in the pot
            # the moment it is written, and the pot opens itself on the first
            # bracelet.
            if not item_id:
                fresh = _s(body.get("new_item"), 80)
                item_id, is_fresh = scrap_item(owner, fresh or _s(body.get("pile"), 80),
                                               create=kind in ("buy", "gold_in"),
                                               return_created=True,
                                               disallow_existing=bool(kind == "gold_in" and fresh))
                if is_fresh and fresh_tracker is not None:
                    fresh_tracker.append(item_id)
        elif not item_id:
            # A brand-new piece may be named right here. «امیر بهم یک النگو
            # داده» must not begin with a trip to the موجودی tab — that lesson
            # was learned for آبشده and it is the same lesson.
            fresh = _s(body.get("new_item"), 80)
            if fresh:
                # …and it may say which folder it belongs in while it is being
                # named. «گردنبند قلب از علی» goes into «گردنبند» as its own
                # piece — the folder is where it is filed, never what it is.
                item_id, is_fresh = _named_item(owner, fresh, trade, purity, unit,
                                                create=kind in ("buy", "gold_in"),
                                                folder_id=body.get("new_folder_id"),
                                                return_created=True)
                if is_fresh and fresh_tracker is not None:
                    fresh_tracker.append(item_id)
            elif unit:
                # The coin types were entered once; a trade in one of them
                # knows which pile it belongs to without anybody choosing.
                item_id = auto_item(owner, unit)
    else:
        delivered = 1 if (body.get("delivered") or item_id) else 0

    # نقره only ever moves on a نقره shelf. Without this a silver weight
    # could be poured onto a gold row, where it would be counted as gold
    # forever — the type detection has to be RIGHT, not merely permissive.
    # A row the SHOPKEEPER picked is a mistake worth saying out loud; one
    # `auto_item` guessed is simply the wrong guess, so it is dropped and the
    # entry stays a نقره obligation with no shelf behind it.
    if trade == "silver" and item_id and item_cls(owner, item_id) != "silver":
        if _i(body.get("item_id")) == item_id:
            raise GoldError("این قطعه نقره نیست؛ از قفسهٔ نقره انتخاب کن.")
        item_id = None
    if trade == "silver" and item_id:
        shelf = db().execute("SELECT unit FROM gs_item WHERE id=? AND owner=?",
                             (item_id, owner)).fetchone()
        if not shelf or _s(shelf["unit"], 24) != unit:
            raise GoldError("نوع نقرهٔ تراکنش با موجودی انتخاب‌شده یکی نیست.")
    if trade == "currency" and item_id:
        shelf = db().execute("SELECT cls,unit FROM gs_item WHERE id=? AND owner=?",
                             (item_id, owner)).fetchone()
        if not shelf or shelf["cls"] != "currency" or shelf["unit"] != unit:
            raise GoldError("نوع ارز تراکنش با موجودی انتخاب‌شده یکی نیست.")

    # ── «بدون جنس، ثبت نمی‌شود» ─────────────────────────────────────────────
    # The rule the whole restructuring exists for. خرید، فروش، ورود and خروج
    # are the جنس moving; if nothing on the shelf moved, nothing happened, and
    # a row that books the money and leaves the shelf untouched is exactly how
    # a موجودی drifts away from the counter without a single visible mistake.
    # The way out is named in the refusal, because there IS a legitimate trade
    # with no goods in it and it has its own two buttons now.
    if physical_kind and not cash and not item_id:
        if unit:
            # The unit named a pile that this ledger has never opened. Saying
            # «جنس را انتخاب کن» there is useless — there is nothing on the
            # form to choose from, and what is actually missing is a shelf.
            raise GoldError(
                "«%s» هنوز توی موجودی‌ات نیست؛ اول در موجودی واردش کن، یا اگر "
                "جنسی جابه‌جا نمی‌شود «پولی» را بزن." % unit_fa(unit, owner))
        raise GoldError(
            "جنس را انتخاب کن — بدون جابه‌جایی جنس، «خرید پولی» یا «فروش پولی» "
            "را بزن."
            if kind in ("sell", "buy")
            else "جنس را انتخاب کن؛ ورود و خروج یعنی جنس جابه‌جا شده.")

    wage_kind = _s(body.get("wage_kind"), 8) or "pct"
    if wage_kind not in ("pct", "fixed", "gram"):
        wage_kind = "pct"
    wage_val = _f(body.get("wage_val"))
    profit_pct = _f(body.get("profit_pct"))
    vat_pct = _f(body.get("vat_pct"))
    # ── the shelf's own price list ──────────────────────────────────────────
    # «وقتی داخل موجودی روی یک جنس کلیک می‌کنی و اجرت و سود و مالیاتش را وارد
    # می‌کنی، این درصدها پیش‌فرضِ درصدهای فروش است.» So a sale that says
    # nothing about its اجرت is not a sale at zero اجرت — it is a sale at the
    # price this piece is listed at. A number the client DID send always wins;
    # this only fills a silence.
    if kind in ("sell", "gold_out") and item_id and not (
            "wage_val" in body or "profit_pct" in body
            or (kind != "gold_out" and "vat_pct" in body)):
        listed = db().execute(
            "SELECT sale_wage_kind, sale_wage_val, sale_profit_pct, "
            "sale_vat_pct FROM gs_item WHERE id=? AND owner=?",
            (item_id, owner)).fetchone()
        if listed and (_f(_key(listed, "sale_wage_val"))
                       or _f(_key(listed, "sale_profit_pct"))
                       or _f(_key(listed, "sale_vat_pct"))):
            wage_kind = _s(_key(listed, "sale_wage_kind", "pct"), 8) or "pct"
            wage_val = _f(_key(listed, "sale_wage_val"))
            profit_pct = _f(_key(listed, "sale_profit_pct"))
            vat_pct = _f(_key(listed, "sale_vat_pct"))
    # Goods deliveries never carry VAT, including stale clients and shelf defaults.
    if kind == "gold_out":
        vat_pct = 0.0
    # تخفیف, and only on the way OUT: a discount is something a shop GIVES.
    disc_pct = _f(body.get("disc_pct")) if kind in ("sell", "gold_out") else 0.0
    disc_amt = _f(body.get("disc_amt")) if kind in ("sell", "gold_out") else 0.0
    if disc_pct < 0:
        disc_pct = 0.0
    if disc_amt < 0:
        disc_amt = 0.0
    disc_val = 0.0

    # How much of the thing this entry is about, in the thing's own measure.
    qty = unit_qty(unit, weight, purity, count) if unit else 0.0

    if kind in ("sell", "buy"):
        if trade in ("coin", "currency"):
            calc = invoice(0, 750, 0, wage_kind, wage_val, profit_pct, vat_pct,
                           count, unit_price, disc_pct, disc_amt,
                           wage_weight=count)
        elif trade == "silver":
            # Priced per gram of PURE silver, so two bags at different عیار
            # are comparable and «قیمت گرم» means one thing. The اجرت, when it
            # is per gram, is charged on the piece the customer is holding —
            # nobody quotes «هزار تومان روی هر گرم خالص».
            calc = invoice(0, 750, 0, wage_kind, wage_val, profit_pct, vat_pct,
                           weight, rate, disc_pct, disc_amt, wage_weight=weight)
        else:
            # ── مبلغ، دقیقاً همان مبلغ ──────────────────────────────────
            # «وقتی داخل قیمت کل می‌نویسیم ۵٬۰۰۰٬۰۰۰، دیگر نباید بابت رقم
            # چهارمِ اعشارِ وزن هشت هزار تومان کم و زیاد کنی.» The form's
            # «مبلغ کل» box arrives here as `amount`, and when it carries a
            # number it IS the metal money — see `invoice`'s `base`.
            calc = invoice(weight, purity, rate, wage_kind, wage_val,
                           profit_pct, vat_pct, count, unit_price,
                           disc_pct, disc_amt,
                           base=_f(body.get("amount")) or None)
        total = calc["total"]
        # An explicit total always wins: a shopkeeper rounding «۴۸ و ۳۰۰» down
        # to «۴۸ million even» is normal, and the software must not argue.
        if _f(body.get("total")):
            total = _f(body.get("total"))
        gold_value, wage_amt = calc["gold_value"], calc["wage"]
        profit_amt, vat_amt = calc["profit"], calc["vat"]
        disc_val = calc["discount"]
        w750 = (calc["w750"]
                if trade in ("item", "gold", "melted", "scrap") else 0.0)
    else:
        total = _f(body.get("total")) or _f(body.get("amount"))
        to_gold = bool(body.get("to_gold") or body.get("target") == "gold")
        if conv_to_gold:
            total = 0.0
        if to_gold:
            w750 = r3(_f(body.get("gold_weight"))) or to750(weight, purity)
        else:
            w750 = to750(weight, purity) if not unit else 0.0
        gold_value = wage_amt = profit_amt = vat_amt = 0.0
        if kind == "gold_out":
            # تخفیف on a خروج speaks the same unit the سود did. A percentage
            # markup lives on the WEIGHT, so a percentage discount comes off
            # the percentage — «۳ درصد می‌گرفتم، ۱ درصد کمتر گرفتم». A rial
            # discount only means anything where there is a rial leg.
            if disc_pct:
                profit_pct = max(0.0, profit_pct - disc_pct)
            if trade in ("gold", "melted", "scrap"):
                if profit_pct:
                    w750_dec = (Decimal(str(w750)) * (Decimal("1") + Decimal(str(profit_pct)) / Decimal("100"))).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                    w750 = float(w750_dec)
                total = 0.0
                profit_amt = 0.0
                disc_val = 0.0
            else:
                # Both percentages apply to the same base; never compound them.
                weight_pct = profit_pct + (wage_val if trade == "item" and wage_kind == "pct" else 0.0)
                if weight_pct:
                    w750 = float((Decimal(str(w750)) * (Decimal("1") + Decimal(str(weight_pct)) / Decimal("100"))).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
                profit_amt = _f(body.get("profit_amt")) or total
                if disc_amt:
                    disc_val = min(disc_amt, abs(profit_amt))
                    profit_amt -= disc_val if profit_amt >= 0 else -disc_val
                total = profit_amt
        elif kind == "gold_in":
            if trade in ("gold", "melted", "scrap"):
                if profit_pct:
                    w750_dec = (Decimal(str(w750)) * (Decimal("1") + Decimal(str(profit_pct)) / Decimal("100"))).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                    w750 = float(w750_dec)
                total = 0.0
                profit_amt = 0.0
            else:
                if trade == "item" and wage_kind == "pct" and wage_val:
                    w750 = float((Decimal(str(w750)) * (Decimal("1") + Decimal(str(wage_val)) / Decimal("100"))).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
        elif kind == "settle":
            if conv_to_gold:
                # Coin → weight is not a تسویه to money: leaving `total` at
                # zero is what lets `_deltas` take its metal-for-metal branch.
                total = 0.0
                gold_value = 0.0
            elif not total:
                # Weight turning into money: the amount is derived unless given.
                total = w750 * rate
                gold_value = total

    gems = _prepare_gems(owner, body, kind, trade)
    gem = _gem_summary(gems)
    if gems and kind in ("sell", "buy"):
        # Explicit totals are intentional manual overrides; otherwise every
        # stone is a separate, exactly-once base line.
        if not _f(body.get("total")):
            total += gem["gem_value"]

    # ── …و اگر فقط «مبلغ نهایی» نوشته شده باشد ─────────────────────────────
    # The same rule from the other end. When a metal invoice states its total
    # by hand, the breakdown under it has to ADD UP to that total: the metal
    # leg is whatever is left after اجرت، سود and مالیات. Leaving it derived
    # from the rounded weight is what put a `gold_value` of ۴٬۹۹۱٬۹۲۰ under a
    # total of ۵٬۰۰۰٬۰۰۰ — eight thousand toman that belonged to nobody.
    # Only ever for a row that really has metal in it; a money-only sale has
    # no metal leg to reconcile.
    if (kind in ("sell", "buy") and not _f(body.get("amount"))
            and _f(body.get("total")) and w750 > 0.0005
            and trade in ("item", "gold", "melted", "scrap")):
        metal = total - (wage_amt + profit_amt + vat_amt) - _f(gem["gem_value"])
        if metal > 0:
            gold_value = rm(metal)

    # What actually lands on the customer's books. A delivered sale owes
    # nothing in kind — the goods are already in their hand.
    ledger_w750 = 0.0 if (delivered and kind in ("sell", "buy")) else w750
    ledger_qty = 0.0 if (delivered and kind in ("sell", "buy")) else qty
    direction = -1 if body.get("reverse") else 1
    money, gold, pend = _deltas(kind, total, ledger_w750, direction, ledger_qty)

    cust = _i(body.get("customer_id")) or None
    bank_id = _i(body.get("bank_id")) or None
    cat_id = _i(body.get("cat_id")) or None
    peer_id = _i(body.get("peer_id")) or None
    peer_kind = _s(body.get("peer_kind"), 8)
    if kind in ("sell", "buy", "money_in", "money_out", "gold_in",
                "gold_out", "settle", "discount", "open", "damage") and not cust:
        raise GoldError("این تراکنش باید به یک مشتری وصل باشد.")
    # A حواله half now lands on whichever kind of account it belongs to: a
    # customer, a bank, or an expense/income folder.
    if kind == "transfer" and not (cust or bank_id or cat_id):
        raise GoldError("هر دو طرف حواله را انتخاب کن.")
    if kind in ("expense", "income") and not cat_id:
        raise GoldError("دسته را انتخاب کن.")
    # Money that moved and cannot say through WHAT is money that has to be
    # hunted for at the end of the month. A دریافت or a پرداخت always went
    # through the till or through a card, so the account is not optional.
    if kind in ("money_in", "money_out") and not bank_id:
        raise GoldError("حساب را انتخاب کن — پول از یک حساب یا از صندوق "
                        "جابه‌جا شده.")

    # Ids in the body are numbers a client chose. Without an owner check they
    # would be stored as-is and the JOINs below would then print another
    # shop's names onto this one. Refuse a foreign id rather than keep it.
    conn = db()

    def _must_own(table, iid, missing):
        if not iid:
            return None
        hit = conn.execute(
            "SELECT id FROM %s WHERE id=? AND owner=?" % table,
            (int(iid), owner)).fetchone()
        if not hit:
            raise GoldError(missing)
        return int(hit["id"])

    if cust:
        cust = _must_own("gs_customer", cust, "این مشتری پیدا نشد.")
    if bank_id:
        bank_id = _must_own("gs_bank", bank_id, "این حساب پیدا نشد.")
    if cat_id:
        cat_id = _must_own("gs_cat", cat_id, "این پوشه پیدا نشد.")
    if peer_id and peer_kind == "customer":
        peer_id = _must_own("gs_customer", peer_id, "این مشتری پیدا نشد.")
    # item_id from the body — not one melted_item/scrap_item/auto_item just
    # created, those already belong to this owner.
    wanted_item = _i(body.get("item_id")) or None
    if wanted_item and item_id == wanted_item:
        item_id = _must_own("gs_item", item_id, "این جنس پیدا نشد.")

    if kind == "open":
        # Amounts come from the registration form (signed). Weight is not a
        # delivery; the gold column of the ledger is the whole story.
        if "open_money" in body:
            money = rm(_f(body.get("open_money")))
        if "open_gold" in body:
            gold = r3(_f(body.get("open_gold")))
        weight = 0.0
        purity = 0.0
        purity_real = 0.0
        item_id = None
        delivered = 0
        trade = ""
        # ── و سکه و ارزی که از قبل بابتش طلبکار یا بدهکار است ───────────
        # An opening balance in KIND is the third book stated directly, the
        # same way the money and the weight are: `pend` carries it, positive
        # means «he owes us», and no shelf moves because nothing has been
        # handed over — this is a position, not a trade. A row without
        # `open_unit` is the plain افتتاحیه every customer has always had.
        open_unit = _s(body.get("open_unit"), 24)
        unit = open_unit
        pend = r3(_f(body.get("open_qty"))) if open_unit else 0.0
        title_open = _s(body.get("title"), 120) or "افتتاحیه"
    elif (kind in ("settle", "damage", "discount", "transfer")
          or "_is_edit" in body or body.get("_server_title")):
        # The «شرح» box left the forms on 2026-09-14 and this rule came with
        # it — but a حواله's title was never typed: `_write_transfer` writes
        # «حواله به فلانی» / «حواله از فلانی» itself, and the investment
        # settlement names its two rows the same way. Blanking those left
        # every حواله since then reading just «حواله» in گردش حساب.
        title_open = _s(body.get("title"), 120)
    else:
        title_open = ""

    return {
        "kind": kind, "day": day, "customer_id": cust,
        "bank_id": bank_id,
        "cat_id": cat_id,
        "item_id": item_id,
        "title": title_open,
        "money": money, "gold": gold, "pend": pend,
        "unit": unit, "trade": trade, "delivered": delivered,
        "link": _s(body.get("link"), 40),
        "peer_id": peer_id,
        "peer_kind": peer_kind,
        "peer_label": _s(body.get("peer_label"), 80),
        "tag": _s(body.get("tag"), 40) if trade == "melted" else "",
        "lab": _s(body.get("lab"), 60) if trade == "melted" else "",
        "weight": weight, "purity": purity, "purity_real": purity_real,
        # A نرخ is a price, and a price is whole ریال. Two decimals here came
        # back into the rate box the next time the row was opened and were
        # then divided into a weight, which is how ۷٬۴۵۰٬۰۰۰ once became
        # ۷٬۴۴۹٬۸۹۹.
        "rate": rm(rate),
        "wage_kind": wage_kind,
        "wage_val": wage_val if wage_kind == "pct" else rm(wage_val),
        "profit_pct": r2(profit_pct),
        "disc_pct": r2(disc_pct), "disc_amt": rm(disc_amt),
        "disc_val": rm(disc_val),
        "gold_value": rm(gold_value), "wage_amt": rm(wage_amt),
        "profit_amt": rm(profit_amt), "vat_amt": rm(vat_amt),
        "total": rm(total), "count": count,
        "gem_item_id": gem["gem_item_id"], "gem_label": gem["gem_label"],
        "gem_qty": gem["gem_qty"], "gem_unit": gem["gem_unit"],
        "gem_weight": gem["gem_weight"], "gem_unit_price": gem["gem_unit_price"],
        "gem_value": gem["gem_value"],
        # Not a column — `_TXN_COLS` never sees it. The stones are written to
        # `gs_txn_gem` by the caller, once the row has an id.
        "gems": gems,
        "note": _s(body.get("note"), 500),
        "mode": _s(body.get("mode"), 8),
        "source_invoice_id": _i(body.get("source_invoice_id")) or None,
        "source_delivery_id": _i(body.get("source_delivery_id")) or None,
        "client_ref": _s(body.get("client_ref"), 60),
        "mesghal": rm(_f(body.get("mesghal"))) if _f(body.get("mesghal")) > 0 else None,
        "conditional": conditional,
        "_fresh_item_id": fresh_tracker[0] if (fresh_tracker and len(fresh_tracker) > 0) else None,
    }


def _moved_stock(row):
    """Did this row actually move the shelf when it was written?

    Needed because the reversal has to match the original exactly. Rows from
    before the delivery switch existed (`trade` empty) always moved stock when
    they named an item, and un-reversing them by today's rule would leave the
    shelf drifting by the difference — silently, and forever.
    """
    if row["kind"] not in ("sell", "buy"):
        return True
    return bool(row["delivered"]) or not row["trade"]


# The shelves that carry a cost basis. Everything on them is gold measured by
# weight, so «grams of 750» is a real quantity for them. A coin is counted and
# a currency is not metal at all: giving those two a gram cost would produce a
# number that adds up and means nothing.
_WEIGHED = ("gold", "melted", "scrap")

# The shelf classes in words. `gold.html` keeps the same table for the screen;
# this one is for the paper («پایان عیار»), and the two must agree.
CLS_FA = {"melted": "آبشده", "scrap": "طلای شکسته", "coin": "سکه",
          "currency": "ارز", "silver": "نقره", "gold": "کار ساخته",
          "gem": "نگین", "stone": "کالا"}
CHEQUE_FA = {"pending": "در جریان", "cashed": "پاس شده",
             "returned": "برگشتی"}


def _draw_share(conn, owner, item_id, weight, purity, purity_real):
    """What leaving `weight` takes with it: metal and cost, in grams of 750.

    A pile is mixed — that is the whole nature of a pot — so what leaves is a
    PROPORTIONAL share of what is in it, not the عیار somebody typed on the
    sale. Ten grams off a thirty-gram pot take a third of its metal and a
    third of what it cost, whatever the buyer was told the عیار was.

    An empty or untracked pile falls back to the row's own عیار, which is the
    best that can be said about it and never worse than treating it as free.
    """
    row = conn.execute("SELECT cls, weight, real750, cost750 FROM gs_item "
                       "WHERE id=? AND owner=?", (item_id, owner)).fetchone()
    if not row or row["cls"] not in _WEIGHED:
        return 0.0, 0.0
    have = _f(row["weight"])
    weight = _f(weight)
    if have > 0.0005:
        share = min(1.0, weight / have)
        return _f(row["real750"]) * share, _f(row["cost750"]) * share
    return (to750_exact(weight, purity_real or purity),
            to750_exact(weight, purity))


def _key(row, name, default=0.0):
    """Read a column off a Row or a dict, tolerating one that isn't there."""
    try:
        val = row[name]
    except (KeyError, IndexError):
        return default
    return default if val is None else val


def _drawn(row):
    """What an entry recorded taking off the shelf, or None if it never did.

    Zero is NOT «it took nothing» here, it is «this row is older than the
    column». Reading it literally would put a weight back on a pile without
    the metal and the cost that left with it, and the pile would then look
    cheaper than it was — which is the direction that flatters a melt. Every
    row that genuinely drew nothing drew nothing from a zero weight, and the
    proportional fallback answers zero for those anyway.
    """
    d750, dcost = _f(_key(row, "draw750")), _f(_key(row, "draw_cost"))
    if abs(d750) < 1e-9 and abs(dcost) < 1e-9:
        return None, None
    return d750, dcost


def _apply_stock(conn, owner, kind, item_id, weight, count, factor=1,
                 delivered=True, purity=0.0, purity_real=0.0,
                 draw750=None, draw_cost=None):
    """Move the shelf. `factor=-1` undoes a previously applied movement.

    Returns the (metal, cost) it moved, unsigned, in grams of 750 — so the
    caller can freeze them onto the entry and hand them straight back here on
    the day that entry is edited or deleted. That round trip is the point: an
    outgoing row takes a share of the pile as the pile stood THAT MORNING, and
    recomputing the share at delete time would be a share of a pile that has
    since been melted, refilled and sold from.
    """
    sign = _STOCK_SIGN.get(kind, 0) * factor
    if not sign or not item_id:
        return 0.0, 0.0
    # A sale that has not been handed over yet has not left the tray yet.
    if kind in ("sell", "buy") and not delivered:
        return 0.0, 0.0

    # Which way this KIND naturally moves, ignoring whether we are undoing it:
    # metal arriving is measured off the entry, metal leaving off the pile.
    if _STOCK_SIGN.get(kind, 0) > 0:
        row = conn.execute("SELECT cls FROM gs_item WHERE id=? AND owner=?",
                           (item_id, owner)).fetchone()
        weighed = bool(row) and row["cls"] in _WEIGHED
        real = to750_exact(weight, purity_real or purity) if weighed else 0.0
        cost = to750_exact(weight, purity) if weighed else 0.0
    elif draw750 is not None:
        real, cost = _f(draw750), _f(draw_cost)
    else:
        real, cost = _draw_share(conn, owner, item_id, weight, purity,
                                 purity_real)

    conn.execute(
        "UPDATE gs_item SET weight=weight+?, count=count+?, "
        "real750=real750+?, cost750=cost750+? WHERE id=? AND owner=?",
        (sign * _f(weight), sign * _f(count),
         sign * real, sign * cost, item_id, owner))
    return r6(real), r6(cost)


# The shelves whose rows are OBJECTS rather than types. A bar of آبشده and a
# finished ring are things: when the last gram of one leaves, there is nothing
# left for the row to be about, so the row goes with it. A coin variety and a
# currency are the opposite — «ربع ۸۶» at zero is still a ربع ۸۶, and the price
# you quoted this morning still belongs to it — so those never leave.
_PERISHABLE = ("melted", "gold")


def _record_cost_pct(conn, owner, row):
    """Write what a piece COST in اجرت onto the shelf row it landed on.

    Mohsen's rule, and it is deliberately one-directional: «وقتی جنسی را با
    درصد می‌خری، آن درصد ریز داخل موجودی زده شود، صرفاً برای اطلاع خودمان —
    که حواسمان باشد با درصد کمتری نفروشیم» — and it never appears on a
    customer's invoice and never prices a sale. Only a PERCENTAGE is recorded:
    a flat اجرت on one bracelet says nothing about the next one.
    """
    if row.get("kind") not in ("buy", "gold_in") or row.get("mode") == RETURN_TO_US_MODE:
        return
    iid = row.get("item_id")
    if not iid or row.get("wage_kind") != "pct":
        return
    pct = _f(row.get("wage_val"))
    if pct <= 0:
        return
    conn.execute("UPDATE gs_item SET wage_pct=? WHERE id=? AND owner=?",
                 (r2(pct), iid, owner))


def returnable_deliveries(owner, customer_id, frm=None, to=None,
                          editing_return_id=None):
    """Physical deliveries to this customer, with the unreturned quantity.

    Old rows without a source link are never guessed into a delivery. A return
    can only spend a known delivery, and each partial return spends that same
    delivery's remaining quantity.
    """
    conn = db()
    customer_id = _i(customer_id)
    if not customer_id:
        return []
    where = ["d.owner=?", "d.customer_id=?", "d.item_id IS NOT NULL",
             "((d.kind='gold_out' AND COALESCE(d.mode,'')='') "
             "OR (d.kind='sell' AND d.delivered=1))"]
    args = [owner, customer_id]
    linked_source = None
    if editing_return_id:
        linked = conn.execute(
            "SELECT source_delivery_id FROM gs_txn WHERE id=? AND owner=? "
            "AND customer_id=? AND mode=?",
            (_i(editing_return_id), owner, customer_id, RETURN_TO_US_MODE)).fetchone()
        linked_source = _i(linked[0]) if linked else None
    if frm:
        where.append("(d.day>=? OR d.id=?)" if linked_source else "d.day>=?")
        args.extend([_day(frm), linked_source] if linked_source else [_day(frm)])
    if to:
        where.append("(d.day<=? OR d.id=?)" if linked_source else "d.day<=?")
        args.extend([_day(to), linked_source] if linked_source else [_day(to)])
    rows = conn.execute(
        "SELECT d.id,d.day,d.kind,d.item_id,d.trade,d.unit,d.weight,d.count,"
        "d.purity,d.wage_kind,d.wage_val,d.profit_pct,d.customer_id,"
        "COALESCE(i.name,d.title,'') AS item_name,"
        "COALESCE(r.used_weight,0) AS returned_weight,"
        "COALESCE(r.used_count,0) AS returned_count "
        "FROM gs_txn d LEFT JOIN gs_item i ON i.id=d.item_id AND i.owner=d.owner "
        "LEFT JOIN (SELECT owner,source_delivery_id,SUM(weight) AS used_weight,"
        "SUM(count) AS used_count FROM gs_txn WHERE mode=? AND id!=? "
        "AND source_delivery_id IS NOT NULL GROUP BY owner,source_delivery_id) r "
        "ON r.owner=d.owner AND r.source_delivery_id=d.id "
        "WHERE " + " AND ".join(where)
        + " AND ((d.trade IN ('coin','currency') AND d.count>COALESCE(r.used_count,0)+0.0005)"
        " OR (d.trade NOT IN ('coin','currency') AND d.weight>COALESCE(r.used_weight,0)+0.0005))"
        + " ORDER BY d.day DESC,d.id DESC LIMIT 500",
        [RETURN_TO_US_MODE, _i(editing_return_id) or -1] + args).fetchall()
    out = []
    for raw in rows:
        d = dict(raw)
        counted = d["trade"] in ("coin", "currency")
        original = _f(d["count"] if counted else d["weight"])
        used = _f(d["returned_count"] if counted else d["returned_weight"])
        remaining = r3(original - used)
        if remaining > 0.0005:
            d["original"] = original
            d["remaining"] = remaining
            d["measure"] = "count" if counted else "weight"
            out.append(d)
    return out


def _validate_return_source(conn, owner, row, exclude_id=None):
    source_id = _i(row.get("source_delivery_id"))
    if row.get("mode") != RETURN_TO_US_MODE:
        if source_id:
            raise GoldError("منبع تحویل فقط برای مرجوعی به ماست.")
        return
    if row.get("kind") != "gold_in" or not source_id:
        raise GoldError("برای مرجوعی به ما، تحویل اصلی را انتخاب کن.")
    source = conn.execute(
        "SELECT * FROM gs_txn WHERE id=? AND owner=?", (source_id, owner)).fetchone()
    if not source or not ((source["kind"] == "gold_out" and not source["mode"]) or
                          (source["kind"] == "sell" and source["delivered"])):
        raise GoldError("تحویل اصلیِ قابل مرجوعی پیدا نشد.")
    if not source["item_id"] or source["customer_id"] != row["customer_id"]:
        raise GoldError("این کالا به همین مشتری تحویل نشده است.")
    for key in ("item_id", "trade", "unit"):
        if row[key] != source[key]:
            raise GoldError("کالا یا نوع مرجوعی با تحویل اصلی یکی نیست.")
    if abs(_f(row["purity"]) - _f(source["purity"])) > 0.0005:
        raise GoldError("عیار مرجوعی باید با تحویل اصلی یکسان باشد.")
    measure = "count" if source["trade"] in ("coin", "currency") else "weight"
    used = conn.execute(
        "SELECT COALESCE(SUM(%s),0) FROM gs_txn WHERE owner=? AND "
        "source_delivery_id=? AND mode=? AND id!=?" % measure,
        (owner, source_id, RETURN_TO_US_MODE, exclude_id or -1)).fetchone()[0]
    amount = _f(row[measure])
    if amount <= 0 or amount + _f(used) > _f(source[measure]) + 0.0005:
        raise GoldError("مقدار مرجوعی از ماندهٔ همان تحویل بیشتر است.")


def _prune_shelf(conn, owner, ids):
    """Take an emptied piece off the shelf, and put it back if it returns.

    Mohsen's complaint, and it is the right one: موجودی is a list of what you
    HAVE. A pile whose last gram was sold this morning is not a small pile, it
    is not a pile — and leaving its name there is leaving a folder standing in
    the way of every other folder, forever, for a bar that no longer exists.

    Two things make this safe to do automatically. It is a HIDE, not a DELETE:
    the row survives with `archived=1`, so `item_id` on every entry that ever
    touched it still points somewhere, and deleting the sale that emptied the
    pile restores both the weight and the row (which is why the un-archive half
    of this function exists and is not decoration). And it is confined to the
    two shelves whose rows are physical objects — see `_PERISHABLE`.
    """
    explicit = release_on("inventory_archive")
    for iid in {int(i) for i in ids if i}:
        row = conn.execute(
            "SELECT cls, weight, count, archived FROM gs_item "
            "WHERE id=? AND owner=?", (iid, owner)).fetchone()
        if not row:
            continue
        if explicit:
            # Archive is a deliberate filing operation. A later inbound,
            # reversal, or correction that leaves actual stock restores the
            # row automatically, so live stock can never remain hidden.
            if (row["cls"] in _ARCHIVE_CLASSES and row["archived"]
                    and (_f(row["weight"]) > _STOCK_TOL
                         or _f(row["count"]) > _STOCK_TOL)):
                conn.execute("UPDATE gs_item SET archived=0, archive_folder_id=NULL "
                             "WHERE id=? AND owner=?", (iid, owner))
            continue
        if row["cls"] not in _PERISHABLE:
            continue
        empty = (_f(row["weight"]) <= 0.0005 and _f(row["count"]) <= 0.0005)
        if empty == bool(row["archived"]):
            continue
        conn.execute("UPDATE gs_item SET archived=? WHERE id=? AND owner=?",
                     (1 if empty else 0, iid, owner))


def _archive_eligible(row):
    """Only a real zero can be filed; a negative shelf is an error to repair."""
    weight, count = _f(row["weight"]), _f(row["count"])
    return (weight >= -_STOCK_TOL and count >= -_STOCK_TOL
            and abs(weight) <= _STOCK_TOL and abs(count) <= _STOCK_TOL)


def archive_item(owner, iid, folder_id):
    if not release_on("inventory_archive"):
        raise GoldError("بایگانی موجودی هنوز فعال نشده است.")
    iid = _i(iid)
    with _DB_LOCK:
        conn = db()
        row = conn.execute("SELECT * FROM gs_item WHERE id=? AND owner=?", (iid, owner)).fetchone()
        if not row or row["cls"] not in _ARCHIVE_CLASSES:
            raise GoldError("این جنس قابل بایگانی نیست.")
        if not _archive_eligible(row):
            raise GoldError("فقط جنس با موجودی دقیقاً صفر را بایگانی کن.")
        fid = _folder_owned(owner, folder_id, "archive", row["cls"])
        if not fid:
            raise GoldError("پوشهٔ بایگانی را انتخاب کن.")
        conn.execute("UPDATE gs_item SET archived=1, archive_folder_id=? WHERE id=? AND owner=?",
                     (fid, iid, owner))
        conn.commit()
    return iid


def restore_item(owner, iid):
    if not release_on("inventory_archive"):
        raise GoldError("بایگانی موجودی هنوز فعال نشده است.")
    iid = _i(iid)
    with _DB_LOCK:
        conn = db()
        row = conn.execute("SELECT * FROM gs_item WHERE id=? AND owner=?", (iid, owner)).fetchone()
        if not row or row["cls"] not in _ARCHIVE_CLASSES:
            raise GoldError("این جنس قابل بازگردانی نیست.")
        conn.execute("UPDATE gs_item SET archived=0, archive_folder_id=NULL WHERE id=? AND owner=?",
                     (iid, owner))
        conn.commit()
    return iid


_TXN_COLS = ("kind", "day", "customer_id", "bank_id", "cat_id", "item_id",
             "title", "money", "gold", "pend", "unit", "trade", "delivered",
             "link", "peer_id", "peer_kind", "peer_label", "tag", "lab",
             "weight", "purity", "purity_real", "rate", "wage_kind",
             "wage_val", "profit_pct", "gold_value", "wage_amt", "profit_amt",
             "vat_amt", "total", "count", "gem_item_id", "gem_label",
             "gem_qty", "gem_unit", "gem_weight", "gem_unit_price",
             "gem_value", "note", "mode", "source_invoice_id", "source_delivery_id", "client_ref",
             "mesghal", "disc_pct", "disc_amt", "disc_val", "conditional")

# `draw750`/`draw_cost` are deliberately NOT in `_TXN_COLS`: they are not what
# the form said, they are what the shelf gave up when the row was applied, and
# only `_apply_stock` knows that. They are written straight after the insert.


def _free_stock(conn, owner, iid):
    """What is genuinely available on a shelf row, right now.

    Not just what is on it: a coin sold and NOT yet delivered is still spoken
    for, and the shelf never moved for it. Without counting those, «only sell
    what you have» could be walked around by writing the same undelivered sale
    five times over.
    """
    row = conn.execute("SELECT id,name,cls,weight,count FROM gs_item "
                       "WHERE id=? AND owner=?", (int(iid), owner)).fetchone()
    if not row:
        return None
    d = dict(row)
    owed = conn.execute(
        "SELECT SUM(pend) q FROM gs_txn WHERE owner=? AND unit=?",
        (owner, "item:%d" % int(iid))).fetchone()
    d["owed"] = max(0.0, -_f(owed["q"] if owed else 0))
    d["counted"] = d["cls"] in ("coin", "currency", "stone")
    d["free"] = (_f(d["count"]) - d["owed"] if d["counted"]
                 else _f(d["weight"]))
    return d


def _stock_snapshot(conn, owner, ids):
    out = {}
    for iid in {int(i) for i in ids if i}:
        row = _free_stock(conn, owner, iid)
        if row:
            out[iid] = row
    return out


def _assert_stock(conn, owner, before):
    """Nothing may leave a pile that isn't in it — «بیشتر از موجودی نفروش».

    Checked AFTER the write and inside the transaction, so it sees the true
    new numbers however tangled the edit was (kind changed, item changed,
    delivery flag flipped). A row that was ALREADY short before this entry is
    only refused if the entry made it shorter: the guard exists to stop new
    mistakes, not to lock the shopkeeper out of correcting an old one.

    Coins are the one shelf where being SHORT is a real position rather than a
    mistake — «پنج تا بفروش، سه تا داری» is an ordinary morning, and what the
    shop sells then is a promise, not metal. So a coin row is judged on two
    separate questions instead of one:

      • the SHELF may never go negative. Three coins cannot be handed over
        five times, and the refusal names the way out — «تحویل نشد».
      • the PROMISES stacked on top of it may exceed the shelf freely, because
        that is precisely what a sale without delivery is.

    Every other shelf keeps the single old rule: nothing leaves a pile that is
    not in it.
    """
    for iid, was in before.items():
        now = _free_stock(conn, owner, iid)
        if not now:
            continue
        if now["counted"]:
            # What is PHYSICALLY on the shelf after this entry. Undelivered
            # obligations are deliberately not subtracted here — they never
            # moved a coin.
            have, had = _f(now["count"]), _f(was["count"])
            if have < -0.0005 and have < had - 0.0005:
                raise GoldError(
                    "«%s» فقط %s عدد داری — بیشتر از این نمی‌شود تحویل داد. "
                    "اگر می‌خواهی بیشتر از موجودی بفروشی، «فروش پولی» را "
                    "بزن." % (now["name"], _q(had)))
            if now["cls"] == "coin":
                continue
        else:
            # ── «بیشتر از موجودی نفروش» is about the COUNT too ────────────
            # A کار ساخته is a quantity as well as a weight — «سه تا النگو» —
            # and a shelf guarded only by its grams would hand over five
            # bracelets it never had, silently, and go on doing it. Same
            # fairness rule as the weight below: a row that was already short
            # is only refused when THIS entry made it shorter.
            have, had = _f(now["count"]), _f(was["count"])
            if have < -0.0005 and have < had - 0.0005:
                raise GoldError(
                    "«%s» فقط %s عدد داری — بیشتر از موجودی نمی‌شود."
                    % (now["name"], _q(max(0.0, had))))
        if now["free"] >= -0.0005 or now["free"] >= was["free"] - 0.0005:
            continue
        if now["counted"]:
            raise GoldError(
                "«%s» فقط %s عدد داری%s — بیشتر از موجودی نمی‌شود."
                % (now["name"], _q(now["count"]),
                   ("، که %s عددش را هم تحویل نداده‌ای" % _q(now["owed"]))
                   if now["owed"] > 0.0005 else ""))
        raise GoldError("«%s» فقط %s گرم داری — بیشتر از موجودی نمی‌شود."
                        % (now["name"], _q(was["weight"])))


def _q(n):
    """A quantity a person reads: «۳» not «3.0», «۲٫۵» not «2.5»."""
    n = round(_f(n) + 0.0, 3)
    s = ("%g" % n)
    return s.translate(str.maketrans("0123456789.", "۰۱۲۳۴۵۶۷۸۹٫"))


def _sync_settlement(conn, owner, invoice_tid, invoice_row, body):
    if invoice_row["kind"] not in ("sell", "buy"):
        return
    settle_bank = body.get("settle_bank_id")
    old_settle = conn.execute("SELECT id FROM gs_txn WHERE source_invoice_id=? AND owner=?", (invoice_tid, owner)).fetchone()

    if not settle_bank:
        if old_settle:
            conn.execute("DELETE FROM gs_txn WHERE id=? AND owner=?", (old_settle["id"], owner))
        return

    amt_str = body.get("settle_amount")
    amt = _f(amt_str) if amt_str not in (None, "") else invoice_row["total"]
    s_kind = "money_in" if invoice_row["kind"] == "sell" else "money_out"
    s_body = {
        "kind": s_kind,
        "day": invoice_row["day"],
        "customer_id": invoice_row["customer_id"],
        "bank_id": settle_bank,
        "amount": amt,
        "source_invoice_id": invoice_tid,
        "client_ref": "set_" + str(invoice_tid)
    }
    s_row = _prepare_txn(owner, s_body)
    if old_settle:
        s_tid = old_settle["id"]
        conn.execute(
            "UPDATE gs_txn SET " + ",".join(c + "=?" for c in _TXN_COLS)
            + ", ts=? WHERE id=? AND owner=?",
            tuple(s_row[c] for c in _TXN_COLS) + (now_iso(), s_tid, owner))
    else:
        conn.execute(
            "INSERT INTO gs_txn(owner,ts,created_at," + ",".join(_TXN_COLS)
            + ") VALUES(?,?,?," + ",".join("?" * len(_TXN_COLS)) + ")",
            (owner, now_iso(), now_iso())
            + tuple(s_row[c] for c in _TXN_COLS))


def _add_txn_uncommitted(owner, body, conn=None, fresh_tracker=None):
    """Write one ordinary transaction without ending the caller's transaction.

    This is the same accounting path as :func:`add_txn`; the split exists so
    a group of independent money entries can share one SQLite commit.  It is
    deliberately private: callers must hold ``_DB_LOCK`` and must either
    commit the whole group or roll it back.
    """
    body = dict(body)
    orig_body = dict(body)
    conn = conn or db()
    row = _prepare_txn(owner, body, fresh_tracker=fresh_tracker)
    _validate_return_source(conn, owner, row)
    before = _stock_snapshot(conn, owner, [row["item_id"]])
    tid = _insert_prepared_txn(conn, owner, row)
    # Stock follows the goods, not the money: a sale takes weight out of the
    # tray whether or not the customer has paid for it yet.
    drew, drew_cost = _apply_stock(
        conn, owner, row["kind"], row["item_id"],
        row["weight"], row["count"], delivered=row["delivered"],
        purity=row["purity"], purity_real=row["purity_real"])
    conn.execute("UPDATE gs_txn SET draw750=?, draw_cost=? WHERE id=?",
                 (drew, drew_cost, tid))
    _sync_settlement(conn, owner, tid, row, orig_body)
    _write_gems(conn, owner, tid, row["gems"])
    _apply_gem_stock(conn, owner, row["kind"], row["delivered"], row["gems"])
    _record_cost_pct(conn, owner, row)
    _assert_gem_stock(conn, owner, [g["item_id"] for g in row["gems"]])
    _assert_stock(conn, owner, before)
    _prune_shelf(conn, owner, [row["item_id"]])
    return tid


def add_txn(owner, body):
    conn = db()
    fresh_tracker = []
    with _DB_LOCK:
        try:
            tid = _add_txn_uncommitted(owner, body, conn, fresh_tracker)
            conn.commit()
        except Exception:
            conn.rollback()
            if fresh_tracker:
                try:
                    conn.execute(
                        "DELETE FROM gs_item WHERE id=? AND owner=? AND weight=0 AND count=0",
                        (fresh_tracker[0], owner))
                    conn.commit()
                except Exception:
                    pass
            raise
    return tid


def update_txn(owner, tid, body):
    """Edit an entry in place, undoing whatever the old one did first.

    A gold shop corrects itself constantly — «ten million, not twelve», «that
    went to Mellat not the cash box» — and delete-and-retype loses the entry's
    place in the day. The stock movement is reversed BEFORE the new one is
    applied, so changing the item, the weight or the kind all settle correctly
    instead of leaving the shelf drifting by the difference.
    """
    conn = db()
    tid = int(tid)
    old = conn.execute("SELECT * FROM gs_txn WHERE id=? AND owner=?",
                       (tid, owner)).fetchone()
    if not old:
        raise GoldError("این ثبت پیدا نشد.")
    if _i(_key(old, "investment_settlement_id")):
        raise GoldError("این ثبت از تسویهٔ سود سپرده آمده؛ از بخش سرمایه‌گذاران ویرایشش کن.")
    if _i(_key(old, "source_invoice_id")):
        raise GoldError("این ثبت وابسته به فاکتور است و مستقیماً قابل تغییر نیست.")
    if conn.execute("SELECT 1 FROM gs_txn WHERE owner=? AND source_delivery_id=? LIMIT 1",
                    (owner, tid)).fetchone():
        raise GoldError("این تحویل مرجوعی دارد؛ اول مرجوعی‌های وابسته را اصلاح کن.")
    # A ضرر carries its direction as a SIGN, worked out from «باید بدهیم» /
    # «باید بگیریم» when it was written. A generic edit does not carry that
    # answer, so it would silently flip a charge onto the other side of the
    # account. Removed and rewritten instead — the same rule a حواله follows.
    if _s(_key(old, "kind", ""), 16) == "damage" or _s(body.get("kind"), 16) == "damage":
        raise GoldError("ضرر ویرایش نمی‌شود؛ حذفش کن و از کارت مشتری دوباره بزن.")
    # A حواله is two rows that only balance together. The app already
    # refuses to open one for editing; the server has to say the same, or a
    # direct call rewrites one half and moves the shop's own position by the
    # difference. `delete_txn` takes both halves, so that is the way out.
    if _s(_key(old, "kind", ""), 16) == "transfer" or _s(body.get("kind"), 16) == "transfer":
        raise GoldError("حواله ویرایش نمی‌شود؛ حذفش کن و دوباره بزن — هر دو طرف با هم برمی‌گردند.")
    body = dict(body)
    orig_body = dict(body)
    old_gems = _gems_of_row(conn, old)
    body["_old_gems"] = old_gems
    body["_is_edit"] = True
    body["title"] = _key(old, "title", "") or ""
    if not body.get("item_id") and _key(old, "item_id", None):
        body["item_id"] = old["item_id"]
    row = _prepare_txn(owner, body)
    with _DB_LOCK:
        try:
            _validate_return_source(conn, owner, row, exclude_id=tid)
            before = _stock_snapshot(conn, owner,
                                     [old["item_id"], row["item_id"]])
            _apply_stock(conn, owner, old["kind"], old["item_id"],
                         old["weight"], old["count"], factor=-1,
                         delivered=_moved_stock(old),
                         purity=old["purity"],
                         purity_real=_key(old, "purity_real"),
                         **dict(zip(("draw750", "draw_cost"), _drawn(old))))
            _apply_gem_stock(conn, owner, old["kind"], _moved_stock(old),
                             old_gems, factor=-1)
            conn.execute(
                "UPDATE gs_txn SET " + ",".join(c + "=?" for c in _TXN_COLS)
                + ", ts=? WHERE id=? AND owner=?",
                tuple(row[c] for c in _TXN_COLS) + (now_iso(), tid, owner))
            drew, drew_cost = _apply_stock(
                conn, owner, row["kind"], row["item_id"],
                row["weight"], row["count"], delivered=row["delivered"],
                purity=row["purity"], purity_real=row["purity_real"])
            conn.execute("UPDATE gs_txn SET draw750=?, draw_cost=? WHERE id=?",
                         (drew, drew_cost, tid))
            _sync_settlement(conn, owner, tid, row, orig_body)
            _write_gems(conn, owner, tid, row["gems"])
            _apply_gem_stock(conn, owner, row["kind"], row["delivered"],
                             row["gems"])
            _record_cost_pct(conn, owner, row)
            _assert_gem_stock(
                conn, owner, [g["item_id"] for g in old_gems]
                + [g["item_id"] for g in row["gems"]])
            _assert_stock(conn, owner, before)
            _prune_shelf(conn, owner, [old["item_id"], row["item_id"]])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return tid


def delete_txn(owner, tid):
    conn = db()
    with _DB_LOCK:
        row = conn.execute("SELECT * FROM gs_txn WHERE id=? AND owner=?",
                           (tid, owner)).fetchone()
        if not row:
            return
        if _i(_key(row, "investment_settlement_id")):
            raise GoldError("این ثبت از تسویهٔ سود سپرده آمده و جداگانه حذف نمی‌شود.")
        if _i(_key(row, "source_invoice_id")):
            raise GoldError("این ثبت وابسته به فاکتور است و مستقیماً قابل تغییر نیست.")
        if conn.execute("SELECT 1 FROM gs_txn WHERE owner=? AND source_delivery_id=? LIMIT 1",
                        (owner, tid)).fetchone():
            raise GoldError("این تحویل مرجوعی دارد؛ اول مرجوعی‌های وابسته را حذف کن.")
        # The افتتاحیه belongs to the customer, not to the history: it is
        # written by the registration form and edited there. Deleting it from
        # here would leave the amount on the customer row with no document
        # saying where it came from — the exact silence this kind was added to
        # end. Removing the customer removes it, and so does setting the
        # opening amounts to zero.
        if row["kind"] == "open":
            raise GoldError("سند افتتاحیه با ویرایش خودِ مشتری عوض می‌شود.")
        # A حواله is two rows that only mean anything together, so deleting
        # either one takes its other half with it.
        peers = ([dict(r) for r in conn.execute(
            "SELECT * FROM gs_txn WHERE owner=? AND link=?",
            (owner, row["link"]))] if row["link"] else [dict(row)])

        settle_row = conn.execute("SELECT * FROM gs_txn WHERE owner=? AND source_invoice_id=?", (owner, row["id"])).fetchone()
        if settle_row:
            peers.append(dict(settle_row))
        for one in peers:
            _apply_stock(conn, owner, one["kind"], one["item_id"],
                         one["weight"], one["count"], factor=-1,
                         delivered=_moved_stock(one),
                         purity=one["purity"],
                         purity_real=_key(one, "purity_real"),
                         **dict(zip(("draw750", "draw_cost"), _drawn(one))))
            _apply_gem_stock(conn, owner, one["kind"], _moved_stock(one),
                             _gems_of_row(conn, one), factor=-1)
            conn.execute("DELETE FROM gs_txn_gem WHERE txn_id=?", (one["id"],))
            conn.execute("DELETE FROM gs_txn WHERE id=? AND owner=?",
                         (one["id"], owner))
        # A piece that was emptied BY the entry just removed comes back onto
        # the shelf with its weight — the whole reason emptying is a hide.
        _prune_shelf(conn, owner, [one["item_id"] for one in peers])
        conn.commit()


# ── سرمایه‌گذاران و سود ماهانه ─────────────────────────────────────────────

def _g2j(gy, gm, gd):
    """Gregorian → Jalali, paired with the browser's date picker algorithm."""
    y, m, d = gy - 1600, gm - 1, gd - 1
    n = (365 * y + (y + 3) // 4 - (y + 99) // 100
         + (y + 399) // 400)
    gdm = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    n += sum(gdm[:m])
    if m > 1 and ((gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0):
        n += 1
    jn = n + d - 79
    np = jn // 12053
    jn %= 12053
    jy = 979 + 33 * np + 4 * (jn // 1461)
    jn %= 1461
    if jn >= 366:
        jy += (jn - 1) // 365
        jn = (jn - 1) % 365
    jdm = (31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30, 29)
    jm = 1
    for size in jdm[:-1]:
        if jn < size:
            break
        jn -= size
        jm += 1
    return jy, jm, jn + 1


def _j2g(jy, jm, jd):
    """Jalali → Gregorian. Invalid Esfand days are clamped by the caller."""
    y, m, d = jy - 979, jm - 1, jd - 1
    jdm = (31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30, 29)
    n = 365 * y + (y // 33) * 8 + ((y % 33 + 3) // 4)
    n += sum(jdm[:m]) + d + 79
    gy = 1600 + 400 * (n // 146097)
    n %= 146097
    leap = True
    if n >= 36525:
        n -= 1
        gy += 100 * (n // 36524)
        n %= 36524
        if n >= 365:
            n += 1
        else:
            leap = False
    gy += 4 * (n // 1461)
    n %= 1461
    if n >= 366:
        leap = False
        n -= 1
        gy += n // 365
        n %= 365
    gdm = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    gm = 1
    for idx, size in enumerate(gdm):
        size += 1 if idx == 1 and leap else 0
        if n < size:
            break
        n -= size
        gm += 1
    return gy, gm, n + 1


def _jalali_clamp(jy, jm, jd):
    jd = max(1, min(31, int(jd)))
    while jd > 28:
        g = _j2g(jy, jm, jd)
        if _g2j(*g) == (jy, jm, jd):
            break
        jd -= 1
    return jd


def add_jalali_month(day, months=1, anchor=0):
    """The same numbered Jalali day next month, clamped at month end.

    `anchor` is the day the contract is really pinned to, and it exists
    because clamping is not reversible. Stepping month by month from the
    PREVIOUS due day walks a 31st down to 29 the first time it passes اسفند
    and leaves it there for the life of the contract — a سررسید that erodes
    on its own. Given the anchor, only the month being computed is clamped.
    """
    try:
        dt = datetime.strptime(_s(day, 10), "%Y-%m-%d")
    except ValueError:
        dt = datetime.strptime(today(), "%Y-%m-%d")
    jy, jm, jd = _g2j(dt.year, dt.month, dt.day)
    serial = jy * 12 + (jm - 1) + max(1, int(months))
    jy, jm = serial // 12, serial % 12 + 1
    gy, gm, gd = _j2g(jy, jm, _jalali_clamp(jy, jm, max(int(anchor or 0), jd)))
    return "%04d-%02d-%02d" % (gy, gm, gd)


def jalali_day_of(day):
    """The Jalali day-of-month an ISO day falls on (0 when unreadable)."""
    try:
        dt = datetime.strptime(_s(day, 10), "%Y-%m-%d")
    except ValueError:
        return 0
    return _g2j(dt.year, dt.month, dt.day)[2]


def _investment_unit(owner, value):
    unit = _s(value, 24)
    if unit in ("money", "gold") or is_silver_unit(unit):
        return unit
    if unit.startswith("cur:") and unit[4:] in CURRENCIES:
        return unit
    if unit.startswith("coin:") and unit[5:] in COINS:
        return unit
    if unit.startswith("item:"):
        row = unit_item(owner, unit)
        if row and row.get("cls") == "coin":
            return unit
    raise GoldError("نوع پول، طلا، ارز یا سکه را درست انتخاب کن.")


def investment_unit_fa(owner, unit):
    if unit == "money":
        return "پول"
    if unit == "gold":
        return "طلای ۷۵۰"
    return unit_fa(unit, owner)


def investment_unit_suffix(owner, unit):
    if unit == "money":
        return settings(owner).get("currency") or "ریال"
    if unit == "gold" or is_silver_unit(unit):
        return "گرم"
    return "عدد"


def _investment_balance(customer, unit):
    if unit == "money":
        return _f(customer.get("money"))
    if unit == "gold":
        return _f(customer.get("gold"))
    return _f((customer.get("pend") or {}).get(unit))


def _investment_customer(owner, customer_id):
    for customer in customer_balances(owner):
        if customer["id"] == int(customer_id):
            return customer
    raise GoldError("این مشتری پیدا نشد.")


def _allocated_principal(owner, customer_id, unit, direction, skip=0):
    row = db().execute(
        "SELECT SUM(principal_qty) q FROM gs_investment WHERE owner=? AND "
        "customer_id=? AND principal_unit=? AND direction=? AND active=1 "
        "AND id<>?", (owner, customer_id, unit, direction, int(skip or 0))
    ).fetchone()
    return _f(row["q"] if row else 0)


def _contract_capacity(owner, customer_id, unit, quantity, skip=0):
    customer = _investment_customer(owner, customer_id)
    signed = _investment_balance(customer, unit)
    if abs(signed) < 0.0000005:
        raise GoldError("برای این دارایی، مانده‌ای در حساب مشتری نیست.")
    direction = "receive" if signed > 0 else "pay"
    allocated = _allocated_principal(owner, customer_id, unit, direction, skip)
    available = max(0.0, abs(signed) - allocated)
    if quantity > available + 0.0000005:
        raise GoldError(
            "از این مانده فقط %s %s برای قرارداد آزاد است."
            % (_q(available), investment_unit_suffix(owner, unit)))
    return direction, r6(available), customer


def _monthly_profit(row):
    if row["profit_mode"] == "percent":
        return r6(_f(row["principal_qty"]) * _f(row["profit_value"]) / 100.0)
    return r6(row["profit_value"])


def _ensure_investment_cats(conn, owner):
    out = {}
    for side, (name, icon) in INVESTMENT_CAT.items():
        row = conn.execute(
            "SELECT id FROM gs_cat WHERE owner=? AND side=? AND name=? "
            "ORDER BY id LIMIT 1", (owner, side, name)).fetchone()
        if row:
            out[side] = row["id"]
            continue
        cur = conn.execute(
            "INSERT INTO gs_cat(owner,side,name,icon,color,budget,archived) "
            "VALUES(?,?,?,?,?,0,0)", (owner, side, name, icon, ""))
        out[side] = cur.lastrowid
    return out


def save_investment(owner, body):
    conn = db()
    iid = _i(body.get("id"))
    old = conn.execute("SELECT * FROM gs_investment WHERE id=? AND owner=?",
                       (iid, owner)).fetchone() if iid else None
    if iid and not old:
        raise GoldError("این قرارداد پیدا نشد.")
    customer_id = _i(body.get("customer_id"))
    if not customer_id:
        raise GoldError("مشتری را انتخاب کن.")
    principal_unit = _investment_unit(owner, body.get("principal_unit"))
    principal_qty = abs(_f(body.get("principal_qty")))
    if principal_qty <= 0.0000005:
        raise GoldError("مقدار اصل سرمایه را بنویس.")
    direction, _, _ = _contract_capacity(
        owner, customer_id, principal_unit, principal_qty, iid)
    requested = _s(body.get("direction"), 12)
    if requested and requested != direction:
        raise GoldError("جهت قرارداد با مانده فعلی مشتری هماهنگ نیست.")

    mode = "percent" if _s(body.get("profit_mode")) == "percent" else "fixed"
    profit_value = abs(_f(body.get("profit_value")))
    if profit_value <= 0.0000005:
        raise GoldError("سود ماهانه را بنویس.")
    if mode == "percent":
        profit_unit = principal_unit
    else:
        profit_unit = _investment_unit(owner, body.get("profit_unit"))
    due = _day(body.get("next_due_day"))
    start = (_day(body.get("start_day")) if body.get("start_day")
             else (old["start_day"] if old else today()))
    active = int(old["active"]) if old else 1
    # Only a due date the user actually moved re-pins the contract. Editing a
    # note must not re-read the anchor off a next_due_day that a short month
    # has already clamped — that would hand back the erosion this prevents.
    anchor = jalali_day_of(due)
    if old and due == old["next_due_day"]:
        anchor = _i(_key(old, "due_anchor")) or anchor
    fields = (customer_id, direction, principal_unit, r6(principal_qty), mode,
              r6(profit_value), profit_unit, start, due, anchor, active,
              _s(body.get("note"), 500), now_iso())
    with _DB_LOCK:
        _ensure_investment_cats(conn, owner)
        if old:
            conn.execute(
                "UPDATE gs_investment SET customer_id=?,direction=?,"
                "principal_unit=?,principal_qty=?,profit_mode=?,profit_value=?,"
                "profit_unit=?,start_day=?,next_due_day=?,due_anchor=?,"
                "active=?,note=?,"
                "updated_at=? WHERE id=? AND owner=?", fields + (iid, owner))
        else:
            cur = conn.execute(
                "INSERT INTO gs_investment(owner,customer_id,direction,"
                "principal_unit,principal_qty,profit_mode,profit_value,"
                "profit_unit,start_day,next_due_day,due_anchor,active,note,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (owner,) + fields[:-1] + (now_iso(), fields[-1]))
            iid = cur.lastrowid
        conn.commit()
    return iid


def set_investment_active(owner, body):
    conn = db()
    iid = _i(body.get("id"))
    row = conn.execute("SELECT * FROM gs_investment WHERE id=? AND owner=?",
                       (iid, owner)).fetchone()
    if not row:
        raise GoldError("این قرارداد پیدا نشد.")
    active = 1 if body.get("active") else 0
    if active and not row["active"]:
        _contract_capacity(owner, row["customer_id"], row["principal_unit"],
                           row["principal_qty"], iid)
    with _DB_LOCK:
        conn.execute("UPDATE gs_investment SET active=?,updated_at=? "
                     "WHERE id=? AND owner=?", (active, now_iso(), iid, owner))
        conn.commit()
    return {"id": iid, "active": bool(active)}


def delete_investment(owner, iid):
    conn = db()
    used = conn.execute(
        "SELECT 1 FROM gs_investment_settlement WHERE owner=? AND investment_id=? "
        "LIMIT 1", (owner, int(iid))).fetchone()
    if used:
        raise GoldError("این قرارداد سابقهٔ تسویه دارد؛ آن را پایان بده، نه حذف.")
    with _DB_LOCK:
        conn.execute("DELETE FROM gs_investment WHERE id=? AND owner=?",
                     (int(iid), owner))
        conn.commit()


def _investment_rate(owner, unit, day):
    if unit == "money":
        return 1.0
    st = settings(owner)
    if unit == "gold":
        return rate_for(owner, day)
    return unit_price_of(unit, st, rate_row_for(owner, day), owner)


def _insert_prepared_txn(conn, owner, row):
    cur = conn.execute(
        "INSERT INTO gs_txn(owner,ts,created_at," + ",".join(_TXN_COLS)
        + ") VALUES(?,?,?," + ",".join("?" * len(_TXN_COLS)) + ")",
        (owner, now_iso(), now_iso()) + tuple(row[c] for c in _TXN_COLS))
    return cur.lastrowid


def _profit_account_body(inv, quantity, title, note):
    sign = -1 if inv["direction"] == "pay" else 1
    unit = inv["profit_unit"]
    body = {"kind": "adjust", "customer_id": inv["customer_id"],
            "day": inv["paid_day"], "title": title, "note": note,
            "_server_title": True}
    if unit == "money":
        body["total"] = sign * quantity
    elif unit == "gold":
        body.update({"weight": sign * quantity, "purity": BASE_PURITY})
    elif is_silver_unit(unit):
        body.update({"unit": unit, "trade": "silver",
                     "weight": sign * quantity,
                     "purity": silver_purity(unit)})
    else:
        body.update({"unit": unit,
                     "trade": "currency" if unit.startswith("cur:") else "coin",
                     "count": sign * quantity})
    return body


def settle_investment(owner, body):
    conn = db()
    iid = _i(body.get("id"))
    row = conn.execute(
        "SELECT i.*, c.name AS customer_name FROM gs_investment i "
        "JOIN gs_customer c ON c.id=i.customer_id AND c.owner=i.owner "
        "WHERE i.id=? AND i.owner=?", (iid, owner)).fetchone()
    if not row:
        raise GoldError("این قرارداد پیدا نشد.")
    if not row["active"]:
        raise GoldError("این قرارداد پایان یافته است.")
    inv = dict(row)
    quantity = _monthly_profit(inv)
    if quantity <= 0.0000005:
        raise GoldError("مقدار سود این قرارداد صفر است.")
    paid_day = _day(body.get("day"))
    method = "cash" if _s(body.get("method")) == "cash" else "balance"
    rate = (1.0 if inv["profit_unit"] == "money"
            else (_f(body.get("rate")) or _investment_rate(
                owner, inv["profit_unit"], paid_day)))
    if rate <= 0:
        raise GoldError("نرخ روز این دارایی مشخص نیست؛ نرخ تسویه را بنویس.")
    value = rm(quantity * rate)
    bank_id = _i(body.get("bank_id")) or None
    if method == "cash":
        bank = conn.execute("SELECT id FROM gs_bank WHERE id=? AND owner=?",
                            (bank_id, owner)).fetchone()
        if not bank:
            raise GoldError("حسابی که پول از آن می‌رود یا به آن می‌آید را انتخاب کن.")
    else:
        bank_id = None
    note = _s(body.get("note"), 500)
    title = "سود سپردهٔ " + inv["customer_name"]
    side = "expense" if inv["direction"] == "pay" else "income"
    inv["paid_day"] = paid_day

    with _DB_LOCK:
        try:
            fresh = conn.execute(
                "SELECT next_due_day,active FROM gs_investment WHERE id=? "
                "AND owner=?", (iid, owner)).fetchone()
            if (not fresh or not fresh["active"]
                    or fresh["next_due_day"] != inv["next_due_day"]):
                raise GoldError("این سررسید قبلاً تسویه شده؛ صفحه را تازه کن.")
            cats_by_side = _ensure_investment_cats(conn, owner)
            cat_id = cats_by_side[side]
            cur = conn.execute(
                "INSERT INTO gs_investment_settlement(owner,investment_id,"
                "due_day,paid_day,profit_qty,profit_unit,method,unit_rate,"
                "money_value,bank_id,cat_id,note,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (owner, iid, inv["next_due_day"], paid_day, quantity,
                 inv["profit_unit"], method, rm(rate), value, bank_id, cat_id,
                 note, now_iso()))
            sid = cur.lastrowid

            account_tid = None
            if method == "balance":
                account_row = _prepare_txn(
                    owner, _profit_account_body(inv, quantity, title, note))
                account_tid = _insert_prepared_txn(conn, owner, account_row)
                conn.execute("UPDATE gs_txn SET investment_settlement_id=? "
                             "WHERE id=?", (sid, account_tid))

            flow_row = _prepare_txn(owner, {
                "kind": side, "day": paid_day, "cat_id": cat_id,
                "bank_id": bank_id, "amount": value, "title": title,
                "note": note, "_server_title": True,
            })
            flow_tid = _insert_prepared_txn(conn, owner, flow_row)
            conn.execute("UPDATE gs_txn SET investment_settlement_id=? "
                         "WHERE id=?", (sid, flow_tid))
            conn.execute(
                "UPDATE gs_investment_settlement SET account_txn_id=?,"
                "flow_txn_id=? WHERE id=?", (account_tid, flow_tid, sid))
            next_due = add_jalali_month(
                inv["next_due_day"], 1, _i(_key(inv, "due_anchor")))
            conn.execute(
                "UPDATE gs_investment SET next_due_day=?,last_settled_day=?,"
                "updated_at=? WHERE id=? AND owner=?",
                (next_due, paid_day, now_iso(), iid, owner))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"id": sid, "investment_id": iid, "money_value": value,
            "profit_qty": quantity, "next_due_day": next_due}


def delete_investment_settlement(owner, sid):
    """Undo only the newest month; an older month cannot jump over a newer one."""
    conn = db()
    row = conn.execute(
        "SELECT * FROM gs_investment_settlement WHERE id=? AND owner=?",
        (int(sid), owner)).fetchone()
    if not row:
        return
    newer = conn.execute(
        "SELECT 1 FROM gs_investment_settlement WHERE owner=? AND "
        "investment_id=? AND id>? LIMIT 1",
        (owner, row["investment_id"], row["id"])).fetchone()
    if newer:
        raise GoldError("اول آخرین تسویهٔ این قرارداد را برگردان.")
    with _DB_LOCK:
        for tid in (row["account_txn_id"], row["flow_txn_id"]):
            if tid:
                conn.execute("DELETE FROM gs_txn WHERE id=? AND owner=?",
                             (tid, owner))
        conn.execute("DELETE FROM gs_investment_settlement WHERE id=? AND owner=?",
                     (row["id"], owner))
        prev = conn.execute(
            "SELECT paid_day FROM gs_investment_settlement WHERE owner=? AND "
            "investment_id=? ORDER BY id DESC LIMIT 1",
            (owner, row["investment_id"])).fetchone()
        conn.execute(
            "UPDATE gs_investment SET next_due_day=?,last_settled_day=?,"
            "updated_at=? WHERE id=? AND owner=?",
            (row["due_day"], prev["paid_day"] if prev else "", now_iso(),
             row["investment_id"], owner))
        conn.commit()


def investment_settlements(owner):
    return [dict(r) for r in db().execute(
        "SELECT s.*, i.direction, c.name AS customer_name, b.name AS bank_name "
        "FROM gs_investment_settlement s "
        "JOIN gs_investment i ON i.id=s.investment_id AND i.owner=s.owner "
        "JOIN gs_customer c ON c.id=i.customer_id AND c.owner=i.owner "
        "LEFT JOIN gs_bank b ON b.id=s.bank_id AND b.owner=s.owner "
        "WHERE s.owner=? ORDER BY s.paid_day DESC, s.id DESC", (owner,))]


def investments(owner):
    conn = db()
    settlements = {}
    for row in investment_settlements(owner):
        settlements.setdefault(row["investment_id"], []).append(row)
    now_day = datetime.strptime(today(), "%Y-%m-%d").date()
    out = []
    for row in conn.execute(
            "SELECT i.*, c.name AS customer_name FROM gs_investment i "
            "JOIN gs_customer c ON c.id=i.customer_id AND c.owner=i.owner "
            "WHERE i.owner=? ORDER BY i.active DESC,i.next_due_day,i.id",
            (owner,)):
        d = dict(row)
        due = datetime.strptime(d["next_due_day"], "%Y-%m-%d").date()
        d["days_left"] = (due - now_day).days
        d["overdue"] = d["days_left"] < 0
        d["monthly_profit"] = _monthly_profit(d)
        d["principal_fa"] = investment_unit_fa(owner, d["principal_unit"])
        d["principal_suffix"] = investment_unit_suffix(owner,
                                                         d["principal_unit"])
        d["profit_fa"] = investment_unit_fa(owner, d["profit_unit"])
        d["profit_suffix"] = investment_unit_suffix(owner, d["profit_unit"])
        d["unit_rate"] = rm(_investment_rate(owner, d["profit_unit"], today()))
        d["settlements"] = settlements.get(d["id"], [])
        d["settlement_count"] = len(settlements.get(d["id"], []))
        out.append(d)
    return out


def investment_summary(rows):
    active = [r for r in rows if r["active"]]
    return {
        "active": len(active),
        "pay": sum(1 for r in active if r["direction"] == "pay"),
        "receive": sum(1 for r in active if r["direction"] == "receive"),
        "due": sum(1 for r in active if r["days_left"] <= 0),
        "soon": sum(1 for r in active if 0 < r["days_left"] <= 7),
    }


# ── ذوبکاری ─────────────────────────────────────────────────────────────────
#
# The furnace is where a gold shop's margin is actually decided, and it is the
# one place the books have never been able to see. A shop buys a 750 necklace
# at 740 — not as a haggle, but as the سوپاپ اطمینان, because after the pot a
# great deal of gold does not stand at 750. Whether that valve was set right is
# a question with a numeric answer, and it can only be asked here.

def melt_view(row):
    """A melt's verdicts. Derived in ONE place so no screen can disagree.

    Four numbers, and the differences between them are the whole feature:

      loss_weight  in_weight − out_weight, raw grams. What the furnace ate,
                   and mostly solder, plating and dirt. Always ≥ 0.
      real_diff    out750 − in_real. The estimate against the assay. Negative
                   means the scrap was not as good as it looked — which is
                   normal, and is the risk the valve exists to cover.
      net750       what the shelf actually received: the bar minus the grams
                   the melter kept as his fee.
      profit       net750 − in_cost. THE answer: what we ended up holding
                   against what we paid for what went in. Positive means the
                   valve covered both the furnace AND the ذوبکاری.

    A shop shown only `profit` cannot see a furnace that is quietly eating
    gold, because a wide enough buying margin hides it. A shop shown only
    `real_diff` is told every ordinary melt was a loss. Both, or neither.

    The fee is deliberately kept OUT of `real_diff`: what the melter charges
    says nothing about whether the assay agreed with the estimate, and folding
    it in would make an honest lab look like a bad one.
    """
    d = dict(row)
    in_w, out_w = _f(d.get("in_weight")), _f(d.get("out_weight"))
    in_real, in_cost = _f(d.get("in_real")), _f(d.get("in_cost"))
    out750, fee_w = _f(d.get("out750")), _f(d.get("fee_weight"))
    fee750 = to750_exact(fee_w, _f(d.get("out_purity")))
    d["lines"] = _json_list(d.get("lines"))
    d["loss_weight"] = r3(in_w - out_w)
    d["loss_pct"] = r2((in_w - out_w) / in_w * 100.0) if in_w else 0.0
    # The عیار the scrap was thought to be, weighted across every pile that
    # went in — the number the assay is about to agree or disagree with.
    d["in_purity"] = r2(in_real / in_w * BASE_PURITY) if in_w else 0.0
    d["cost_purity"] = r2(in_cost / in_w * BASE_PURITY) if in_w else 0.0
    d["real_diff"] = r3(out750 - in_real)
    d["fee750"] = r3(fee750)
    d["net_weight"] = r3(out_w - fee_w)
    d["net750"] = r3(out750 - fee750)
    d["profit"] = r3(out750 - fee750 - in_cost)
    # The valve itself, in grams: how much room the lower buying عیار bought.
    d["margin"] = r3(in_real - in_cost)
    # Rounded LAST, and only for the screen — every difference above was taken
    # at full precision. See `r6`.
    for k in ("in_weight", "in_real", "in_cost", "out_weight", "out750",
              "fee_weight"):
        d[k] = r3(_f(d.get(k)))
    return d


def _json_list(raw):
    try:
        val = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return val if isinstance(val, list) else []


def melt_pot(owner):
    """Everything on the shelf that could go into a crucible, priced honestly.

    Scrap first and by far the most common, but آبشده, finished pieces and
    COINS are all meltable — a shop re-refines a low bar, a ring that will not
    sell goes back in, and «هر چیزی که توی موجودی‌هام هست را ممکن است یک روزی
    بخواهم ذوب کنم» is Mohsen's own rule. What each weighed pile carries is not
    its `purity` but its `real750` and `cost750`, because a pile is mixed and
    its عیار is an average rather than a fact about any bracelet in it.

    A coin is the one row here that is COUNTED. Its `weight` column is the
    weight of ONE of them, so this hands back both: `unit_weight` for the
    single coin and `weight` for the whole bag, which is the number the melt
    form and the melt itself both work in.
    """
    rows = db().execute(
        "SELECT id,name,cls,weight,count,purity,real750,cost750,tag,lab,"
        "unit,archived FROM gs_item WHERE owner=? AND cls IN (%s) "
        "ORDER BY CASE cls WHEN 'scrap' THEN 0 WHEN 'melted' THEN 1 "
        "WHEN 'gold' THEN 2 ELSE 3 END, name"
        % ",".join("'%s'" % c for c in MELTABLE), (owner,))
    out = []
    for row in rows:
        d = dict(row)
        cls = d["cls"]
        if cls == "coin":
            unit_w, n = _f(d["weight"]), _f(d["count"])
            # A coin nobody weighed cannot be melted by this form — there is no
            # honest gram to take off the shelf — so it is left off the list
            # rather than offered at zero.
            if n <= 0.0005 or unit_w <= 0.0005:
                continue
            d["unit_weight"] = r3(unit_w)
            d["count"] = r3(n)
            w = unit_w * n
            # No cost basis in grams exists for a bag of coins: they were
            # bought with money, at a price that includes حباب. So the metal
            # inside them is counted at its face عیار on BOTH sides, which
            # says exactly what it should — melting a coin is judged against
            # the gold it contains, and never pretends to a valve it has not.
            real = cost = to750_exact(w, _f(d["purity"]))
        else:
            w = _f(d["weight"])
            if w <= 0.0005 and cls != "scrap":
                continue
            d["unit_weight"] = 0.0
            d["count"] = 0.0
            real, cost = _f(d["real750"]), _f(d["cost750"])
        # NOT rounded to the three decimals a scale shows. The melt form does
        # the same subtraction the server will do, live, while the عیار from
        # the lab is being typed — and a basis rounded here would make that
        # preview disagree with the saved answer by a whole milligram. The
        # screen rounds these at the moment it prints them; see `gr`.
        d["real750"], d["cost750"] = r6(real), r6(cost)
        # An average, and labelled as one everywhere it is shown. A pile has
        # no عیار of its own; it has an عیار its contents come to.
        d["avg_purity"] = r2(real / w * BASE_PURITY) if w > 0.0005 else 0.0
        d["cost_purity"] = r2(cost / w * BASE_PURITY) if w > 0.0005 else 0.0
        d["margin"] = r3(real - cost)
        d["weight"] = r3(w)
        out.append(d)
    return out


def melts(owner, limit=200, frm=None, to=None):
    sql = "SELECT * FROM gs_melt WHERE owner=?"
    args = [owner]
    if frm:
        sql += " AND day>=?"
        args.append(_day(frm))
    if to:
        sql += " AND day<=?"
        args.append(_day(to))
    sql += " ORDER BY day DESC, id DESC LIMIT ?"
    args.append(int(limit))
    return [melt_view(r) for r in db().execute(sql, args)]


def melt_report(owner, days=180):
    """Is the furnace making us money, over a season rather than one trip?

    One melt says almost nothing — a single bad parcel swamps it. The run is
    what tells a shop whether its buying عیار is set right, and «سه دهم گرم
    روی چهارصد گرم» is the sentence that actually changes behaviour.
    """
    since = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d")
    keys = ("in_weight", "out_weight", "in_real", "in_cost", "out750",
            "fee_weight")
    tot = dict.fromkeys(keys, 0.0)
    # Summed from the STORED figures, and every difference below is taken
    # before anything is rounded. Rounding the totals first made this card
    # report ۰٫۰۴۳ under a list whose only row said ۰٫۰۴۴ — the same
    # arithmetic disagreeing with itself on one screen. See `r6`.
    rows = list(db().execute(
        "SELECT " + ",".join(keys) + ",out_purity FROM gs_melt "
        "WHERE owner=? AND day>=?", (owner, since)))
    fee750 = 0.0
    for r in rows:
        for k in keys:
            tot[k] += _f(r[k])
        # Each melt's fee at ITS OWN عیار — a season is a mix of assays, and
        # one average عیار applied to the total would be a different number.
        fee750 += to750_exact(_f(r["fee_weight"]), _f(r["out_purity"]))
    inw, outw = tot["in_weight"], tot["out_weight"]
    net750 = tot["out750"] - fee750
    out = {"count": len(rows), "days": int(days),
           "loss_weight": r3(inw - outw),
           "loss_pct": r2((inw - outw) / inw * 100.0) if inw else 0.0,
           "real_diff": r3(tot["out750"] - tot["in_real"]),
           "fee750": r3(fee750),
           "net750": r3(net750),
           "profit": r3(net750 - tot["in_cost"]),
           "margin": r3(tot["in_real"] - tot["in_cost"]),
           # Grams of profit per hundred grams melted — the one figure that is
           # comparable between a quiet month and a busy one.
           "per100": r3((net750 - tot["in_cost"]) / inw * 100.0)
                     if inw else 0.0}
    out.update({k: r3(tot[k]) for k in keys})
    return out


def save_melt(owner, body):
    """Run a melt: empty some shelves, and put one bar on another.

    Every input line is frozen with the metal and the cost it actually gave
    up, so `delete_melt` can put back exactly that and a melt entered by
    mistake leaves no residue in a pile's cost basis.

    The bar inherits `in_cost` — the whole cost basis of everything that went
    in, unchanged. Melting does not make gold cheaper or dearer; it only makes
    it a different shape. Carrying the basis across is what lets a bar that is
    later re-melted, or sold, still know what it cost the shop.

    `fee_weight` is the ذوبکاری, and it is paid in metal rather than money:
    the melter hands back the bar minus his own grams. So what lands on the
    shelf is the NET, and the gross is kept only because the furnace's own
    loss is a statement about the gross and nothing else.
    """
    conn = db()
    day = _day(body.get("day"))
    out_w = _f(body.get("out_weight"))
    # A bar can come out of the furnace before the assay comes back — that is
    # exactly what «شرطی» means — so it is carried at a provisional ۷۵۰ and
    # the shelf lists it apart until the lab answers.
    conditional = 1 if body.get("conditional") else 0
    out_p = _f(body.get("out_purity")) or (BASE_PURITY if conditional else 0.0)
    fee_w = max(0.0, _f(body.get("fee_weight")))
    if out_w <= 0:
        raise GoldError("وزن آبشده بعد از ذوب را بنویس.")
    if out_p <= 0:
        raise GoldError("عیار آبشده بعد از ذوب را بنویس.")
    if out_p > 1000:
        raise GoldError("عیار از ۱۰۰۰ بیشتر نمی‌شود.")
    if fee_w >= out_w:
        raise GoldError(
            "هزینهٔ ذوبکاری (%s گرم) از خودِ آبشده (%s گرم) کمتر باید باشد."
            % (_q(fee_w), _q(out_w)))

    wanted = []
    for line in (body.get("lines") or []):
        iid = _i((line or {}).get("item_id"))
        w = _f((line or {}).get("weight"))
        n = _f((line or {}).get("count"))
        if not iid or (w <= 0 and n <= 0):
            continue
        wanted.append((iid, w, n))
    if not wanted:
        raise GoldError("مشخص کن چه چیزی توی کوره رفت.")

    tag, lab = _s(body.get("tag"), 40), _s(body.get("lab"), 60)
    with _DB_LOCK:
        try:
            lines, in_w, in_real, in_cost = [], 0.0, 0.0, 0.0
            for iid, w, n in wanted:
                row = conn.execute(
                    "SELECT id,name,cls,weight,count,purity,real750,cost750 "
                    "FROM gs_item WHERE id=? AND owner=?",
                    (iid, owner)).fetchone()
                if not row:
                    raise GoldError("یکی از قطعه‌هایی که انتخاب کردی پیدا نشد.")
                if row["cls"] not in MELTABLE:
                    raise GoldError("«%s» ذوب‌کردنی نیست." % row["name"])

                if row["cls"] == "coin":
                    # Counted, not weighed: the shelf loses DANEH and its
                    # `weight` column — the weight of one coin — must not be
                    # touched, or the row would start lying about the next one.
                    unit_w = _f(row["weight"])
                    if unit_w <= 0.0005:
                        raise GoldError(
                            "اول وزن یک دانه «%s» را توی موجودی بنویس تا "
                            "بشود ذوبش کرد." % row["name"])
                    n = n or (w / unit_w)
                    if _f(row["count"]) + 1e-6 < n:
                        raise GoldError(
                            "«%s» فقط %s دانه دارد — بیشتر از آن توی کوره "
                            "نمی‌رود." % (row["name"], _q(row["count"])))
                    w = n * unit_w
                    real = cost = to750_exact(w, row["purity"])
                    conn.execute(
                        "UPDATE gs_item SET count=count-? WHERE id=? AND owner=?",
                        (n, iid, owner))
                else:
                    n = 0.0
                    if _f(row["weight"]) + 0.0005 < w:
                        raise GoldError(
                            "«%s» فقط %s گرم دارد — بیشتر از آن توی کوره "
                            "نمی‌رود." % (row["name"], _q(row["weight"])))
                    real, cost = _draw_share(conn, owner, iid, w,
                                             row["purity"], 0.0)
                    conn.execute(
                        "UPDATE gs_item SET weight=weight-?, real750=real750-?, "
                        "cost750=cost750-? WHERE id=? AND owner=?",
                        (w, real, cost, iid, owner))
                lines.append({"item_id": iid, "name": row["name"],
                              "cls": row["cls"], "weight": r6(w),
                              "count": r6(n),
                              "real750": r6(real), "cost750": r6(cost),
                              "purity": r2(real / w * BASE_PURITY) if w else 0})
                in_w += w
                in_real += real
                in_cost += cost

            out750 = to750_exact(out_w, out_p)
            fee750 = to750_exact(fee_w, out_p)
            # The bar lands like any other parcel of آبشده: its own row, named
            # by عیار and انگ and lab, because that is what tells two bars
            # apart — and a bar out of our own furnace is no exception. A pile
            # named on the form is an instruction to pour it onto that one.
            item_id = melted_item(owner, _s(body.get("pile"), 80), out_p,
                                  tag, lab, create=True,
                                  conditional=conditional)
            conn.execute(
                "UPDATE gs_item SET weight=weight+?, real750=real750+?, "
                "cost750=cost750+? WHERE id=? AND owner=?",
                (out_w - fee_w, out750 - fee750, in_cost, item_id, owner))

            cur = conn.execute(
                "INSERT INTO gs_melt(owner,day,title,lines,in_weight,in_real,"
                "in_cost,out_weight,out_purity,out750,fee_weight,item_id,tag,"
                "lab,note,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (owner, day, "",
                 json.dumps(lines, ensure_ascii=False),
                 r6(in_w), r6(in_real), r6(in_cost), r6(out_w), r2(out_p),
                 r6(out750), r6(fee_w), item_id, tag, lab,
                 _s(body.get("note"), 500), now_iso()))
            _prune_shelf(conn, owner, [i for i, _w, _n in wanted] + [item_id])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return cur.lastrowid


def delete_melt(owner, mid):
    """Un-melt: the bar comes off the shelf and every pile gets its gold back.

    Refused, rather than forced, when the bar is no longer there. Half-undoing
    a melt would leave a pile holding metal it does not have — and the number
    that goes wrong is the cost basis, which nobody would ever notice until a
    melt three months later reported a profit it did not make.

    What comes off the bar is the NET — what the melt actually put there — and
    what goes back is what each line recorded giving up, in the measure it was
    taken in: grams off a pile, دانه off a bag of coins.
    """
    conn = db()
    mid = int(mid)
    with _DB_LOCK:
        row = conn.execute("SELECT * FROM gs_melt WHERE id=? AND owner=?",
                           (mid, owner)).fetchone()
        if not row:
            return
        try:
            fee_w = _f(_key(row, "fee_weight"))
            net_w = _f(row["out_weight"]) - fee_w
            net750 = _f(row["out750"]) - to750_exact(fee_w, _f(row["out_purity"]))
            in_cost = _f(row["in_cost"])
            if row["item_id"]:
                bar = conn.execute(
                    "SELECT name, weight FROM gs_item WHERE id=? AND owner=?",
                    (row["item_id"], owner)).fetchone()
                if bar and _f(bar["weight"]) + 0.0005 < net_w:
                    raise GoldError(
                        "این ذوب برگشت نمی‌خورد: از «%s» فقط %s گرم مانده و "
                        "این ذوب %s گرم گذاشته بود. اول آن فروش‌ها را پاک کن."
                        % (bar["name"], _q(bar["weight"]), _q(net_w)))
                if bar:
                    conn.execute(
                        "UPDATE gs_item SET weight=weight-?, real750=real750-?,"
                        " cost750=cost750-? WHERE id=? AND owner=?",
                        (net_w, net750, in_cost, row["item_id"], owner))
            touched = []
            for line in _json_list(row["lines"]):
                iid = _i(line.get("item_id"))
                if not iid:
                    continue
                count = _f(line.get("count"))
                if count:
                    conn.execute(
                        "UPDATE gs_item SET count=count+?, archived=0 "
                        "WHERE id=? AND owner=?", (count, iid, owner))
                else:
                    conn.execute(
                        "UPDATE gs_item SET weight=weight+?, real750=real750+?, "
                        "cost750=cost750+?, archived=0 WHERE id=? AND owner=?",
                        (_f(line.get("weight")), _f(line.get("real750")),
                         _f(line.get("cost750")), iid, owner))
                touched.append(iid)
            conn.execute("DELETE FROM gs_melt WHERE id=? AND owner=?",
                         (mid, owner))
            _prune_shelf(conn, owner, touched + [row["item_id"]])
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _read_legacy(d):
    """Give a row written before the delivery switch existed its intent back.

    Every sale before 2026-08-19 moved money only, which under today's rules
    means «handed over». Without this, reopening one of them for edit would
    show «تحویل نشد» and saving it would quietly invent a weight debt that
    never existed — the worst kind of bug, because the shopkeeper would be
    looking at a form they only meant to fix a typo in.
    """
    if not d.get("trade") and d.get("kind") in ("sell", "buy"):
        d["trade"] = "item"
        if not d.get("gold"):
            d["delivered"] = 1
    # Ledger columns describe the CUSTOMER'S debt (positive = they owe us).
    # Activity screens describe the SHOP'S asset flow (positive = came to
    # us).  Keep both representations explicit so balance arithmetic and bank
    # statements stay untouched while customer rows cannot accidentally reuse
    # the opposite sign convention.
    d["activity_money"] = rm(-_f(d.get("money")))
    d["activity_gold"] = r3(-_f(d.get("gold")))
    d["activity_pend"] = r3(-_f(d.get("pend")))
    if (d.get("kind") in ("sell", "buy") and d.get("delivered")):
        sign = 1 if d["kind"] == "sell" else -1
        trade = d.get("trade") or ""
        unit = d.get("unit") or ""
        if trade in ("item", "gold", "melted", "scrap") and not unit:
            d["activity_gold"] = r3(sign * to750(
                d.get("weight"), d.get("purity")))
        elif (trade in ("coin", "currency", "silver") or unit):
            d["activity_pend"] = r3(sign * unit_qty(
                unit, d.get("weight"), d.get("purity"), d.get("count")))
    return d


def _range(where, args, frm=None, to=None):
    """«از این تاریخ تا آن تاریخ» — the filter every history in this app takes.

    Written once and shared, because a range that means one thing on the
    customer card and another in the log is worse than no range at all. Both
    ends are inclusive, and either may be left out.
    """
    if frm:
        where.append("t.day>=?")
        args.append(_day(frm))
    if to:
        where.append("t.day<=?")
        args.append(_day(to))
    return where, args


def txns(owner, limit=400, customer_id=None, day=None, kind=None,
         frm=None, to=None):
    conn = db()
    where, args = ["t.owner=?"], [owner]
    if customer_id:
        where.append("t.customer_id=?")
        args.append(customer_id)
    if day:
        where.append("t.day=?")
        args.append(day)
    if kind:
        where.append("t.kind=?")
        args.append(kind)
    _range(where, args, frm, to)
    sql = ("SELECT t.*, c.name AS customer_name, b.name AS bank_name, "
           "k.name AS cat_name, k.icon AS cat_icon, k.side AS cat_side, "
           "i.name AS item_name, p.name AS peer_name, "
           "s.bank_id AS settle_bank_id, s.total AS settle_amount "
           "FROM gs_txn t "
           "LEFT JOIN gs_customer c ON c.id=t.customer_id AND c.owner=t.owner "
           "LEFT JOIN gs_customer p ON p.id=t.peer_id AND p.owner=t.owner "
           "LEFT JOIN gs_bank b ON b.id=t.bank_id AND b.owner=t.owner "
           "LEFT JOIN gs_cat k ON k.id=t.cat_id AND k.owner=t.owner "
           "LEFT JOIN gs_item i ON i.id=t.item_id AND i.owner=t.owner "
           "LEFT JOIN gs_txn s ON s.source_invoice_id=t.id AND s.owner=t.owner "
           "WHERE " + " AND ".join(where)
           + " ORDER BY t.day DESC, t.id DESC LIMIT ?")
    args.append(int(limit))

    out = []
    for r in conn.execute(sql, args):
        d = dict(r)
        # Surface settlement info as extra fields without overwriting the
        # invoice's own bank_id.  Drop the raw join columns either way.
        sb = d.pop("settle_bank_id", None)
        sa = d.pop("settle_amount", None)
        if sb:
            d["settle_bank_id"] = sb
            d["settle_amount"] = sa
        out.append(_read_legacy(d))
    return _attach_gems(conn, out)


def statement(owner, customer_id, frm=None, to=None):
    """A customer's full history with BOTH running balances beside each line.

    Read oldest-first so the running totals mean what they say, then handed to
    the page newest-first, which is the order a person actually reads.

    A date range narrows what is SHOWN and never what is counted: the balance
    at the top is still today's balance, and every line still carries the
    running total it really had. A statement whose running balance restarted
    at zero on the first of the month would be a statement that disagrees with
    the card it is printed on.
    """
    conn = db()
    cust = conn.execute("SELECT * FROM gs_customer WHERE id=? AND owner=?",
                        (customer_id, owner)).fetchone()
    if not cust:
        raise GoldError("این مشتری پیدا نشد.")
    sql = ("SELECT t.*, b.name AS bank_name, i.name AS item_name, "
        "k.side AS cat_side, k.name AS cat_name, "
        "p.name AS peer_name, "
        "s.bank_id AS settle_bank_id, s.total AS settle_amount "
        "FROM gs_txn t "
        "LEFT JOIN gs_customer p ON p.id=t.peer_id AND p.owner=t.owner "
        "LEFT JOIN gs_bank b ON b.id=t.bank_id AND b.owner=t.owner "
        "LEFT JOIN gs_cat k ON k.id=t.cat_id AND k.owner=t.owner "
        "LEFT JOIN gs_item i ON i.id=t.item_id AND i.owner=t.owner "
        "LEFT JOIN gs_txn s ON s.source_invoice_id=t.id AND s.owner=t.owner "
        "WHERE t.customer_id=? AND t.owner=? ORDER BY t.day, t.id")

    rows = []
    for r in conn.execute(sql, (customer_id, owner)):
        d = dict(r)
        sb = d.pop("settle_bank_id", None)
        sa = d.pop("settle_amount", None)
        if sb:
            d["settle_bank_id"] = sb
            d["settle_amount"] = sa
        rows.append(_read_legacy(d))
    _attach_gems(conn, rows)
    has_open = any(r.get("kind") == "open" for r in rows)
    m, g = ((0.0, 0.0) if has_open
            else (float(cust["open_money"]), float(cust["open_gold"])))
    pend = {}
    for r in rows:
        m += r["money"]
        g += r["gold"]
        if r["unit"] and r["pend"]:
            pend[r["unit"]] = r3(pend.get(r["unit"], 0) + r["pend"])
        r["run_money"] = rm(m)
        r["run_gold"] = r3(g)
        r["run_pend"] = r3(pend.get(r["unit"], 0)) if r["unit"] else 0.0
        r["unit_fa"] = unit_fa(r["unit"], owner) if r["unit"] else ""
    rows.reverse()
    pend = {k: v for k, v in pend.items() if abs(v) >= 0.0005}
    return {"customer": dict(cust), "rows": _in_range(rows, frm, to),
            "shown": len(_in_range(rows, frm, to)), "total_rows": len(rows),
            "money": rm(m), "gold": r3(g), "pend": pend}


def _in_range(rows, frm=None, to=None):
    frm = _day(frm) if frm else None
    to = _day(to) if to else None
    return [r for r in rows
            if (not frm or r["day"] >= frm) and (not to or r["day"] <= to)]


def bank_statement(owner, bank_id, frm=None, to=None):
    """What came into an account and what left it, line by line.

    Mohsen asked for this in the same breath as the customer card, and it is
    the same object: an account with a history. The only thing that differs is
    the sign — a bank's balance is `Σ−money`, because the money column is
    always written from the customer's side (see `bank_balances`). Getting
    that backwards would show every deposit as a withdrawal.
    """
    conn = db()
    bank = conn.execute("SELECT * FROM gs_bank WHERE id=? AND owner=?",
                        (int(bank_id), owner)).fetchone()
    if not bank:
        raise GoldError("این حساب پیدا نشد.")
    rows = [_read_legacy(dict(r)) for r in conn.execute(
        "SELECT t.*, c.name AS customer_name, k.name AS cat_name, "
        "k.side AS cat_side, k.icon AS cat_icon FROM gs_txn t "
        "LEFT JOIN gs_customer c ON c.id=t.customer_id AND c.owner=t.owner "
        "LEFT JOIN gs_cat k ON k.id=t.cat_id AND k.owner=t.owner "
        "WHERE t.bank_id=? AND t.owner=? ORDER BY t.day, t.id",
        (int(bank_id), owner))]
    run = float(bank["opening"])
    in_sum = out_sum = 0.0
    for r in rows:
        moved = -r["money"]
        run += moved
        r["moved"] = rm(moved)
        r["run_money"] = rm(run)
    for r in _in_range(rows, frm, to):
        if r["moved"] > 0:
            in_sum += r["moved"]
        else:
            out_sum += -r["moved"]
    rows.reverse()
    return {"bank": dict(bank), "rows": _in_range(rows, frm, to),
            "balance": rm(run), "opening": rm(bank["opening"]),
            "in_sum": rm(in_sum), "out_sum": rm(out_sum),
            "total_rows": len(rows)}


def cat_statement(owner, cat_id, frm=None, to=None):
    """One folder's whole history — «به این پوشه چی آمده و چی رفته».

    The amounts are reported as `moved`, which is the folder's OWN sign and
    not the ledger's: an income row is stored negative because that is what it
    does to a customer's balance, and printing that minus in front of «درآمد
    اجاره» has made the rent look like a loss on every screen it appeared on.
    Here, and everywhere a folder is shown, income is positive.
    """
    conn = db()
    cat = conn.execute("SELECT * FROM gs_cat WHERE id=? AND owner=?",
                       (int(cat_id), owner)).fetchone()
    if not cat:
        raise GoldError("این پوشه پیدا نشد.")
    rows = [_read_legacy(dict(r)) for r in conn.execute(
        "SELECT t.*, c.name AS customer_name, b.name AS bank_name "
        "FROM gs_txn t LEFT JOIN gs_customer c ON c.id=t.customer_id "
        "AND c.owner=t.owner "
        "LEFT JOIN gs_bank b ON b.id=t.bank_id AND b.owner=t.owner "
        "WHERE t.cat_id=? AND t.owner=? ORDER BY t.day DESC, t.id DESC",
        (int(cat_id), owner))]
    for r in rows:
        r["moved"] = rm(abs(r["money"]))
        # Every row in here belongs to THIS folder, including the حواله halves
        # that landed on it, so they all take the folder's sign — otherwise the
        # rent paid in by transfer would still print with its minus.
        r["cat_side"] = cat["side"]
        r["cat_icon"] = cat["icon"]
    shown = _in_range(rows, frm, to)
    return {"cat": dict(cat), "rows": shown,
            "sum": rm(sum(r["moved"] for r in shown)),
            "total": rm(sum(r["moved"] for r in rows)),
            "total_rows": len(rows)}


def item_statement(owner, item_id, frm=None, to=None):
    """«این جنس از کِی آمد و به کِی رفت» — one shelf row's whole life.

    موجودی answers «چقدر دارم». It could never answer the question a shop
    actually asks about a bar it is holding, or about a coin variety it has
    been trading all year: «فلان آبشده را از کی خریدم و به کی فروختم»، «هر
    ورود و خروجی که برای ربع ۸۶ داشتم را نشان بده».

    Two things make this different from a customer's statement.

    A row belongs to this item either because it MOVED the pile (`item_id`) or
    because somebody is owed one of them (`unit='item:N'`), and both belong in
    the same history — an undelivered sale is the most interesting line on the
    page precisely because the shelf did not move for it.

    And the running stock is walked BACKWARD from what is on the shelf right
    now, not forward from zero. The shelf can also be typed into by hand on
    the item form, so a total added up from the ledger alone would end at a
    number that disagrees with the row it is printed under. Walked back from
    today, the newest line always matches the shelf — which is the line
    anybody actually checks — and whatever is left over at the far end is
    stated honestly as an opening figure instead of being smeared over the
    lines.
    """
    conn = db()
    iid = int(item_id)
    item = conn.execute("SELECT * FROM gs_item WHERE id=? AND owner=?",
                        (iid, owner)).fetchone()
    if not item:
        raise GoldError("این جنس پیدا نشد.")
    rows = [_read_legacy(dict(r)) for r in conn.execute(
        "SELECT t.*, c.name AS customer_name, b.name AS bank_name, "
        "k.name AS cat_name, p.name AS peer_name FROM gs_txn t "
        "LEFT JOIN gs_customer c ON c.id=t.customer_id AND c.owner=t.owner "
        "LEFT JOIN gs_customer p ON p.id=t.peer_id AND p.owner=t.owner "
        "LEFT JOIN gs_bank b ON b.id=t.bank_id AND b.owner=t.owner "
        "LEFT JOIN gs_cat k ON k.id=t.cat_id AND k.owner=t.owner "
        "WHERE t.owner=? AND (t.item_id=? OR t.unit=? OR t.gem_item_id=? "
        "  OR t.id IN (SELECT txn_id FROM gs_txn_gem "
        "              WHERE owner=t.owner AND item_id=?)) "
        "ORDER BY t.day, t.id",
        (owner, iid, "item:%d" % iid, iid, iid))]
    _attach_gems(conn, rows)
    # A coin, a currency and a کالا are counted; everything else is weighed.
    counted = item["cls"] in ("coin", "currency", "stone")
    for r in rows:
        moved = (_STOCK_SIGN.get(r["kind"], 0)
                 if (r["item_id"] == iid and _moved_stock(r)) else 0)
        # THIS stone's weight on that entry, not the row's stone total: an
        # entry carrying a زمرد and eight برلیان moves each shelf by its own
        # line, and the برلیان page must not be shown the زمرد's grams too.
        mine = sum(_f(g.get("weight")) for g in (r.get("gems") or [])
                   if _i(g.get("item_id")) == iid)
        gem_moved = (_STOCK_SIGN.get(r["kind"], 0)
                     if (mine and _moved_stock(r)) else 0)
        r["moved_weight"] = r3(moved * _f(r["weight"]) + gem_moved * mine)
        r["moved_count"] = r3(moved * _f(r["count"]))
        r["moved"] = r["moved_count"] if counted else r["moved_weight"]
        r["unit_fa"] = unit_fa(r["unit"], owner) if r["unit"] else ""
    run_w, run_c = _f(item["weight"]), _f(item["count"])
    for r in reversed(rows):
        r["run_weight"] = r3(run_w)
        r["run_count"] = r3(run_c)
        r["run"] = r["run_count"] if counted else r["run_weight"]
        run_w -= r["moved_weight"]
        run_c -= r["moved_count"]
    shown = _in_range(rows, frm, to)
    return {"item": dict(item), "counted": counted,
            "rows": list(reversed(shown)),
            # What was already on the shelf before the first line of the whole
            # history — never of the RANGE, for the same reason a customer's
            # balance is today's and not the range's.
            "opening": r3(run_c if counted else run_w),
            "in_sum": r3(sum(r["moved"] for r in shown if r["moved"] > 0)),
            "out_sum": r3(-sum(r["moved"] for r in shown if r["moved"] < 0)),
            "total_rows": len(rows)}


# ── «چاپ رسید» — a statement on paper ───────────────────────────────────────
#
# The drawing lives in `gold_receipt.py`; what is here is the part that has to
# stay next to the ledger: which rows a receipt is allowed to contain, and what
# each of them SAYS.
#
# The one security rule: the request may name row ids, but it may never supply
# rows. Every line is re-read from `statement()` under the caller's own owner,
# and the ids only ever narrow that set. A receipt that printed numbers the
# browser sent would be a receipt anyone could forge into their own ledger.


def _txn_lines(row, owner):
    """One ledger row → the two lines a receipt prints for it.

    The heading is what the entry was CALLED; the small line under it is how
    it was arrived at — the weight, the عیار, the انگ, the bank it moved
    through. That second line is the whole reason a customer can check a
    receipt against their memory instead of against their trust.
    """
    kind = row.get("kind") or ""
    trade = row.get("trade") or ""
    delivered = bool(row.get("delivered"))
    unit = row.get("unit") or ""

    # Canonical default label distinguishing monetary trades from delivered goods:
    if kind == "buy":
        base_label = "خرید پولی" if not delivered else "خرید"
    elif kind == "sell":
        base_label = "فروش پولی" if not delivered else "فروش"
    elif kind == "gold_in" and row.get("mode") == RETURN_TO_US_MODE:
        base_label = "مرجوعی به ما"
    elif kind == "gold_out" and row.get("mode") == RETURN_TO_CUSTOMER_MODE:
        base_label = "مرجوعی به مشتری"
    elif kind == "gold_out" and (row.get("mode") or "") == RETURN_MODE:
        # Same movement as a خروج, and a different WORD — which is the whole
        # request. A customer holding this receipt has to read the sentence
        # they said at the counter.
        base_label = RETURN_FA
    elif kind == "settle" and (row.get("mode") or "") == "to_gold":
        # Not «تسویه»: no money moved, and a receipt that says otherwise is
        # the one piece of paper the customer keeps.
        base_label = "تبدیل سکه به وزن طلا"
    else:
        base_label = KINDS.get(kind, kind)

    raw_title = (row.get("title") or "").strip()
    if not raw_title or raw_title in ("خرید", "فروش", "خرید پولی",
                                      "فروش پولی", RETURN_FA):
        head = base_label
    else:
        head = raw_title

    bits = []
    if kind == "gold_in" and row.get("mode") == RETURN_TO_US_MODE:
        source_id = _i(row.get("source_delivery_id"))
        bits.append("از تحویل #%s" % source_id if source_id
                    else "منبع تحویل نامشخص (ثبت قدیمی)")
    if head != base_label:
        bits.append(base_label)

    # ── ضرر (شارژ مسدودی) ──────────────────────────────────────────────────
    # Said in its own words, and printed here rather than falling through the
    # invoice machinery below, because a ضرر's «نرخ» is a CHARGE and not a
    # market price: printing a مظنه beside it — which the gold branch would —
    # would read as a gold quote nobody gave.
    if kind == "damage":
        rate_fa = _fa_int(_f(row.get("rate")))
        if trade == "currency":
            bits.append("%s %s" % (gr_fa(row.get("count")),
                                   unit_fa(unit, owner)))
            bits.append("ضرر هر واحد %s" % rate_fa)
        else:
            bits.append("%s گرم %s"
                        % (gr_fa(row.get("weight")),
                           unit_fa(unit, owner) if trade == "silver" else "طلا"))
            if (row.get("mode") or "") == "line":
                bits.append("ضرر خطی %s (هر گرم %s)"
                            % (rate_fa,
                               _fa_int(damage_per_gram(row.get("rate"),
                                                       "line"))))
            else:
                bits.append("ضرر هر گرم %s" % rate_fa)
        bits.append("ما باید بدهیم" if _f(row.get("money")) < 0
                    else "ما باید بگیریم")
        if row.get("note"):
            bits.append(row["note"])
        return head, "، ".join(bits)

    is_currency = trade == "currency" or unit.startswith("cur:")
    is_coin = trade == "coin" or unit.startswith("coin:") or (
        unit.startswith("item:") and not _f(row.get("weight")))
    is_silver = trade == "silver" or unit == SILVER_UNIT or is_silver_unit(unit)
    is_gold = (trade in ("gold", "melted", "scrap") or (
        trade == "item" and (kind in ("buy", "sell", "gold_in", "gold_out") or _f(row.get("weight")) > 0))) and not is_currency and not is_coin and not is_silver

    # Weight and purity: only for physical metal (gold/silver), never coins or currencies
    if row.get("weight") and not is_currency and not is_coin:
        bits.append("%s: %s گرم عیار %s"
                    % ("وزن طلا" if row.get("gem_item_id") else "وزن",
                       gr_fa(row["weight"]), gr_fa(row.get("purity") or 0)))

    if row.get("count") and row.get("unit"):
        bits.append("%s %s" % (gr_fa(row["count"]),
                               unit_fa(row["unit"], owner)))

    # A coin taken below its own عیار says so, on the paper. «۳ عدد پارسیان»
    # at 740 and at 750 are two different deals, and the only place that
    # difference can be checked later is the document it was written on.
    if is_coin:
        deal, own = _f(row.get("purity")), _f(row.get("purity_real"))
        if deal and own and abs(own - deal) > 0.0005:
            bits.append("عیار برداشت %s (عیار خودش %s)"
                        % (gr_fa(deal), gr_fa(own)))

    # Historical rate for the transaction's specific commodity
    rate = 0.0
    if is_currency:
        if _f(row.get("count")) > 0 and _f(row.get("total")):
            rate = abs(_f(row.get("total"))) / _f(row.get("count"))
        else:
            rate = _f(row.get("rate"))
    elif is_coin:
        if _f(row.get("count")) > 0 and _f(row.get("total")):
            rate = abs(_f(row.get("total"))) / _f(row.get("count"))
        else:
            rate = _f(row.get("rate"))
    elif is_silver:
        rate = _f(row.get("rate"))
        if not rate and _f(row.get("weight")) and _f(row.get("total")):
            p_ratio = (_f(row.get("purity")) or 925.0) / 1000.0
            rate = abs(_f(row.get("total"))) / (_f(row.get("weight")) * p_ratio)
    elif is_gold:
        rate = _f(row.get("rate"))
    elif kind in ("buy", "sell", "settle") and _f(row.get("weight")) > 0:
        rate = _f(row.get("rate"))

    if rate > 0 and kind not in ("gold_in", "gold_out"):
        bits.append("نرخ %s" % _fa_int(rate))
        # «حتماً باید مظنه با مثقال نشان داده شود در خرید و فروش‌ها.» Half the
        # bazaar quotes the مثقال and half the گرم, and a receipt that carries
        # only one of them is a receipt the customer has to do arithmetic on.
        # The stored مظنه wins when there is one — it is what was actually
        # typed — and otherwise it is the same rate in the other unit.
        if is_gold:
            bits.append("مظنه %s"
                        % _fa_int(_f(row.get("mesghal"))
                                  or mesghal_from_gram18(rate)))
    # ── the words, before the arithmetic ────────────────────────────────────
    # A receipt's شرح line is finite: it is cut at two lines and the tail is
    # marked «…». What a customer checks a receipt WITH is the انگ, the name
    # of the piece and whatever the shopkeeper wrote down — and those were
    # last in the list, so they were the first thing dropped, while اجرت،
    # سود and مالیات (which the total already contains) survived. The order
    # is the fix; nothing is removed.
    # A شرطی parcel says so on the paper. Its ۷۵۰ is a placeholder, and a
    # receipt that prints the number without the word is a receipt that
    # states an assay nobody has made.
    if row.get("conditional") and trade == "melted":
        bits.append("آبشدهٔ شرطی (عیار موقت)")
    if trade == "melted" and row.get("tag"):
        bits.append("انگ %s" % row["tag"])
    if row.get("item_name"):
        bits.append(row["item_name"])
    # A note that repeats the name of the piece is one thing said twice, and
    # on a line that gets cut it is the tail of something else that pays.
    if row.get("note") and _s(row["note"], 200) != _s(row.get("item_name"), 200):
        bits.append(row["note"])
    # ── the stones ────────────────────────────────────────────────────────
    # One line per stone, because a ring with a زمرد and eight برلیان is a
    # receipt with two stone lines on it — and a customer checking the paper
    # against the piece in their hand is checking exactly those.
    stones = row.get("gems")
    if stones is None and (row.get("gem_item_id") or row.get("gem_label")):
        stones = [{"label": row.get("gem_label") or "نگین",
                   "qty": _f(row.get("gem_qty")),
                   "unit": row.get("gem_unit") or "g",
                   "value": _f(row.get("gem_value"))}]
    for g in (stones or []):
        bits.append("نگین: %s — %s %s"
                    % (g.get("label") or "نگین", gr_fa(g.get("qty")),
                       "قیراط" if g.get("unit") == "ct" else "گرم"))
    if stones:
        worth = sum(_f(g.get("value")) for g in stones)
        if row.get("kind") in ("buy", "sell"):
            bits.append("مبلغ نگین %s" % _fa_int(worth))
        elif worth:
            bits.append("ارزش مرجع نگین %s" % _fa_int(worth))
    goods_wage = (kind in ("gold_in", "gold_out") and trade == "item"
                  and (row.get("wage_kind") or "pct") == "pct"
                  and _f(row.get("wage_val")))
    if goods_wage:
        bits.append("اجرت %s٪" % gr_fa(row["wage_val"]))
        bits.append("وزن محاسباتی %s گرم" % gr_fa(abs(_f(row.get("gold")))))
    if row.get("wage_amt"):
        bits.append("اجرت %s" % _fa_int(row["wage_amt"]))
    # تخفیف is stated as its own line, in the words the counter used: what the
    # اجرت was, and how much came off it.
    if _f(row.get("disc_pct")) or _f(row.get("disc_val")):
        given = []
        if _f(row.get("disc_pct")):
            given.append("٪%s" % gr_fa(row["disc_pct"]))
        if _f(row.get("disc_val")):
            given.append(_fa_int(row["disc_val"]))
        bits.append("تخفیف " + " • ".join(given))
    if row.get("profit_amt"):
        bits.append("سود %s" % _fa_int(row["profit_amt"]))
    elif row.get("profit_pct"):
        if kind in ("gold_in", "gold_out"):
            bits.append("درصد %s٪" % gr_fa(row["profit_pct"]))
            if row.get("gold") and not goods_wage:
                bits.append("وزن محاسباتی %s گرم" % gr_fa(abs(_f(row.get("gold")))))
        else:
            bits.append("سود ٪%s" % gr_fa(row["profit_pct"]))
    if kind != "gold_out" and row.get("vat_amt"):
        bits.append("مالیات %s" % _fa_int(row["vat_amt"]))
    if trade == "melted" and row.get("lab"):
        bits.append("آزمایش %s" % row["lab"])
    if row.get("peer_label"):
        bits.append("طرف مقابل: %s" % row["peer_label"])
    if row.get("bank_name"):
        bits.append(row["bank_name"])
    # «، » and not the app's «•». At the 7pt this line is printed at, a bullet
    # and a Persian zero are the same small circle, and a detail line reading
    # «۱٬۵۰۰ دلار ۰ نرخ ۷٬۴۵۰٬۰۰۰» has a digit in it that is not a digit.
    return head, "، ".join(bits)


def _fa_int(v):
    import gold_receipt
    return gold_receipt.money(v)


def gr_fa(v):
    import gold_receipt
    return gold_receipt.grams(v)


def _receipt_flag(params, key, default=True):
    raw = (params.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    return raw not in ("0", "false", "no")


def receipt_pdf(owner, params):
    """Build the PDF and the name it should be saved under.

    Returns `(bytes, filename)`. Raises `GoldError` with a Persian message for
    anything the caller can fix.
    """
    import gold_receipt

    def one(key, default=None):
        return (params.get(key) or [default])[0] or default

    kind = one("kind", "customer")
    ident = _i(one("id"))
    frm, to = one("from"), one("to")
    ids = [n for n in (_i(x) for x in (one("ids") or "").split(",")) if n]
    conf = settings(owner)
    shop = conf.get("shop_name") or "عیار"
    currency = conf.get("currency") or "ریال"

    labels = {"debit": "بدهکار", "credit": "بستانکار", "amount": "مبلغ"}
    # The word that goes BESIDE a figure, as opposed to the one over the
    # column. Same reason `labels` exists: «۸۰٬۰۰۰٬۰۰۰ بدهکار» in a bank's
    # مانده column is money the shop has, described as a debt.
    side_labels = {"pos": "بدهکار", "neg": "طلبکار",
                   "pos_short": "بد", "neg_short": "طلب"}
    # A bank's positive balance is the shop's own money, so red and green swap
    # with the words.
    side_flip = False
    neutral, tone, force = False, None, {}

    if kind == "bank":
        data = bank_statement(owner, ident, frm, to)
        party = {"name": data["bank"]["name"], "kind": "حساب بانکی"}
        rows_all = data["rows"]
        total_rows = data["total_rows"]
        default_title = "صورت‌حساب بانکی"
        # «بدهکار/بستانکار» on a bank statement is a question about whose
        # books you are reading. «واریز/برداشت» is not — it is what happened
        # to the account, which is the only thing anyone reads this page for.
        labels = {"debit": "برداشت", "credit": "واریز", "amount": "مبلغ"}
        side_labels = {"pos": "موجودی", "neg": "اضافه‌برداشت",
                       "pos_short": "موجودی", "neg_short": "اضافه‌برداشت"}
        side_flip = True
        scales = [{"label": "مانده حساب",
                   "value": gold_receipt.money(data["balance"]),
                   "word": currency,
                   "color": gold_receipt.POS if data["balance"] >= 0
                   else gold_receipt.NEG}]
        # A bank's book is reported as `moved` (= −money), and the debit and
        # credit columns of this receipt are customer-perspective like the
        # rest of the ledger — so `moved` is flipped back here rather than the
        # column being re-labelled. Printing `moved` directly would put every
        # deposit under «بستانکار».
        money_of = lambda r: -float(r.get("moved") or 0)
    elif kind == "cat":
        data = cat_statement(owner, ident, frm, to)
        cat = data["cat"]
        income = cat.get("side") == "income"
        party = {"name": cat["name"],
                 "kind": "پوشهٔ " + ("درآمد" if income else "هزینه")}
        rows_all = data["rows"]
        total_rows = data["total_rows"]
        default_title = "گردش پوشه"
        # A folder is not an account and has none of an account's shape:
        # every row runs the same way (that is what a folder IS), it has no
        # running balance, and nobody countersigns the shop's own electricity
        # bill. Split columns put every row on one side and left the other
        # empty; a مانده column printed a zero on every line; and the totals
        # row announced the shop was «طلبکار» of its own utility bill.
        neutral = True
        tone = gold_receipt.POS if income else gold_receipt.NEG
        labels = {"amount": "درآمد" if income else "هزینه"}
        force = {"split": False, "balance": False, "gold_col": False,
                 "signature": False, "carry": False}
        scales = [{"label": "جمع این پوشه",
                   "value": gold_receipt.money(data["total"]),
                   "word": currency,
                   "color": tone}]
        money_of = lambda r: abs(float(r.get("moved") or 0))
    else:
        data = statement(owner, ident, frm, to)
        cust = data["customer"]
        party = {"name": cust["name"], "kind": cust.get("kind") or "مشتری",
                 "phone": cust.get("phone") or "",
                 "note": cust.get("note") or ""}
        rows_all = data["rows"]
        total_rows = data["total_rows"]
        default_title = "صورتحساب مشتری"
        scales = [
            {"label": "ترازوی پول",
             "value": gold_receipt.money(data["money"]) + " " + currency,
             "word": gold_receipt.side_word(data["money"]),
             "color": gold_receipt.side_color(data["money"])},
            {"label": "ترازوی وزن (گرم ۷۵۰)",
             "value": gold_receipt.grams(data["gold"]) + " گرم",
             "word": gold_receipt.side_word(data["gold"], 0.0005),
             "color": gold_receipt.side_color(data["gold"], 0.0005)},
        ]
        for unit, qty in sorted((data.get("pend") or {}).items()):
            scales.append({
                "label": "تعهد " + unit_fa(unit, owner),
                "value": "%s %s" % (gold_receipt.grams(qty),
                                    unit_suffix(unit)),
                "word": gold_receipt.side_word(qty, 0.0005),
                "color": gold_receipt.side_color(qty, 0.0005)})
        money_of = lambda r: float(r.get("money") or 0)

    picked = [r for r in rows_all if r["id"] in ids] if ids else list(rows_all)
    if ids and not picked:
        raise GoldError("هیچ‌کدام از سطرهای انتخاب‌شده در این بازه نبود.")
    if (params.get("order") or ["new"])[0] == "old":
        picked = list(reversed(picked))

    out_rows, debit, credit, gold_sum = [], 0.0, 0.0, 0.0
    for i, r in enumerate(picked, start=1):
        head, detail = _txn_lines(r, owner)
        amount = money_of(r)
        if amount > 0:
            debit += amount
        else:
            credit += -amount
        gold_sum += float(r.get("gold") or 0)
        out_rows.append({
            "n": i, "day": r.get("day"), "desc": head, "detail": detail,
            "money": amount, "gold": float(r.get("gold") or 0),
            "pend": float(r.get("pend") or 0),
            "unit_fa": r.get("unit_fa") or (unit_fa(r["unit"], owner)
                                            if r.get("unit") else ""),
            "run_money": r.get("run_money", 0), "run_gold": r.get("run_gold", 0),
        })

    # ── «نقل از قبل» ────────────────────────────────────────────────────
    #
    # Mohsen asked for it as an option, and it is the line that turns a page
    # of entries into a statement: where the account stood BEFORE the first
    # row printed here. Without it a receipt for شهریور opens mid-conversation
    # and the مانده column's first figure has no explanation.
    #
    # It is computed by walking one step back from the earliest row on the
    # page — `run_money` minus what that row itself did — rather than by
    # re-querying, so it is arithmetically guaranteed to agree with the column
    # beside it even when the rows were hand-picked and are not contiguous.
    #
    # It sits at the TOP of the table whichever way the rows are ordered: that
    # is where every Iranian ledger prints it, and «قبل از ستون شمارهٔ یک» is
    # exactly how it was asked for. It carries no ردیف number, because it is
    # not an entry — nothing happened on that line.
    #
    # And it DOES count toward the column totals. That is the whole point of
    # a brought-forward: with it in, بدهکار − بستانکار is the closing balance,
    # and the reader can check the bottom of the page against the top.
    carry_on = _receipt_flag(params, "carry", False)
    if carry_on and kind != "cat" and picked:
        first = min(picked, key=lambda r: (r.get("day") or "", r.get("id") or 0))
        if kind == "bank":
            c_money = (float(first.get("run_money") or 0)
                       - float(first.get("moved") or 0))
            # The debit/credit columns are customer-perspective everywhere in
            # this file, and a bank's book runs the other way — the same flip
            # `money_of` does for every other row on a bank statement.
            col_money, c_gold = -c_money, 0.0
        else:
            c_money = (float(first.get("run_money") or 0)
                       - float(first.get("money") or 0))
            c_gold = (float(first.get("run_gold") or 0)
                      - float(first.get("gold") or 0))
            col_money = c_money
        if col_money > 0:
            debit += col_money
        else:
            credit += -col_money
        gold_sum += c_gold
        out_rows.insert(0, {
            "n": "", "day": "", "desc": "نقل از قبل", "carry": True,
            "detail": "مانده‌ی حساب پیش از اولین سطر این صورتحساب",
            "money": col_money, "gold": c_gold, "pend": 0.0, "unit_fa": "",
            "run_money": c_money, "run_gold": c_gold,
        })

    # The balance the مانده column ends at, in that column's own perspective:
    # customer-books for a customer, the bank's own for a bank. A folder has
    # no مانده column at all.
    if kind == "bank":
        closing_balance = float(data.get("balance") or 0)
    elif kind == "cat":
        closing_balance = 0.0
    else:
        closing_balance = float(data.get("money") or 0)

    closing = []
    if kind == "customer":
        closing.append(("مانده حساب پولی",
                        "%s %s %s" % (gold_receipt.money(data["money"]),
                                      currency,
                                      gold_receipt.side_word(data["money"])),
                        gold_receipt.side_color(data["money"])))
        if abs(data["gold"]) > 0.0005:
            closing.append(("مانده حساب وزنی",
                            "%s گرم %s"
                            % (gold_receipt.grams(data["gold"]),
                               gold_receipt.side_word(data["gold"], 0.0005)),
                            gold_receipt.side_color(data["gold"], 0.0005)))

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    spec = {
        "shop": shop,
        "subtitle": conf.get("shop_note") or "دفتر حساب طلا و جواهر",
        "currency": currency,
        "title": _s(one("title"), 60) or default_title,
        "serial": _receipt_serial(kind, ident, now),
        "issued_day": now[:10],
        "issued_time": now[11:16],
        "party": party,
        "range": {"from": frm, "to": to},
        "logo": brand_logo(owner),
        # Counted off `picked`, not off `out_rows`: «نقل از قبل» is a balance
        # brought in, not one of the rows the receipt is showing, and a
        # statement that claimed «۴ سطر از ۵» while printing three entries
        # would be miscounting itself on its own front page.
        "shown_note": ("%s سطر انتخاب‌شده از %s سطر"
                       % (gold_receipt.fa_digits(len(picked)),
                          gold_receipt.fa_digits(total_rows))
                       if ids else
                       ("%s سطر از %s سطر نمایش داده شده"
                        % (gold_receipt.fa_digits(len(picked)),
                           gold_receipt.fa_digits(total_rows))
                        if total_rows > len(picked) else "")),
        "scales": scales,
        "rows": out_rows,
        "labels": labels,
        "side_labels": side_labels,
        "side_flip": side_flip,
        "neutral": neutral,
        "tone": tone,
        "totals": {"debit": debit, "credit": credit,
                   "net": (debit if neutral else debit - credit),
                   # What the مانده column CLOSES at, in that column's own
                   # perspective — not a sum of the printed rows, which only
                   # equals the balance when «نقل از قبل» is on.
                   "run": closing_balance,
                   "gold": gold_sum},
        "closing": closing,
        "note": _s(one("note"), 600),
        "footer": "عیار . سیستم حسابداری آنلاین",
        # `force` wins over the request: these are not preferences, they are
        # columns that have no meaning for this kind of account, and a page
        # printing a meaningless column is worse than one missing a column.
        "opts": dict({
            "summary": _receipt_flag(params, "summary"),
            "signature": _receipt_flag(params, "signature"),
            "phone": _receipt_flag(params, "phone", False),
            "balance": _receipt_flag(params, "balance"),
            "split": _receipt_flag(params, "split"),
            "totals": _receipt_flag(params, "totals"),
            "gold_col": _receipt_flag(params, "gold_col"),
            "landscape": _receipt_flag(params, "landscape", False),
            "draft": _receipt_flag(params, "draft", False),
            "carry": carry_on,
        }, **force),
    }
    blob = gold_receipt.build(spec)
    name = "%s-%s.pdf" % (_s(party["name"], 40).replace("/", "-") or "رسید",
                          now[:10])
    return blob, name


# ══ «پایان عیار» — a person-readable export of the whole ledger ═════════════
#
# Mohsen: «کاربر یک خروجی از اطلاعاتش داشته باشد … بکاپ حساب نمی‌شود.» So this
# is deliberately NOT `/backup`: it restores nothing and is not machine-
# readable. It is the shop's own books, typeset, for a shopkeeper who wants
# what عیار knows about them on paper or on a phone.
#
# Two rules keep it from being a way to fill the disk: nothing is written to
# disk at all — the document is built in memory and streamed straight out —
# and every list it reads is bounded, with the cut stated on the page rather
# than left for the reader to discover.

EXPORT_TXN_CAP = 4000
EXPORT_STATEMENT_CUSTOMERS = 300
EXPORT_STATEMENT_ROWS = 400
# …and a ceiling over the whole «ریز گردش» section, because the other two
# multiply: three hundred customers with four hundred rows each is a hundred
# and twenty thousand table rows assembled in memory, and a PDF nobody would
# open. The cut is stated on the page rather than left to be discovered.
EXPORT_STATEMENT_TOTAL = 5000


def _export_side(v, eps=0.5):
    return gold_receipt_module().side_word(v, eps)


def gold_receipt_module():
    import gold_receipt
    return gold_receipt


def export_pdf(owner, params):
    """Build «پایان عیار» over whichever parts were ticked.

    Returns `(bytes, filename)`; raises `GoldError` with a Persian message for
    anything the caller can fix.
    """
    import gold_receipt as R

    def one(key, default=None):
        return (params.get(key) or [default])[0] or default

    conf = settings(owner)
    shop = conf.get("shop_name") or "عیار"
    currency = conf.get("currency") or "ریال"
    wanted = [k for k in _s(one("parts", ""), 400).split(",")
              if k in R.BOOK_KEYS]
    # Order is the menu's order, not the order the checkboxes happened to be
    # ticked in: a document's contents page has to mean something.
    parts = [k for k in R.BOOK_KEYS if k in wanted]
    if not parts:
        raise GoldError("دست‌کم یک مورد را انتخاب کن.")

    data = {}
    gram18 = _f(conf.get("gram18"))

    def m(v):
        return R.money(v)

    def sided_money(v):
        if abs(v) <= 0.5:
            return {"t": "تسویه", "c": R.MUTED}
        return {"t": R.money(v) + " " + _export_side(v),
                "c": R.side_color(v), "b": True}

    def sided_gold(v):
        if abs(v) <= 0.0005:
            # A flat weight book is «nothing here», and «۰» in a column of
            # real weights reads as a measurement.
            return {"t": "—", "c": R.MUTED}
        return {"t": R.grams(v) + " " + _export_side(v, 0.0005),
                "c": R.side_color(v, 0.0005), "b": True}

    if "summary" in parts:
        pos = position(owner)
        data["summary"] = [
            ("پول نقد و بانک", m(pos.get("cash")) + " " + currency, None),
            ("طلب از مشتری‌ها", m(pos.get("receivable")) + " " + currency,
             R.POS),
            ("بدهی به مشتری‌ها", m(pos.get("payable")) + " " + currency,
             R.NEG),
            ("ترازوی پول", m(pos.get("net_money")) + " " + currency,
             R.side_color(-_f(pos.get("net_money")))),
            ("موجودی طلای مغازه", R.grams(pos.get("stock_gold")) + " گرم ۷۵۰",
             None),
            ("ترازوی وزن", R.grams(pos.get("net_gold")) + " گرم ۷۵۰",
             R.side_color(-_f(pos.get("net_gold")), 0.0005)),
            ("ارزش سکه‌ها", m(pos.get("coin_value")) + " " + currency, None),
            ("ارزش ارزها", m(pos.get("currency_value")) + " " + currency,
             None),
            ("ارزش نقره", m(pos.get("silver_value")) + " " + currency, None),
            ("نرخ گرم ۷۵۰ در روز خروجی", m(gram18) + " " + currency, None),
        ]

    custs = customer_balances(owner) if (
        "customers" in parts or "statements" in parts) else []

    if "customers" in parts:
        rows = []
        for i, c in enumerate(sorted(custs, key=lambda x: x["name"]), start=1):
            # Name the thing, not only how much of it: «۳ عدد» on a card
            # with three kinds of coin on it answers nothing.
            pend = "، ".join("%s %s %s" % (R.grams(q), unit_suffix(u),
                                           unit_fa(u, owner))
                             for u, q in sorted((c.get("pend") or {}).items()))
            rows.append({
                "n": R.fa_digits(i), "name": c["name"],
                "phone": (R.en_digits(c.get("phone")) if c.get("phone") else "—"),
                "money": sided_money(_f(c.get("money"))),
                "gold": sided_gold(_f(c.get("gold"))),
                "pend": pend or "—",
            })
        data["customers"] = rows

    if "statements" in parts:
        books = []
        active = [c for c in custs if c.get("txn_count")]
        budget = EXPORT_STATEMENT_TOTAL
        skipped = 0
        ordered = sorted(active, key=lambda x: x["name"])
        for c in ordered[:EXPORT_STATEMENT_CUSTOMERS]:
            if budget <= 0:
                skipped += 1
                continue
            st = statement(owner, c["id"])
            src = (st.get("rows") or [])[:EXPORT_STATEMENT_ROWS]
            rows, debit, credit, gsum = [], 0.0, 0.0, 0.0
            for i, r in enumerate(reversed(src), start=1):
                head, detail = _txn_lines(r, owner)
                amount = _f(r.get("money"))
                if amount > 0:
                    debit += amount
                else:
                    credit += -amount
                gsum += _f(r.get("gold"))
                rows.append({
                    "n": i, "day": r.get("day"), "desc": head,
                    "detail": detail, "money": amount,
                    "gold": _f(r.get("gold")), "pend": _f(r.get("pend")),
                    "unit_fa": r.get("unit_fa") or (
                        unit_fa(r["unit"], owner) if r.get("unit") else ""),
                    "run_money": r.get("run_money", 0),
                    "run_gold": r.get("run_gold", 0),
                })
            bal = "%s %s %s" % (R.money(st["money"]), currency,
                                _export_side(st["money"]))
            if abs(_f(st.get("gold"))) > 0.0005:
                bal += " • %s گرم %s" % (R.grams(st["gold"]),
                                         _export_side(st["gold"], 0.0005))
            budget -= len(rows)
            books.append({
                "name": c["name"], "balance": bal,
                "color": R.side_color(_f(st.get("money"))),
                "rows": rows,
                "totals": {"debit": debit, "credit": credit,
                           "net": debit - credit,
                           "run": _f(st.get("money")), "gold": gsum},
            })
        skipped += max(0, len(ordered) - EXPORT_STATEMENT_CUSTOMERS)
        data["statements"] = books
        if skipped:
            data["statements_note"] = (
                "%s حساب دیگر در این خروجی نیامد — برای هرکدام از روی کارت "
                "خودش «چاپ رسید» بگیر." % gold_receipt_module().fa_digits(
                    skipped))

    if "stock" in parts:
        rows = []
        for it in items(owner):
            if it.get("archived"):
                continue
            cls = CLS_FA.get(it.get("cls"), it.get("cls") or "—")
            if it.get("cls") in ("coin", "currency", "stone"):
                qty = "%s %s" % (R.grams(it.get("count")),
                                 "عدد" if it.get("cls") != "currency"
                                 else "واحد")
            elif it.get("cls") == "gem":
                # A stone is weighed in carats when that is how it was
                # entered; printing its grams is a different number.
                qty = ("%s قیراط" % R.grams(it.get("gem_carats"))
                       if it.get("measure_unit") == "ct"
                       else "%s گرم" % R.grams(it.get("gem_grams")))
            else:
                qty = "%s گرم" % R.grams(it.get("weight"))
            rows.append({
                "cls": cls, "name": it.get("name") or "—",
                # A dollar has no عیار, and the shelf's default 750 on one
                # is a number that means nothing and looks like it does.
                "purity": R.fa_digits(R.money(it.get("purity")))
                if (_f(it.get("purity"))
                    and it.get("cls") not in ("currency", "stone", "gem"))
                else "—",
                "qty": qty,
                "w750": R.grams(it.get("w750")) if _f(it.get("w750")) else "—",
                "value": m(it.get("value")),
            })
        data["stock"] = rows

    if "banks" in parts:
        data["banks"] = [{
            "name": b["name"], "card": R.fa_digits(b.get("card") or "—"),
            "n": R.fa_digits(b.get("txn_count") or 0),
            "balance": {"t": R.money(b.get("balance")),
                        "c": R.POS if _f(b.get("balance")) >= 0 else R.NEG,
                        "b": True},
        } for b in bank_balances(owner) if not b.get("archived")]

    if "cats" in parts:
        data["cats"] = [{
            "name": c["name"],
            "side": "درآمد" if c.get("side") == "income" else "هزینه",
            "n": R.fa_digits(c.get("count") or 0),
            "total": {"t": R.money(c.get("total")),
                      "c": R.POS if c.get("side") == "income" else R.NEG,
                      "b": True},
        } for c in cats(owner) if not c.get("archived")]

    if "txns" in parts:
        rows = []
        all_txns = txns(owner, limit=EXPORT_TXN_CAP)
        data["txns_note"] = ("تازه‌ترین %s سطر" % R.fa_digits(EXPORT_TXN_CAP)
                             if len(all_txns) >= EXPORT_TXN_CAP else "")
        for i, t in enumerate(reversed(all_txns), start=1):
            head, _detail = _txn_lines(t, owner)
            who = (t.get("customer_name") or t.get("bank_name")
                   or t.get("cat_name") or t.get("item_name") or "—")
            rows.append({
                "n": R.fa_digits(i), "day": R.jdate(t.get("day")),
                "kind": head, "who": who,
                "weight": R.grams(t.get("weight")) if _f(t.get("weight"))
                else "—",
                "total": m(t.get("total")) if _f(t.get("total")) else "—",
            })
        data["txns"] = rows

    if "cheques" in parts:
        data["cheques"] = [{
            "due": R.jdate(c.get("due_day")),
            "dir": "دریافتی" if c.get("dir") == "in" else "پرداختی",
            "who": c.get("customer_name") or c.get("bank_name") or "—",
            "serial": R.fa_digits(c.get("serial") or "—"),
            "status": CHEQUE_FA.get(c.get("status"), c.get("status") or "—"),
            "amount": {"t": R.money(c.get("amount")), "b": True},
        } for c in cheques(owner)]

    if "invest" in parts:
        # The field names here are `investments()`'s own, and they are not the
        # obvious ones: the principal is `principal_qty`/`principal_fa`, the
        # profit for a period is `monthly_profit`, and the date is
        # `next_due_day`. Guessing them produced a table of dashes that no
        # test caught, because the demo ledger has no contracts.
        data["invest"] = [{
            "who": v.get("customer_name") or "—",
            "unit": v.get("principal_fa") or "—",
            "qty": "%s %s" % (R.grams(v.get("principal_qty")),
                              v.get("principal_suffix") or ""),
            "profit": "%s %s" % (R.grams(v.get("monthly_profit")),
                                 v.get("profit_suffix") or ""),
            "due": (R.jdate(v.get("next_due_day"))
                    if v.get("next_due_day") else "—"),
            "status": ("سررسید گذشته" if v.get("overdue")
                       else ("فعال" if v.get("active") else "بسته")),
        } for v in investments(owner)]

    if "melt" in parts:
        data["melt"] = [{
            "day": R.jdate(mm.get("day")),
            "title": mm.get("title") or "ذوب",
            "in_w": R.grams(mm.get("in_weight")),
            "out_w": R.grams(mm.get("out_weight")),
            "purity": R.fa_digits(R.money(mm.get("out_purity"))),
            "profit": {"t": R.grams(mm.get("profit")),
                       "c": R.POS if _f(mm.get("profit")) >= 0 else R.NEG,
                       "b": True},
        } for mm in melts(owner, limit=500)]

    if "balance" in parts:
        bal = balance(owner)
        lines = []
        for ln in bal.get("lines") or []:
            lines.append({
                "name": ln.get("fa") or ln.get("key"),
                "group": "دارایی" if ln.get("group") == "asset" else "بدهی",
                "qty": (R.grams(ln.get("gold")) + " گرم"
                        if abs(_f(ln.get("gold"))) > 0.0005 else "—"),
                "value": {"t": R.money(ln.get("money")),
                          "c": R.POS if ln.get("group") == "asset" else R.NEG},
            })
        data["balance"] = {
            "note": "به نرخ روز %s" % R.jdate(bal.get("day")),
            "lines": lines,
            "totals": [
                ("جمع دارایی‌ها", R.grams(bal.get("assets")) + " گرم ۷۵۰",
                 R.POS),
                ("جمع بدهی‌ها", R.grams(abs(_f(bal.get("debts"))))
                 + " گرم ۷۵۰", R.NEG),
                ("خالص، به وزن", R.grams(bal.get("gold")) + " گرم ۷۵۰", None),
                ("خالص، به پول", R.money(bal.get("money")) + " " + currency,
                 None),
            ],
        }

    if "rates" in parts:
        rows = []
        for r in rates(owner, limit=120):
            extra = []
            for k, v in sorted((r.get("coins") or {}).items()):
                if _f(v):
                    extra.append("%s %s" % (unit_fa(k, owner), R.money(v)))
            for k, v in sorted((r.get("currencies") or {}).items()):
                if _f(v):
                    extra.append("%s %s"
                                 % ((conf.get("currencies") or {}).get(k, k),
                                    R.money(v)))
            rows.append({
                "day": R.jdate(r.get("day")),
                "gram18": R.money(r.get("gram18")),
                "mesghal": R.money(r.get("mesghal")),
                "silver": R.money(r.get("silver")) if _f(r.get("silver"))
                else "—",
                "extra": "، ".join(extra) or "—",
            })
        data["rates"] = rows

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    day, clock = now.split(" ")
    spec = {
        "shop": shop,
        "subtitle": conf.get("shop_note") or "دفتر حساب طلا و جواهر",
        "currency": currency,
        "title": "پایان عیار",
        "serial": _receipt_serial("book", owner, now),
        "issued_day": day,
        "issued_time": clock,
        "party": {"name": shop, "kind": "خروجی کامل اطلاعات"},
        "parts": parts,
        "data": data,
        "logo": brand_logo(owner),
        "labels": {"debit": "بدهکار", "credit": "بستانکار", "amount": "مبلغ"},
        "side_labels": {"pos": "بدهکار", "neg": "طلبکار",
                        "pos_short": "بد", "neg_short": "طلب"},
        "side_flip": False,
        "rows": [], "totals": {}, "closing": [],
        "footer": "عیار . سیستم حسابداری آنلاین",
        "opts": {"summary": False, "signature": False, "phone": False,
                 "balance": True, "split": True, "totals": True,
                 "gold_col": True, "landscape": _receipt_flag(
                     params, "landscape", False),
                 "draft": False, "carry": False},
    }
    safe = re.sub(r"[^\w\u0600-\u06FF \-]", "", shop).strip() or "ayar"
    return R.book(spec), "%s-پایان عیار-%s.pdf" % (safe, day)


def _receipt_serial(kind, ident, now):
    """«۱۴۰۵۰۶۰۳-۷-۰۹۳۲» — the day, the account, and the minute it was made.

    Not a stored sequence on purpose: nothing about a receipt is written back
    to the ledger, so printing one twice cannot change anything and reprinting
    yesterday's cannot renumber it. The minute is in there so two receipts for
    the same customer on the same day are still told apart.
    """
    import gold_receipt
    j = gold_receipt.g2j(int(now[0:4]), int(now[5:7]), int(now[8:10]))
    return gold_receipt.fa_digits(
        "%04d%02d%02d-%s%d-%s%s" % (j[0], j[1], j[2],
                                    {"bank": "B", "cat": "F"}.get(kind, "C"),
                                    ident, now[11:13], now[14:16]))


# ── settling, closing, and the shop's own position ──────────────────────────

def settle(owner, body):
    """«حساب کشویی» — turn a weight balance into a money balance, or back.

    Two entries would be the honest bookkeeping, but a shopkeeper says it in
    one breath («دوازده گرمش رو پول کن»), so it is one entry that moves both
    books at once, with the rate it used frozen into the row.
    """
    if body.get("to_gold") or body.get("target") == "gold":
        return convert_coin_to_gold(owner, body)
    cid = _i(body.get("customer_id"))
    if not cid:
        raise GoldError("مشتری را انتخاب کن.")
    day = _day(body.get("day"))
    unit = _s(body.get("unit"), 24)

    # The same move for a coin or a dollar: whatever is owed in kind becomes
    # owed in money, at a price frozen onto the row.
    if unit:
        st = statement(owner, cid)
        qty = _f(body.get("count")) or _f(st["pend"].get(unit))
        if not qty:
            raise GoldError("چیزی از این جنس بین شما باز نیست.")
        price = _f(body.get("unit_price")) or unit_price_of(
            unit, settings(owner), rate_row_for(owner, day), owner)
        if price <= 0:
            raise GoldError("اول قیمت امروزش را ثبت کن.")
        return add_txn(owner, {
            "kind": "settle", "customer_id": cid, "day": day, "unit": unit,
            "count": abs(qty), "weight": abs(qty), "purity": 1000,
            "unit_price": price, "total": abs(qty) * price,
            "reverse": qty < 0,
            "title": _s(body.get("title"), 120)
            or ("تسویه %s به پول" % unit_fa(unit, owner)),
            "note": _s(body.get("note"), 500),
        })

    rate = _f(body.get("rate")) or rate_for(owner, day)
    if rate <= 0:
        raise GoldError("اول نرخ امروز را ثبت کن.")
    # The BALANCE decides the direction and caps the amount; the form only
    # says how much of it. The sheet used to be filled with the signed
    # balance, so a shop that owed three grams saw «-3», typed «2» for two of
    # them — and the lost minus turned «we owe him less gold» into «we owe him
    # two more grams and he owes us their price». More than the balance is not
    # a تسویه either: it pushes the account past zero into a gold balance
    # nobody traded.
    owed = _f(statement(owner, cid)["gold"])
    if abs(owed) < 0.0005:
        raise GoldError("مانده وزنی صفر است؛ چیزی برای تسویه نیست.")
    grams = abs(_f(body.get("grams"))) or abs(owed)
    if grams > abs(owed) + 0.001:
        raise GoldError("ماندهٔ وزنی‌اش %s گرم است؛ بیشتر از آن تسویه نمی‌شود."
                        % _q(abs(owed)))
    return add_txn(owner, {
        "kind": "settle", "customer_id": cid, "day": day, "rate": rate,
        "weight": grams, "purity": BASE_PURITY,
        "total": grams * rate, "reverse": owed < 0,
        "title": _s(body.get("title"), 120) or "تسویه وزن به پول",
        "note": _s(body.get("note"), 500),
    })


def convert_coin_to_gold(owner, body):
    """تبدیل تعهد سکهٔ مشتری به وزن طلای معادل (عیار ۷۵۰).

    A customer owes (or is owed) coins; we agree that instead of returning
    or receiving coins, they owe (or are owed) the equivalent gold weight.
    This reduces the coin obligation and creates the equivalent gold weight
    obligation in the same customer account, preserving debtor/creditor
    direction, with no bank, cash, or physical inventory movement.
    """
    cid = _i(body.get("customer_id"))
    if not cid:
        raise GoldError("مشتری را انتخاب کن.")
    cust = db().execute("SELECT * FROM gs_customer WHERE id=? AND owner=?",
                        (cid, owner)).fetchone()
    if not cust:
        raise GoldError("این مشتری پیدا نشد.")

    unit = _s(body.get("unit"), 24)
    item_id = _i(body.get("item_id") or body.get("coin_id"))
    if item_id:
        unit = "item:%d" % item_id
    if not unit:
        raise GoldError("سکه را انتخاب کن.")

    item = None
    if unit.startswith("item:"):
        item = unit_item(owner, unit)
        if not item:
            raise GoldError("این سکه پیدا نشد.")
        if item.get("cls") != "coin":
            raise GoldError("این کالا سکه نیست.")
        weight = _f(item.get("weight"))
        purity = _f(item.get("purity"))
        name = item.get("name") or "سکه"
        item_id = item["id"]
    elif unit.startswith("coin:"):
        spec = COINS.get(unit[5:])
        if not spec:
            raise GoldError("این سکه پیدا نشد.")
        weight = _f(spec.get("g"))
        purity = _f(spec.get("purity"))
        name = spec.get("fa") or unit[5:]
        item_id = None
    else:
        raise GoldError("این سکه پیدا نشد.")

    if weight <= 0 or purity <= 0:
        raise GoldError("مشخصات وزن یا عیار این سکه برای تبدیل به طلا کامل نیست.")

    # ── عیارِ برداشت ────────────────────────────────────────────────────────
    # Mohsen: «پارسیان مثلا عیارش ۷۵۰ هست، ولی مدتی هست عیارهاش کمتر از ۷۵۰
    # وایمیسته — برای همین بعضی وقت‌ها مثل شکسته روی ۷۴۰ برمی‌داریم.»
    #
    # So the عیار a coin is TAKEN at is a term of the deal, exactly the way it
    # already is for شکسته (see `purity` / `purity_real` on gs_txn). The shelf
    # keeps the coin's real عیار — that is what the بیلان weighs the shop's own
    # metal with, and it must not move — and only this conversion, which is
    # the moment the coins become grams, is allowed to use the other number.
    # Left unsaid it IS the real one, which is what every conversion written
    # before today meant.
    taken = _f(body.get("purity")) or purity
    if not (1 <= taken <= 1000):
        raise GoldError("عیار برداشت باید بین ۱ تا ۱۰۰۰ باشد.")
    if taken > purity + 0.0005:
        raise GoldError(
            "عیار برداشت (%s) از عیار خودِ سکه (%s) بیشتر است — "
            "جایشان عوض نشده؟" % (_q(taken), _q(purity)))

    st = statement(owner, cid)
    open_qty = _f((st.get("pend") or {}).get(unit))
    if abs(open_qty) < 0.0005:
        raise GoldError("چیزی از این سکه در تعهد مشتری نیست.")

    count = abs(_f(body.get("count")))
    if not count:
        count = abs(open_qty)
    if count <= 0:
        raise GoldError("تعداد سکه را بنویس.")
    if count > abs(open_qty) + 0.0005:
        raise GoldError("تعداد انتخابی از ماندهٔ تعهد بیشتر است.")

    # Rounded ONCE, on the total. Rounding each coin to a milligram and then
    # multiplying is how ۲ × ۰٫۹۸۶۶ became ۱٫۹۷۴ instead of ۱٫۹۷۳ — see
    # [[gold-three-decimals]]: the milligram is where a weight STOPS, not a
    # place to pass an intermediate result through.
    single_w750 = to750(weight, taken)
    total_w750 = r3(to750_exact(weight * count, taken))
    if total_w750 <= 0:
        raise GoldError("وزن طلای معادل محاسبه نشد.")

    day = _day(body.get("day"))
    reverse = (open_qty < 0)  # if customer is creditor, reverse=True
    title = _s(body.get("title"), 120) or (
        "تبدیل %s عدد %s به %s گرم طلا%s"
        % (_q(count), name, _q(total_w750),
           ("" if abs(purity - taken) <= 0.0005
            else " (عیار برداشت %s)" % _q(taken))))
    note = _s(body.get("note"), 500)

    txn_row = {
        "kind": "settle",
        "customer_id": cid,
        "day": day,
        "unit": unit,
        "trade": "coin",
        "item_id": item_id,
        "count": count,
        "weight": weight * count,
        # The deal's عیار in `purity` and the metal's own in `purity_real` —
        # the same pair, meaning the same two things, as on every شکسته row.
        "purity": taken,
        "purity_real": purity if abs(purity - taken) > 0.0005 else 0.0,
        "gold_weight": total_w750,
        "to_gold": True,
        # The audit marker. A «settle» row carrying this is a coin obligation
        # restated in grams — never a payment — and the statement, the receipt
        # and the edit sheet all read it back as one.
        "mode": "to_gold",
        "total": 0.0,
        "reverse": reverse,
        "title": title,
        "note": note,
    }
    return add_txn(owner, txn_row)


# ── «تخفیف» ─────────────────────────────────────────────────────────────────
#
# Every account eventually stops on a number too small to chase: eight hundred
# toman, or four hundredths of a gram. Somebody waives it and the account
# closes. That waiver is not an «اصلاح» — nothing was mis-entered — and it is
# not a payment, because no money moved. It is a real cost or a real gain, and
# a shop that writes off a million a week and never sees the total is losing a
# salary a year invisibly.
#
# So a discount is booked in BOTH places at once: it moves the customer's
# balance to where it should be, and the very same row carries a `cat_id`, so
# it lands in the shop's own هزینه or درآمد the way a rent bill does. Which of
# the two depends on who was short:
#
#   • they owed us and we let it go  → we are out that money  → هزینه
#   • we owed them and they let it go → we kept that money    → درآمد
#
# The sign of the balance decides that, not a question on a form — asking
# would be asking the shopkeeper to reason about a direction they can already
# see on the card in front of them.

def _discount_cat(owner, side):
    conn = db()
    name, icon = DISCOUNT_CAT[side]
    row = conn.execute(
        "SELECT id FROM gs_cat WHERE owner=? AND side=? AND name=? LIMIT 1",
        (owner, side, name)).fetchone()
    if row:
        return row["id"]
    return save_cat(owner, {"side": side, "name": name, "icon": icon})


def discount(owner, body):
    """Write off what is left of a customer's balance, in either book.

    The money book and the weight book are settled independently and can lean
    opposite ways — a customer can owe us four hundred thousand and be owed
    two grams at the same time — so this writes up to TWO rows, each with its
    own direction and each landing in its own folder. Flattening them into one
    would put a gain and a loss in the same line and net them against each
    other, which is exactly the number this feature exists to keep apart.
    """
    cid = _i(body.get("customer_id"))
    if not cid:
        raise GoldError("مشتری را انتخاب کن.")
    st = statement(owner, cid)
    day = _day(body.get("day"))
    note = _s(body.get("note"), 500)

    # Blank means «all of it», which is what the button on the card says.
    amount = (_f(body.get("amount")) if body.get("amount") not in (None, "")
              else rm(st["money"]))
    grams = (_f(body.get("grams")) if body.get("grams") not in (None, "")
             else r3(st["gold"]))
    if abs(amount) < 0.5 and abs(grams) < 0.0005:
        raise GoldError("مانده‌ای برای تخفیف نمانده.")

    ids = []
    for value, is_gold in ((amount, False), (grams, True)):
        if (abs(value) < 0.0005) or (not is_gold and abs(value) < 0.5):
            continue
        # Positive = they were the debtor, so the shop is the one giving.
        given = value > 0
        side = "expense" if given else "income"
        row = {
            "kind": "discount", "customer_id": cid, "day": day,
            "cat_id": _discount_cat(owner, side),
            "reverse": not given,
            "title": _s(body.get("title"), 120) or (
                "تخفیف به مشتری" if given else "تخفیف از مشتری"),
            "note": note,
        }
        if is_gold:
            row.update(weight=abs(value), purity=BASE_PURITY, total=0)
        else:
            row.update(total=abs(value))
        ids.append(add_txn(owner, row))
    return {"ids": ids}


# ── «ضرر (شارژ مسدودی)» ─────────────────────────────────────────────────────
#
# Mohsen's brief: a charge that is worked out FROM a quantity and settled in
# money. So many grams of gold at so much damage a gram; so many grams of
# silver at so much a gram; so many dollars at so much a dollar. And the very
# first question is which way it runs — «ضرر را ما باید بدهیم» or «ضرر را ما
# باید بگیریم» — because the same arithmetic lands on opposite sides of the
# customer's card.
#
# Gold has one extra way of quoting the rate, and only gold: «خطی». A خط is
# quoted on the مثقال, and the number that turns a مثقال price into a gram-750
# price is already in this file and already trusted — `gram18_from_mesghal`,
# i.e. ÷ 4.3318. It is REUSED here rather than restated, so a خط of damage and
# a خط of price can never come to two different grams.

def damage_per_gram(rate, mode="gram"):
    """The damage on ONE gram, from a rate quoted per gram or per خط."""
    rate = _f(rate)
    return gram18_from_mesghal(rate) if mode == "line" else rate


def damage(owner, body):
    """Write one ضرر onto a customer's account. Money only; nothing moves."""
    cid = _i(body.get("customer_id"))
    if not cid:
        raise GoldError("مشتری را انتخاب کن.")
    side = _s(body.get("side"), 10)
    if side not in DAMAGE_SIDES:
        raise GoldError("مشخص کن ضرر را باید بدهیم یا بگیریم.")
    trade = _s(body.get("trade"), 12)
    if trade not in DAMAGE_TRADES:
        raise GoldError("جنسِ ضرر را انتخاب کن — طلا، نقره یا ارز.")
    mode = "line" if (_s(body.get("mode"), 8) == "line"
                      and trade == "gold") else "gram"
    if _s(body.get("mode"), 8) == "line" and trade != "gold":
        # Said out loud rather than quietly ignored: «خطی» is a gold quote,
        # and silently charging a silver line as a gram rate would be wrong by
        # a factor of four and a third.
        raise GoldError("«خطی» فقط برای طلاست؛ برای نقره نرخ گرمی بنویس.")
    rate = _f(body.get("rate"))
    if rate <= 0:
        raise GoldError("نرخ ضرر را بنویس.")

    row = {
        "kind": "damage", "customer_id": cid, "day": _day(body.get("day")),
        "trade": trade, "rate": rate, "mode": mode,
        "reverse": DAMAGE_SIDES[side] < 0,
        "note": _s(body.get("note"), 500),
    }
    if trade == "currency":
        unit = _open_unit_ok(owner, body.get("unit"))
        if not unit.startswith("cur:"):
            raise GoldError("ارز را انتخاب کن.")
        count = _f(body.get("count"))
        if count <= 0:
            raise GoldError("مقدار ارز را بنویس.")
        total = count * rate
        row.update(unit=unit, count=r3(count), unit_price=rate,
                   total=rm(total))
        what = "%s %s" % (_q(count), unit_fa(unit, owner))
    else:
        weight = r3(_f(body.get("weight")))
        if weight <= 0:
            raise GoldError("وزن را بنویس.")
        unit = ""
        if trade == "silver":
            unit = silver_unit(body.get("unit"))
            if unit not in SILVER_UNITS:
                raise GoldError("نوع نقره را انتخاب کن: 925، 995 یا 999.9.")
        per_gram = damage_per_gram(rate, mode)
        total = weight * per_gram
        row.update(weight=weight, unit=unit,
                   purity=silver_purity(unit) if unit else BASE_PURITY,
                   total=rm(total))
        what = "%s گرم %s" % (_q(weight), unit_fa(unit, owner) if unit else "طلا")
    if _f(row["total"]) < 0.5:
        raise GoldError("مبلغ ضرر صفر درآمد؛ مقدار و نرخ را چک کن.")
    row["title"] = _s(body.get("title"), 120) or (
        ("ضرر پرداختی — " if side == "pay" else "ضرر دریافتی — ") + what)
    return {"id": add_txn(owner, row)}


def discounts(owner, frm=None, to=None):
    """Every discount, and the one line Mohsen asked for: the برایند.

    Reported in both books and never netted across them. `net` is deliberately
    «what I gained minus what I gave» — a negative برایند means the shop has
    been the generous one, which is the answer the question is asking for.
    """
    conn = db()
    where, args = ["t.owner=?", "t.kind='discount'"], [owner]
    _range(where, args, frm, to)
    out = {"given_money": 0.0, "taken_money": 0.0,
           "given_gold": 0.0, "taken_gold": 0.0, "n": 0}
    rows = []
    for r in conn.execute(
            "SELECT t.*, c.name AS customer_name, k.name AS cat_name "
            "FROM gs_txn t LEFT JOIN gs_customer c ON c.id=t.customer_id "
            "AND c.owner=t.owner "
            "LEFT JOIN gs_cat k ON k.id=t.cat_id AND k.owner=t.owner WHERE "
            + " AND ".join(where)
            + " ORDER BY t.day DESC, t.id DESC", args):
        d = dict(r)
        out["n"] += 1
        # A row whose `money` went DOWN took value off the customer's debt —
        # the shop gave. The mirror row is the one the shop was handed.
        if d["money"] < 0:
            out["given_money"] += -d["money"]
        else:
            out["taken_money"] += d["money"]
        if d["gold"] < 0:
            out["given_gold"] += -d["gold"]
        else:
            out["taken_gold"] += d["gold"]
        rows.append(d)
    return {
        "given_money": rm(out["given_money"]), "taken_money": rm(out["taken_money"]),
        "given_gold": r3(out["given_gold"]), "taken_gold": r3(out["taken_gold"]),
        "net_money": rm(out["taken_money"] - out["given_money"]),
        "net_gold": r3(out["taken_gold"] - out["given_gold"]),
        "n": out["n"], "rows": rows[:60],
    }


# The three kinds of account a حواله can touch, and the column each one lives
# in. A folder («اجاره منزل», «خرید از امیر») is an account here in exactly the
# sense a person means it: money has to come from somewhere and go somewhere,
# and «somewhere» is not always a person or a bank.
_SIDE_COL = {"cust": "customer_id", "bank": "bank_id", "cat": "cat_id"}
_SIDE_TABLE = {"cust": "gs_customer", "bank": "gs_bank", "cat": "gs_cat"}
_SIDE_FA = {"cust": "مشتری", "bank": "حساب", "cat": "پوشه"}


def _side(owner, spec, fallback_id=0):
    """Resolve one end of a حواله into (kind, id, name).

    Accepts the old shape too — a bare customer id — because every حواله
    written before folders and banks joined in was customer-to-customer, and
    a stored form or an old client must keep working.
    """
    if isinstance(spec, dict):
        kind = _s(spec.get("kind"), 8) or "cust"
        sid = _i(spec.get("id"))
    else:
        kind, sid = "cust", _i(spec)
    if not sid:
        sid = _i(fallback_id)
    if kind not in _SIDE_COL or not sid:
        raise GoldError("هر دو طرف حواله را انتخاب کن.")
    row = db().execute("SELECT name FROM %s WHERE id=? AND owner=?"
                       % _SIDE_TABLE[kind], (sid, owner)).fetchone()
    if not row:
        raise GoldError("این %s پیدا نشد." % _SIDE_FA[kind])
    return {"kind": kind, "id": sid, "name": row["name"]}


def transfer(owner, body, _commit=True):
    """«حواله» — value moving between two accounts, with nothing leaving.

    علی owes 5,000 and محمد is owed 2,000. علی sends 2,000 to محمد and pays the
    rest into the bank: علی's debt drops to 3,000 and محمد is square. No money
    moved through the shop at all, and no bank account should pretend it did —
    which is exactly why this cannot be modelled as a payment plus a receipt.

    An account here is a customer, a bank, OR an expense/income folder, and
    the third one is what makes the other two honest. Two examples, both
    Mohsen's:

    • امیر rents a flat and pays 30 million into بانک ملی every month. Entered
      as a plain receipt, امیر turns into a creditor of the shop for money he
      never lent it. The money did come from somewhere, and that somewhere is
      the «اجاره منزل» folder — so a حواله from that folder onto امیر (or
      straight onto the bank) books the income and leaves his card at zero.

    • امیر owes 200 and I take 200 worth of goods from his shop instead of
      cash. Nothing moved through any bank, yet we are square: a حواله from
      امیر into an expense folder clears his debt and records the spending,
      which is precisely what happened.

    It is written as TWO rows sharing a `link`: value leaves one account and
    enters the other. Two rows rather than one, because a statement that does
    not show the حواله on BOTH cards is a statement one side will dispute, and
    because the two ends are not always the same kind of thing.

    Weight and coin transfers stay customer-to-customer: a bank does not hold
    grams, and neither does a folder. علی is owed 5 grams, محمد owes 2 — «از
    محمد به علی، ۲ گرم» settles محمد and leaves علی owed 3, with not a
    milligram moving.

    `mode: 'read'` is «حواله‌خوانی» — the same two rows, opposite arrow. علی
    holds 10 grams WITH the shop and says «۲ گرم از حساب من برای محمد بخون»:
    `from` is علی (the one already holding the balance), `to` is محمد (the
    one who ends up holding it), and both move the OPPOSITE way an ordinary
    حواله's from/to would — علی's balance shrinks toward zero exactly like an
    ordinary حواله's DESTINATION does, and محمد's grows away from zero exactly
    like an ordinary حواله's SOURCE does. See `_write_transfer`.
    """
    frm = _side(owner, body.get("from"), body.get("from_id"))
    to = _side(owner, body.get("to"), body.get("to_id"))
    if frm["kind"] == to["kind"] and frm["id"] == to["id"]:
        raise GoldError("حواله بین یک حساب با خودش معنی ندارد.")

    mode = _s(body.get("mode"), 8)
    if mode not in ("", "read"):
        mode = ""
    if mode == "read" and (frm["kind"] != "cust" or to["kind"] != "cust"):
        raise GoldError("حواله‌خوانی فقط بین دو مشتری معنی دارد.")

    amount = abs(_f(body.get("amount")))
    grams = abs(_f(body.get("grams")))
    unit = _s(body.get("unit"), 24)
    item_id = _i(body.get("item_id") or body.get("coin_id"))
    if item_id:
        item_row = db().execute("SELECT * FROM gs_item WHERE id=? AND owner=?",
                                (item_id, owner)).fetchone()
        if not item_row:
            raise GoldError("این سکه پیدا نشد.")
        if item_row["cls"] != "coin":
            raise GoldError("این کالا سکه نیست.")
        unit = "item:%d" % item_id
    elif unit and unit.startswith("item:"):
        iid = _i(unit[5:])
        item_row = db().execute("SELECT * FROM gs_item WHERE id=? AND owner=?",
                                (iid, owner)).fetchone()
        if not item_row:
            raise GoldError("این سکه پیدا نشد.")
        if item_row["cls"] != "coin":
            raise GoldError("این کالا سکه نیست.")
        item_id = iid
    elif unit and unit.startswith("coin:"):
        if unit[5:] not in COINS:
            raise GoldError("این سکه پیدا نشد.")
    elif unit:
        unit = silver_unit(unit)
        if unit not in SILVER_UNITS:
            raise GoldError("نوع جنس حواله معتبر نیست.")

    count = abs(_f(body.get("count")))
    if not amount and not grams and not count:
        raise GoldError("مبلغ یا وزن حواله را بنویس.")
    if count and not unit:
        raise GoldError("نوع جنس را انتخاب کن.")
    if unit and not count:
        raise GoldError("تعداد حواله را بنویس.")
    if (grams or count) and (frm["kind"] != "cust" or to["kind"] != "cust"):
        raise GoldError("حوالهٔ وزنی و جنسی فقط بین دو مشتری معنی دارد؛ "
                        "بانک و پوشه فقط پول جابه‌جا می‌کنند.")

    day = _day(body.get("day"))
    link = "tr-" + secrets.token_hex(6)
    note = _s(body.get("note"), 500)
    base = {
        "kind": "transfer", "day": day, "link": link, "unit": unit,
        "trade": ("silver" if is_silver_unit(unit) else "coin") if unit else "",
        "item_id": item_id or None,
        "count": count, "total": amount, "note": note, "mode": mode,
        # A weight حواله is stated in grams of 750; a حواله of coins or silver
        # carries its quantity in the unit's own measure, and `unit_qty` reads
        # it back out of the same two fields either way.
        "weight": count if unit else grams,
        "client_ref": _s(body.get("client_ref"), 60),
        "purity": silver_purity(unit) if is_silver_unit(unit) else
                  (1000 if unit else BASE_PURITY),
    }
    ids = []
    # The two halves are written one after the other, each committing itself.
    # If the second one cannot be written, the first must not survive alone —
    # a lone half is a movement on one card with no counterpart anywhere, and
    # it moves the shop's own position by the amount of the transfer.
    try:
        _write_transfer(owner, base, frm, to, ids, body, commit=_commit)
    except Exception:
        if not _commit:
            raise
        conn = db()
        with _DB_LOCK:
            conn.execute("DELETE FROM gs_txn WHERE owner=? AND link=?",
                         (owner, link))
            conn.commit()
        raise
    return {"ids": ids, "link": link}


def _write_transfer(owner, base, frm, to, ids, body, commit=True):
    reading = base.get("mode") == "read"
    for side, peer, out in ((frm, to, True), (to, frm, False)):
        # Which way the row's `money` must point to move THIS account the way
        # the arrow says. A customer's and a folder's balance IS the money
        # column; a bank's is its mirror (`bank_balances` sums −money), so the
        # bank end takes the opposite sign. Getting this wrong is silent: the
        # totals still add up, they are just about the wrong direction.
        leaving = -1 if out else +1
        # حواله‌خوانی runs the opposite way of an ordinary حواله: `frm` is the
        # one already HOLDING the balance and giving part of it away (moves
        # the way an ordinary حواله's destination would), `to` is the one who
        # ends up holding it (moves the way an ordinary حواله's source would).
        # `mode == "read"` is validated customer-to-customer only in
        # `transfer()`, so there is no bank side here to reason about.
        if reading:
            leaving = -leaving
        sign = -leaving if side["kind"] == "bank" else leaving
        if reading:
            title = _s(body.get("title"), 120) or (
                ("حواله‌خوانی به " + to["name"]) if out
                else ("حواله‌خوانی از " + frm["name"]))
        else:
            title = _s(body.get("title"), 120) or (
                ("حواله به " + to["name"]) if out else ("حواله از " + frm["name"]))
        row = dict(base, title=title, peer_kind=peer["kind"],
                   peer_label=peer["name"], reverse=(sign < 0))
        row[_SIDE_COL[side["kind"]]] = side["id"]
        if peer["kind"] == "cust":
            row["peer_id"] = peer["id"]
        if commit:
            ids.append(add_txn(owner, row))
        else:
            ids.append(_add_txn_uncommitted(owner, row, db()))


def _batch_identity(body):
    """Return stable request and payload fingerprints for retry detection."""
    ref = _s(body.get("batch_ref"), 120)
    if not ref:
        raise GoldError("شناسهٔ ثبت گروهی فرستاده نشد؛ دوباره تلاش کن.")
    ref_hash = hashlib.sha256(ref.encode("utf-8")).hexdigest()[:16]
    material = dict(body)
    material.pop("batch_ref", None)
    raw = json.dumps(material, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), default=str)
    body_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return "bt:%s:" % ref_hash, body_hash


def _batch_entries(body):
    entries = body.get("entries")
    if not isinstance(entries, list) or not entries:
        raise GoldError("حداقل یک مبلغ برای ثبت بنویس.")
    return entries


def _batch_retry(conn, owner, ref_prefix, body_hash, expected):
    old = list(conn.execute(
        "SELECT id,link,client_ref FROM gs_txn WHERE owner=? "
        "AND client_ref LIKE ? ORDER BY id", (owner, ref_prefix + "%")))
    if not old:
        return None
    stamp = ref_prefix + body_hash + ":"
    if any(not (r["client_ref"] or "").startswith(stamp) for r in old):
        raise GoldError("این ثبت گروهی قبلاً با اطلاعات دیگری فرستاده شده است.")
    if len(old) != expected:
        raise GoldError("ثبت گروهی قبلی ناقص است؛ پیش از تلاش دوباره آن را بررسی کن.")
    links = []
    for row in old:
        if row["link"] and row["link"] not in links:
            links.append(row["link"])
    return {"ids": [r["id"] for r in old], "links": links,
            "duplicate": True}


def add_money_batch(owner, body):
    """Atomically record independent money receipts or payments."""
    kind = _s(body.get("kind"), 16)
    if kind not in ("money_in", "money_out"):
        raise GoldError("ثبت گروهی فقط برای دریافت یا پرداخت پول است.")
    entries = _batch_entries(body)
    ref_prefix, body_hash = _batch_identity(body)
    conn = db()
    with _DB_LOCK:
        retry = _batch_retry(conn, owner, ref_prefix, body_hash, len(entries))
        if retry:
            return retry
        conn.execute("SAVEPOINT gold_money_batch")
        try:
            ids = []
            for index, entry in enumerate(entries):
                if not isinstance(entry, dict) or _f(entry.get("amount")) <= 0:
                    raise GoldError("مبلغ هر ردیف باید بیشتر از صفر باشد.")
                row = {
                    "kind": kind,
                    "customer_id": body.get("customer_id"),
                    "day": body.get("day"),
                    "note": body.get("note"),
                    "total": entry.get("amount"),
                    "bank_id": entry.get("bank_id"),
                    "client_ref": "%s%s:m:%d" % (ref_prefix, body_hash, index),
                }
                ids.append(_add_txn_uncommitted(owner, row, conn))
            conn.execute("RELEASE SAVEPOINT gold_money_batch")
            conn.commit()
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT gold_money_batch")
            conn.execute("RELEASE SAVEPOINT gold_money_batch")
            conn.rollback()
            raise
    return {"ids": ids, "links": [], "duplicate": False}


def transfer_batch(owner, body):
    """Atomically record several money transfers between the same two sides."""
    entries = _batch_entries(body)
    ref_prefix, body_hash = _batch_identity(body)
    conn = db()
    with _DB_LOCK:
        retry = _batch_retry(conn, owner, ref_prefix, body_hash, len(entries) * 2)
        if retry:
            return retry
        conn.execute("SAVEPOINT gold_transfer_batch")
        try:
            ids, links = [], []
            for index, entry in enumerate(entries):
                if not isinstance(entry, dict) or _f(entry.get("amount")) <= 0:
                    raise GoldError("مبلغ هر حواله باید بیشتر از صفر باشد.")
                one = {
                    "from": body.get("from"), "to": body.get("to"),
                    "day": body.get("day"), "note": body.get("note"),
                    "amount": entry.get("amount"),
                    "client_ref": "%s%s:t:%d" % (ref_prefix, body_hash, index),
                }
                result = transfer(owner, one, _commit=False)
                ids.extend(result["ids"])
                links.append(result["link"])
            conn.execute("RELEASE SAVEPOINT gold_transfer_batch")
            conn.commit()
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT gold_transfer_batch")
            conn.execute("RELEASE SAVEPOINT gold_transfer_batch")
            conn.rollback()
            raise
    return {"ids": ids, "links": links, "duplicate": False}


def close_day(owner, body):
    """«بستن شب» — the count that keeps a shop honest with itself.

    You type what the bank app actually shows. The book number is never
    overwritten by it; the DIFFERENCE is what gets recorded, because a
    reconciliation that silently corrects itself has told you nothing.
    """
    conn = db()
    day = _day(body.get("day"))
    entries = body.get("banks") or []
    books = {b["id"]: b["balance"] for b in bank_balances(owner)}
    saved = []
    with _DB_LOCK:
        for e in entries:
            bid = _i(e.get("id"))
            if bid not in books:
                continue
            book = rm(books[bid])
            real = rm(_f(e.get("real")))
            conn.execute(
                "INSERT INTO gs_close(owner,day,bank_id,book,real,diff,note,"
                "closed_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(owner,day,bank_id) DO UPDATE SET "
                "book=excluded.book, real=excluded.real, diff=excluded.diff, "
                "note=excluded.note, closed_at=excluded.closed_at",
                (owner, day, bid, book, real, rm(real - book),
                 _s(e.get("note"), 200), now_iso()))
            saved.append({"bank_id": bid, "book": book, "real": real,
                          "diff": rm(real - book)})
        conn.commit()
    return {"day": day, "banks": saved}


def closes(owner, limit=60):
    conn = db()
    return [dict(r) for r in conn.execute(
        "SELECT c.*, b.name AS bank_name FROM gs_close c "
        "LEFT JOIN gs_bank b ON b.id=c.bank_id AND b.owner=c.owner "
        "WHERE c.owner=? ORDER BY c.day DESC, c.id DESC LIMIT ?",
        (owner, limit))]


def position(owner):
    """The number nobody's software shows a gold dealer: are you long or short?

    Stock on the shelf is gold you own. Weight a customer owes you is gold you
    are owed. Weight you owe a customer is gold you must find. Add them with
    sign and you have your exposure — and with it, what a price move actually
    costs you tonight. A shop that is short 400 grams is running an unhedged
    bet the size of a small mortgage and usually has no idea.
    """
    conn = db()
    st = settings(owner)
    gram18 = float(st.get("gram18") or 0)

    stock = 0.0
    coin_value = silver_value = currency_value = goods_value = gem_value = 0.0
    silver_by_type = {key: {"weight": 0.0, "value": 0.0,
                            "rate": unit_price_of("silver:" + key, st,
                                                  rate_row_for(owner), owner)}
                      for key in SILVER_TYPES}
    for it in items(owner):
        if it["archived"]:
            continue
        if it["cls"] == "silver":
            silver_value += it["value"]
            key = it.get("silver_type") or ""
            if key in silver_by_type:
                silver_by_type[key]["weight"] += _f(it["weight"])
                silver_by_type[key]["value"] += _f(it["value"])
        elif it["cls"] == "currency":
            currency_value += it["value"]
        elif it["cls"] == "stone":
            goods_value += it["value"]
        elif it["cls"] == "gem":
            gem_value += it["value"]
        elif it["w750"]:
            stock += it["w750"]
        else:
            coin_value += it["value"]

    owed_to_us = owed_by_us = 0.0
    money_in = money_out = 0.0
    pend_open = {}
    for c in customer_balances(owner):
        if c["gold"] > 0:
            owed_to_us += c["gold"]
        else:
            owed_by_us += -c["gold"]
        if c["money"] > 0:
            money_in += c["money"]
        else:
            money_out += -c["money"]
        for unit, qty in (c.get("pend") or {}).items():
            pend_open[unit] = r3(pend_open.get(unit, 0) + qty)

    cash = sum(b["balance"] for b in bank_balances(owner) if not b["archived"])
    net_gold = r3(stock + owed_to_us - owed_by_us)

    # What a move in gold does to that exposure, tonight, in toman.
    shock = {}
    for pct in (1, 3, 5, 10):
        shock[str(pct)] = rm(net_gold * gram18 * pct / 100.0)

    row = conn.execute(
        "SELECT SUM(profit_amt) p, SUM(wage_amt) w, SUM(vat_amt) v "
        "FROM gs_txn WHERE owner=? AND kind='sell'", (owner,)).fetchone()

    return {
        "stock_gold": r3(stock),
        "owed_to_us_gold": r3(owed_to_us),
        "owed_by_us_gold": r3(owed_by_us),
        "net_gold": net_gold,
        "net_gold_value": rm(net_gold * gram18),
        "coin_value": rm(coin_value),
        "silver_value": rm(silver_value),
        "silver_by_type": {k: {"weight": r3(v["weight"]),
                                "value": rm(v["value"]),
                                "rate": rm(v["rate"])}
                           for k, v in silver_by_type.items()},
        "currency_value": rm(currency_value),
        "goods_value": rm(goods_value),
        "gem_value": rm(gem_value),
        "pend": {k: v for k, v in pend_open.items() if abs(v) >= 0.0005},
        "cash": rm(cash),
        "receivable": rm(money_in),
        "payable": rm(money_out),
        "net_money": rm(cash + money_in - money_out),
        "shock": shock,
        "lifetime_profit": rm((row["p"] or 0) + (row["w"] or 0)),
        "lifetime_vat": rm(row["v"] or 0),
        "gram18": gram18,
    }


# ── «تحلیل»: what the trades came to, and where the market went ─────────────
#
# The risk card on the home screen answers one question — «if the price moves
# tonight, what does my open position cost me?» This answers the other three,
# which are the ones a dealer actually argues about at the end of a month:
#
#   • برایند معاملات — of everything I bought and sold, what did I actually
#     make? Not «how much money passed through», which is the number every
#     accounting package proudly shows and which means nothing in this trade.
#   • اصل سرمایه — where is my capital sitting, and what is it exposed to?
#   • بازار — which way did gold, the coins, the dollar and silver move, and
#     what did that do to what I am holding?
#
# It is deliberately about ALL FOUR markets. A shop whose analysis covers only
# gold is blind to the tray of silver, the drawer of dollars and the coin
# bubble — which between them are usually where the surprises come from.

def _bucket_of(row):
    """Which market a sell/buy row is a bet on, and how much of it moved.

    Returns (key, kind, qty) — qty always in that market's own measure: grams
    of 750 for gold, pure grams for silver, pieces for coins and currency.
    """
    unit = _s(row["unit"], 24)
    if unit.startswith("item:") or unit.startswith("coin:"):
        return unit, "coin", _f(row["count"])
    if unit.startswith("cur:"):
        return unit, "currency", _f(row["count"])
    if unit == SILVER_UNIT or is_silver_unit(unit):
        return unit, "silver", unit_qty(unit, row["weight"],
                                        row["purity"], row["count"])
    return "gold", "gold", to750(row["weight"], row["purity"])


def _move_position(p, qty, amount, side):
    """Average-cost bookkeeping for one market, closing against itself.

    `side` is +1 for a buy, −1 for a sale. Adding to a position averages the
    cost in; trading against it CLOSES part of it and turns the difference into
    realized profit. Both directions are handled, because a gold shop is short
    as often as it is long — sell three coins you have not bought yet and the
    average that matters is the average you SOLD at.
    """
    if qty <= 0:
        return
    signed = qty * side
    price = amount / qty
    if abs(p["qty"]) < 1e-9 or (p["qty"] > 0) == (signed > 0):
        total = abs(p["qty"]) + qty
        p["avg"] = ((p["avg"] * abs(p["qty"])) + amount) / total if total else 0
        p["qty"] += signed
        return
    closed = min(qty, abs(p["qty"]))
    p["realized"] += closed * ((price - p["avg"]) if p["qty"] > 0
                               else (p["avg"] - price))
    left = qty - closed
    p["qty"] += signed
    if left > 1e-9:
        # The trade ran past flat and opened the opposite position.
        p["avg"] = price


def analysis(owner):
    conn = db()
    st = settings(owner)
    rate_row = rate_row_for(owner)
    gram18 = float(rate_row.get("gram18") or st.get("gram18") or 0)

    pos = {}

    def slot(key, kind):
        return pos.setdefault(key, {
            "key": key, "kind": kind, "fa": ("طلا" if key == "gold"
                                             else unit_fa(key, owner)),
            "suffix": ("گرم" if kind in ("gold", "silver") else "عدد"),
            "qty": 0.0, "avg": 0.0, "realized": 0.0, "n": 0,
            "bought": 0.0, "bought_val": 0.0,
            "sold": 0.0, "sold_val": 0.0,
            "first_day": None, "last_day": None})

    for row in conn.execute(
            "SELECT * FROM gs_txn WHERE owner=? AND kind IN ('sell','buy') "
            "ORDER BY day, id", (owner,)):
        key, kind, qty = _bucket_of(row)
        amount = abs(_f(row["total"]))
        if qty <= 0 or amount <= 0:
            continue
        p = slot(key, kind)
        p["n"] += 1
        p["first_day"] = p["first_day"] or row["day"]
        p["last_day"] = row["day"]
        if row["kind"] == "buy":
            p["bought"] += qty
            p["bought_val"] += amount
            _move_position(p, qty, amount, +1)
        else:
            p["sold"] += qty
            p["sold_val"] += amount
            _move_position(p, qty, amount, -1)

    books = []
    realized_total = unrealized_total = 0.0
    for p in pos.values():
        price_now = (gram18 if p["key"] == "gold"
                     else unit_price_of(p["key"], st, rate_row, owner))
        # A position valued at a price nobody has quoted is a guess wearing a
        # decimal point, so an unpriced market says so instead.
        unreal = (p["qty"] * (price_now - p["avg"])) if price_now else 0.0
        realized_total += p["realized"]
        unrealized_total += unreal
        books.append(dict(
            p,
            qty=r3(p["qty"]), avg=rm(p["avg"]), price_now=rm(price_now),
            value_now=rm(p["qty"] * price_now),
            bought=r3(p["bought"]), sold=r3(p["sold"]),
            bought_avg=rm(p["bought_val"] / p["bought"]) if p["bought"] else 0,
            sold_avg=rm(p["sold_val"] / p["sold"]) if p["sold"] else 0,
            realized=rm(p["realized"]), unrealized=rm(unreal),
            priced=bool(price_now)))
    books.sort(key=lambda b: -abs(b["value_now"] or b["sold_val"]))

    # ── where the market went ────────────────────────────────────────────
    hist = market_rates(owner, 400)

    def stamp_before(back):
        target = (datetime.now() - timedelta(days=back)).strftime("%Y-%m-%d")
        for r in hist:
            if r["day"] <= target:
                return r
        return None

    def price_in(stamp, key):
        if not stamp:
            return 0.0
        if key == "gold":
            return _f(stamp.get("gram18"))
        if key == SILVER_UNIT or is_silver_unit(key):
            base = _f(stamp.get("silver"))
            return (silver_prices(base).get(key[7:], 0.0)
                    if is_silver_unit(key) else base)
        if key.startswith("cur:"):
            code = key[4:]
            return (_f((stamp.get("currencies") or {}).get(code))
                    or (_f(stamp.get("usd")) if code == "USD" else 0.0))
        return _f((stamp.get("coins") or {}).get(key))

    watched = ["gold"] + list(SILVER_UNITS)
    for row in conn.execute("SELECT id FROM gs_item WHERE owner=? AND "
                            "cls='coin' AND archived=0 ORDER BY name", (owner,)):
        watched.append("item:%d" % row["id"])
    for code in sorted({k[4:] for k in list(pos) if k.startswith("cur:")}
                       | {c for c in (rate_row.get("currencies") or {})
                          if _f((rate_row.get("currencies") or {}).get(c))}):
        watched.append("cur:" + code)

    market = []
    now_stamp = hist[0] if hist else None
    for key in watched:
        now = (gram18 if key == "gold"
               else unit_price_of(key, st, rate_row, owner))
        if not now:
            continue
        line = {"key": key, "fa": ("طلا، گرم ۷۵۰" if key == "gold"
                                   else unit_fa(key, owner)),
                "now": rm(now), "kind": ("gold" if key == "gold" else
                                         "silver" if is_silver_unit(key) or key == SILVER_UNIT else
                                         "currency" if key.startswith("cur:")
                                         else "coin")}
        for back in (7, 30):
            was = price_in(stamp_before(back), key)
            line["d%d" % back] = rm(was)
            line["pct%d" % back] = r2((now - was) / was * 100) if was else 0.0
        # For a coin, the interesting half of the price is the half that is
        # not gold: the bubble is a separate bet and it moves on its own.
        if line["kind"] == "coin":
            row = unit_item(owner, key)
            # Same rule as بیلان: a bubble is a subtraction, so its inputs are
            # not rounded to the scale first.
            each = (to750_exact(row["weight"], row["purity"])
                    if row and _f(row["weight"]) else 0.0)
            if not each and row:
                spec = COINS.get(_s(row.get("unit"), 24)[5:])
                each = to750_exact(spec["g"], spec["purity"]) if spec else 0.0
            if each and gram18:
                intrinsic = each * gram18
                line["intrinsic"] = rm(intrinsic)
                line["bubble"] = rm(now - intrinsic)
                line["bubble_pct"] = r2((now - intrinsic) / now * 100)
        market.append(line)

    # ── where the capital is sitting ─────────────────────────────────────
    sheet = balance(owner)
    groups = {"cash": ("نقد و بانک", ("cash", "bank")),
              "gold": ("طلای موجودی", ("stock",)),
              "coin": ("سکه", ("coin_gold", "coin_bubble", "coin_other")),
              "silver": ("نقره", ("silver",)),
              "currency": ("ارز", ("currency",)),
              "stone": ("کالاها", ("stone",)),
              "street": ("دستِ مردم", ("receivable", "gold_recv")),
              "debt": ("بدهی‌ها", ("payable", "gold_pay"))}
    where = {}
    for line in sheet["lines"]:
        key = line["key"]
        slot_key = "street" if key.startswith("pend:") else None
        for gk, (fa, keys) in groups.items():
            if key in keys:
                slot_key = gk
                break
        if slot_key is None:
            slot_key = "street" if line["gold"] > 0 else "debt"
        g = where.setdefault(slot_key, {"key": slot_key,
                                        "fa": groups[slot_key][0],
                                        "gold": 0.0, "money": 0.0})
        g["gold"] += line["gold"]
        g["money"] += line["money"]
    assets = sum(g["money"] for g in where.values() if g["money"] > 0) or 0.0
    mix = []
    for g in where.values():
        mix.append({"key": g["key"], "fa": g["fa"], "gold": r3(g["gold"]),
                    "money": rm(g["money"]),
                    "pct": r2(g["money"] / assets * 100) if assets else 0.0})
    mix.sort(key=lambda x: -x["money"])

    # What a move in each market costs or pays tonight, on what is HELD.
    exposure = []
    for key, fa in (("gold", "طلا"), ("coin", "سکه"), ("silver", "نقره"),
                    ("currency", "ارز")):
        held = next((g["money"] for g in mix if g["key"] == key), 0.0)
        if key == "gold":
            # Gold exposure is not the shelf: it is the shelf plus what is
            # owed to us minus what we owe, which is the number the risk card
            # already lives on.
            p = position(owner)
            held = p["net_gold"] * gram18
        if abs(held) < 1:
            continue
        exposure.append({"key": key, "fa": fa, "value": rm(held),
                         "shock": {str(pct): rm(held * pct / 100.0)
                                   for pct in (1, 3, 5, 10)}})

    cash_money = next((g["money"] for g in mix if g["key"] == "cash"), 0.0)
    gold30 = next((m["pct30"] for m in market if m["key"] == "gold"), 0.0)
    return {
        "books": books,
        "market": market,
        "mix": mix,
        "assets": rm(assets),
        "exposure": exposure,
        "realized": rm(realized_total),
        "unrealized": rm(unrealized_total),
        "trades": sum(b["n"] for b in books),
        "gram18": gram18,
        "priced": bool(gram18),
        # The one sentence a money statement can never say: what standing in
        # cash cost, in gold, while the gram was moving.
        "cash": rm(cash_money),
        "cash_gold": r3(cash_money / gram18) if gram18 else 0.0,
        # Cash that sat still while the gram moved: what it was worth in grams
        # a month ago, minus what it is worth now.
        "cash_bled": r3((cash_money / gram18) * (gold30 / 100.0))
                     if gram18 and gold30 else 0.0,
        "gold_pct30": gold30,
        "stamps": len(hist),
    }


# ── «بیلان»: the whole shop weighed in gold ─────────────────────────────────
#
# The one question a gold dealer actually wants answered, and the one no
# accounting package will answer: «am I up or down IN GOLD?»
#
# Counting a shop in money is counting it with a ruler that shrinks. A year
# where the rial halves and the till doubles looks like a triumph on a money
# statement and is a standstill in the only unit that matters here. So every
# single thing the shop owns — the cash box, the card balances, the dollars in
# the drawer, the coins, the silver tray, what customers owe, what the shop
# owes — is divided by the day's gram and the whole business is expressed as
# ONE weight. Compare two of those weights a month apart and the answer is
# unarguable.
#
# The coins are the interesting part: a coin is priced at its market number,
# which is gold PLUS bubble, and the bubble is converted into grams too, at the
# same rate. That is precisely what Mohsen asked for, and it is right — the
# premium is real money that can be sold today, and it is also the part of the
# holding that can evaporate, so it is shown on its own line.

def balance(owner, day=None):
    day = _day(day or today())
    st = settings(owner)
    rate_row = rate_row_for(owner, day)
    gram18 = float(rate_row.get("gram18") or st.get("gram18") or 0)

    lines = []

    def add(key, fa, money=None, gold=None, hint="", group="asset"):
        """One line of the sheet, given in EITHER unit and stored in both.

        Exactly one of `money`/`gold` is the real input and the other is
        derived from it. Passing both would let a line be counted twice, which
        in a sheet whose only output is one total is the whole game.
        """
        if gold is None:
            gold = (float(money or 0) / gram18) if gram18 else 0.0
        elif money is None:
            money = float(gold) * gram18
        if abs(float(gold)) < 0.0005 and abs(float(money)) < 1:
            return
        lines.append({"key": key, "fa": fa, "money": rm(money), "gold": r3(gold),
                      "hint": hint, "group": group})

    # ── what is in the shop ──────────────────────────────────────────────
    cash = card = 0.0
    for b in bank_balances(owner):
        if b["archived"]:
            continue
        if b["kind"] == "cash":
            cash += b["balance"]
        else:
            card += b["balance"]
    add("cash", "صندوق نقد", money=cash, hint="پول نقد داخل مغازه")
    add("bank", "موجودی کارت‌ها و بانک", money=card)

    stock_gold = 0.0
    coin_gold = coin_bubble_gold = coin_money = coin_unknown = 0.0
    cur_money = 0.0
    silver_rows = {key: {"weight": 0.0, "money": 0.0}
                   for key in SILVER_TYPES}
    silver_unknown_weight = silver_unknown_money = 0.0
    stone_money = gem_money = 0.0
    coin_rows = []
    cur_rows = []
    for it in items(owner):
        if it["archived"]:
            continue
        cls = it["cls"]
        if cls == "coin":
            # The gold inside one of them, from the weight and عیار the shop
            # typed on the row. A row from an older build that never carried
            # either still falls back to the mint it named.
            # UNROUNDED, deliberately. The bubble below is `total − each ×
            # count`: a difference of two nearly equal numbers, which is the
            # one place a three-decimal weight is too coarse to be the input.
            # The demo shop's premium is ۰٫۰۰۸ گرم across twelve coins, and
            # rounding each coin's gold content to a milligram first erased it
            # entirely — the بیلان stopped mentioning the bubble at all.
            # `gold_each` keeps its `r3`: that one is printed, not subtracted.
            each = (to750_exact(it["weight"], it["purity"])
                    if _f(it.get("weight")) else 0.0)
            if not each:
                unit = it["unit"] or ""
                spec = COINS.get(unit[5:] if unit.startswith("coin:") else unit)
                each = to750_exact(spec["g"], spec["purity"]) if spec else 0.0
            price = it["live_price"] or it["unit_price"]
            money = it["count"] * price
            coin_money += money
            total_g = (money / gram18) if gram18 else 0.0
            if not each:
                # A coin row that never said WHICH coin it is has no known gold
                # content, and guessing one would put the whole holding in the
                # bubble line — a number that would then look terrifying and be
                # meaningless. It gets its own line until somebody names it.
                coin_unknown += total_g
                continue
            # The gold INSIDE the coin, and the premium on top of it, each in
            # grams — because they are two different bets wearing one price.
            intrinsic_g = each * it["count"]
            coin_gold += intrinsic_g
            coin_bubble_gold += total_g - intrinsic_g
            coin_rows.append({"fa": it["name"], "count": it["count"],
                              "price": rm(price), "gold": r3(total_g),
                              "bubble": r3(total_g - intrinsic_g)})
        elif cls == "currency":
            cur_money += it["value"]
            cur_rows.append({"fa": it["name"], "count": it["count"],
                              "price": it["live_price"],
                              "gold": r3(it["value"] / gram18 if gram18 else 0)})
        elif cls == "silver":
            key = it.get("silver_type") or ""
            if key in silver_rows:
                silver_rows[key]["weight"] += _f(it["weight"])
                silver_rows[key]["money"] += _f(it["value"])
            else:
                silver_unknown_weight += _f(it["weight"])
                silver_unknown_money += _f(it["value"])
        elif cls == "stone":
            stone_money += it["value"]
        elif cls == "gem":
            gem_money += it["value"]
        else:
            stock_gold += it["w750"]

    add("stock", "طلای موجودی", gold=stock_gold,
        hint="مصنوع و آبشده، معادل ۷۵۰")
    add("coin_gold", "طلای داخل سکه‌ها", gold=coin_gold, hint="بدون حباب")
    # The بیلان counts the bubble as an ASSET, and that is deliberate: the
    # premium is money the shop can sell today at that price, so leaving it out
    # would under-count a coin drawer by whatever the market is paying over
    # melt. It stays on its OWN line because it is a separate bet from the gold
    # underneath it — one that can evaporate without the gold moving at all.
    add("coin_bubble", "حباب سکه‌ها", gold=coin_bubble_gold,
        hint="مازاد قیمت سکه بر طلای داخلش — جزو دارایی توست")
    add("coin_other", "سکه‌های بدون وزن مشخص", gold=coin_unknown,
        hint="در «موجودی» وزن و عیار یک دانه‌شان را بنویس تا طلا و حبابشان جدا شود")
    add("currency", "ارز", money=cur_money)
    for key in SILVER_TYPES:
        row = silver_rows[key]
        add("silver:" + key, "نقره " + key, money=row["money"],
            hint=("%s گرم" % r3(row["weight"])) if row["weight"] else "")
    if silver_unknown_weight or silver_unknown_money:
        add("silver_unknown", "نقره (نیازمند بررسی عیار)", money=silver_unknown_money,
            hint=("%s گرم" % r3(silver_unknown_weight)) if silver_unknown_weight else "")
    add("stone", "کالاها", money=stone_money)
    add("gem", "سنگ و نگین", money=gem_money)

    # ── what is out on the street ────────────────────────────────────────
    recv = pay = 0.0
    owed_to_us = owed_by_us = 0.0
    pend_open = {}
    for c in customer_balances(owner):
        if c["archived"]:
            continue
        if c["money"] > 0:
            recv += c["money"]
        else:
            pay += -c["money"]
        if c["gold"] > 0:
            owed_to_us += c["gold"]
        else:
            owed_by_us += -c["gold"]
        for unit, qty in (c.get("pend") or {}).items():
            pend_open[unit] = pend_open.get(unit, 0) + qty

    add("receivable", "طلب پولی از مشتری‌ها", money=recv)
    add("payable", "بدهی پولی به مشتری‌ها", money=-pay, group="debt")
    add("gold_recv", "طلب وزنی", gold=owed_to_us)
    add("gold_pay", "بدهی وزنی", gold=-owed_by_us, group="debt")

    for unit, qty in pend_open.items():
        if abs(qty) < 0.0005:
            continue
        price = unit_price_of(unit, st, rate_row, owner)
        add("pend:" + unit,
            ("طلب " if qty > 0 else "بدهی ") + unit_fa(unit, owner),
            money=qty * price,
            hint="%s %s" % (r3(abs(qty)), unit_suffix(unit)),
            group="asset" if qty > 0 else "debt")

    gold_total = r3(sum(x["gold"] for x in lines))
    return {
        "day": day, "gram18": gram18,
        "mesghal": rm(mesghal_from_gram18(gram18)),
        "lines": lines,
        "coins": coin_rows, "currencies": cur_rows,
        "gold": gold_total,
        "money": rm(gold_total * gram18),
        "assets": r3(sum(x["gold"] for x in lines if x["group"] == "asset")),
        "debts": r3(sum(x["gold"] for x in lines if x["group"] == "debt")),
        "priced": bool(gram18),
    }


def save_balance(owner, body):
    """Freeze today's photograph, so next month has something to argue with."""
    conn = db()
    b = balance(owner, body.get("day"))
    if not b["priced"]:
        raise GoldError("اول نرخ گرم امروز را ثبت کن؛ بدون آن بیلان معنی ندارد.")
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_balance(owner,day,gram18,gold,money,lines,note,"
            "created_at) VALUES(?,?,?,?,?,?,?,?)",
            (owner, b["day"], b["gram18"], b["gold"], b["money"],
             json.dumps(b["lines"], ensure_ascii=False),
             _s(body.get("note"), 200), now_iso()))
        conn.commit()
    return cur.lastrowid


def delete_balance(owner, bid):
    conn = db()
    with _DB_LOCK:
        conn.execute("DELETE FROM gs_balance WHERE id=? AND owner=?",
                     (bid, owner))
        conn.commit()


def balances(owner, limit=60):
    """Every stored snapshot, each already compared with where the shop is now.

    The comparison is done in GRAMS and only in grams. Doing it in money would
    hand back the rial's own inflation dressed up as profit, which is the
    single most flattering lie a gold shop can tell itself.
    """
    conn = db()
    now = balance(owner)
    out = []
    for row in conn.execute(
            "SELECT * FROM gs_balance WHERE owner=? ORDER BY day DESC, id DESC "
            "LIMIT ?", (owner, limit)):
        d = dict(row)
        try:
            d["lines"] = json.loads(d.get("lines") or "[]")
        except ValueError:
            d["lines"] = []
        base = float(row["gold"] or 0)
        d["diff_gold"] = r3(now["gold"] - base)
        d["diff_pct"] = r2((now["gold"] - base) / base * 100) if base else 0.0
        d["diff_money"] = rm((now["gold"] - base) * now["gram18"])
        # What the same shop would look like if it were counted in money — kept
        # beside the gold answer because the two disagreeing IS the lesson.
        d["money_pct"] = (r2((now["money"] - float(row["money"] or 0))
                             / float(row["money"]) * 100)
                          if row["money"] else 0.0)
        out.append(d)
    return out


def report(owner, days=30):
    """Expense/income/sales rollups the dashboard charts."""
    conn = db()
    since = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d")
    daily = {}
    for row in conn.execute(
            "SELECT day, kind, SUM(total) t, SUM(gold) g, COUNT(*) n "
            "FROM gs_txn WHERE owner=? AND day>=? GROUP BY day, kind",
            (owner, since)):
        d = daily.setdefault(row["day"], {})
        d[row["kind"]] = {"total": rm(row["t"]), "gold": r3(row["g"]),
                          "n": row["n"]}
    month = today()[:7]
    sums = {}
    for row in conn.execute(
            "SELECT kind, SUM(total) t FROM gs_txn WHERE owner=? AND "
            "day LIKE ? GROUP BY kind", (owner, month + "%")):
        sums[row["kind"]] = rm(row["t"])
    return {"since": since, "daily": daily, "month": sums, "month_key": month,
            "flow": flow_days(owner)}


# ── خرج و درآمد، روز به روز ─────────────────────────────────────────────────
#
# The series the چارت on «خرج» draws, and it is deliberately the SAME
# arithmetic the cards on that screen already use: `cats()` totals a folder as
# `SUM(ABS(money)) WHERE cat_id IS NOT NULL`, so a day here is that same sum
# split by the folder's own side. A chart that disagrees with the number
# printed above it is worse than no chart.
#
# Only days that actually carry something are sent; the client fills the quiet
# ones in with zeros, because ninety empty objects on the wire is ninety empty
# objects nobody reads.

FLOW_DAYS = 92


def flow_days(owner, days=FLOW_DAYS):
    conn = db()
    # The Tehran day, not the server's — the client counts its columns back
    # from `today()`, and a window whose two ends disagree about which day it
    # is drops or doubles a column twice a year. See the note on `today()`.
    since = (tehran_today() - timedelta(days=int(days))).isoformat()
    out = {}
    for row in conn.execute(
            "SELECT t.day d, k.side s, SUM(ABS(t.money)) v, COUNT(*) n "
            "FROM gs_txn t JOIN gs_cat k ON k.id=t.cat_id AND k.owner=t.owner "
            "WHERE t.owner=? AND t.day>=? GROUP BY t.day, k.side",
            (owner, since)):
        d = out.setdefault(row["d"], {"d": row["d"], "e": 0.0, "i": 0.0,
                                      "n": 0})
        d["e" if row["s"] == "expense" else "i"] = rm(row["v"] or 0)
        d["n"] += row["n"] or 0
    return {"since": since, "until": today(),
            "days": [out[k] for k in sorted(out)]}


# ── the whole picture, in one call ──────────────────────────────────────────

def _state_snapshot(owner, limit=300, session=None, online_rate=None):
    import gold_tag
    import gold_ai
    investor_rows = investments(owner)
    # `owner` is the LEDGER; this is the PERSON. They differ exactly when the
    # admin has stepped into somebody else's books, and every notification
    # question below is about the person.
    me_id = session_person(session) if session else owner
    release_features = __import__("ayar_releases").feature_state(session)
    out = {
        "settings": settings(owner),
        "brand": brand(owner),
        "tag_config": gold_tag.public_config(),
        "customers": customer_balances(owner),
        "banks": bank_balances(owner),
        "cats": cats(owner),
        "items": items(owner),
        "folders": folders(owner),
        "cheques": cheques(owner),
        "txns": txns(owner, limit),
        "rates": rates(owner, 30),
        "market_rates": market_rates(owner, 60),
        "closes": closes(owner, 40),
        "position": position(owner),
        "analysis": analysis(owner),
        "balance": balance(owner),
        "balances": balances(owner, 40),
        "discounts": discounts(owner),
        "report": report(owner, 30),
        "pot": melt_pot(owner),
        "melts": melts(owner, 200),
        "melt_report": melt_report(owner, 180),
        "investments": investor_rows,
        "investment_summary": investment_summary(investor_rows),
        "today": today(),
        "coins": COINS,
        "currencies": CURRENCIES,
        "silver_types": SILVER_TYPES,
        "trades": TRADES,
        "kinds": KINDS,
        "customer_kinds": list(CUSTOMER_KINDS),
        "empty": is_empty(owner),
        "record_count": record_count(owner),
        "session": session or {},
        "release_features": release_features,
        "online_rate": online_rate or _rate_status(owner),
        "notifications": {
            "unread_count": unread_notification_count(me_id),
            "prominent_unread": get_prominent_unread_notifications(me_id),
            # Whose PHONE this is, never whose ledger is on screen: the admin
            # standing inside somebody else's books still gets their own
            # notifications, and must never be offered that person's devices.
            "push": push_status(me_id),
        },
        "can_notify": can_send_notifications(session),
        # «تغییرات نسخهٔ …»: which release's note this person has already
        # tapped «فهمیدم» on. Two primary-key reads. See `release_state`.
        "release": release_state(me_id),
        # «پشتیبانی عیار»: answers from support this person has not opened yet.
        # One indexed count in its own file — cheap enough for every state().
        "support": {"unread": _support_unread(me_id)},
        # «عیار AI» during its test phase: two named accounts, and everyone
        # else keeps the «به‌زودی» card. Decided on the SERVER — the flag only
        # tells the app which screen to paint; every AI route re-checks it, so
        # a flipped boolean in a console buys nothing.
        #
        # ONE boolean, and only that: it decides which of the two screens the
        # app paints and nothing else. Whether the keys are alive and what the
        # suggested questions are ride on `/api/gold/ai/pulse`, which is only
        # ever fetched by somebody standing on that tab — «are the keys alive»
        # costs a key-store read and twenty decryptions, and `state()` is
        # called on every save and once a minute by every open app.
        "ai": {"available": gold_ai.available(session)},
    }
    if release_features.get("inventory_archive"):
        out["archive_folders"] = {
            cls: folders(owner, "archive", cls) for cls in _ARCHIVE_CLASSES}
    # «عیار پرو». Read from a DIFFERENT file (ayar-billing.sqlite), so a
    # problem there must never cost the shop its whole screen: the badge and
    # the checkout simply come up without their extras.
    if release_features.get("pro_badge") or release_features.get("pro_billing"):
        try:
            import ayar_billing
            if release_features.get("pro_badge") and not (session or {}).get("admin"):
                out["pro_plan"] = ayar_billing.plan_summary(owner)
            if release_features.get("pro_billing"):
                out["billing"] = ayar_billing.client_state(session)
        except Exception:
            out["billing_error"] = True
    if release_features.get("daily_summary"):
        out["daily_summary"] = {"count": db().execute(
            "SELECT COUNT(*) FROM gs_txn WHERE owner=? AND day=?",
            (owner, out["today"])).fetchone()[0]}
    if out["can_notify"]:
        out["active_users"] = users_active_brief()
        out["reminder"] = reminder_config()
    # Only the admin's copy of the app carries the user-management screen, and
    # only the admin's copy is ever sent the rows behind it. Keyed off the
    # SESSION, not off `owner`: the admin looking at someone else's ledger has
    # an owner that is not 0 and must still keep the console they got there by.
    if (session or {}).get("admin"):
        out["admin"] = {"users": users(), "resets": reset_requests(),
                        "demo_days": DEMO_DAYS, "signup_days": signup_days(),
                        "plans": PLANS}
    elif (session or {}).get("manage"):
        # Gold_MANAGERS side door: a narrower user-management screen with a
        # narrower payload. Same shape as `out["admin"]` minus `demo_days`,
        # `signup_days`, `plans` (the manager cannot edit those) and minus
        # the admin-only `note` field on each user (admin_rows are stripped
        # out of `users_brief()` already; the field itself is also dropped so
        # the data in flight never contains private annotations).
        brief = users_brief()
        # A reset code is a password-equivalent secret. Filter it through the
        # exact same allow-list as the account rows; otherwise an admin who
        # asked for a reset would be hidden from the list while their live
        # code was still handed to the manager beside it.
        visible_uids = {row["id"] for row in brief}
        out["manage"] = {
            "users": brief,
            "resets": [row for row in reset_requests()
                       if row["uid"] in visible_uids]}
    return out


def state(owner, limit=300, session=None, online_rate=None):
    """Build one coherent snapshot on the module's shared SQLite connection.

    A browser can restore two tabs at once, and the threaded HTTP server then
    calls this function concurrently.  Every helper below is read-only, but
    sqlite3 cursors on one connection still cannot be advanced by several
    threads safely.  One outer re-entrant lock both serializes those cursors and
    ensures the many totals in a response all describe the same ledger moment.
    Network rate fetching happens before this function, so the lock never spans
    a TGJU request.
    """
    with _DB_LOCK:
        return _state_snapshot(owner, limit, session, online_rate)


def record_count(owner):
    """How much this ledger holds, counted the same way `is_empty` counts.

    The «ورود اطلاعات از برنامهٔ قبلی» button lives on خانه only while this is
    small: a shop that has already typed its own rows has moved in, and an
    import button on their home screen is an invitation to write a second copy
    of everything over the first. It never leaves تنظیمات, where somebody who
    genuinely wants it can always find it.
    """
    conn = db()
    n = 0
    for t in ("gs_customer", "gs_bank", "gs_cat", "gs_item", "gs_txn"):
        n += conn.execute("SELECT COUNT(*) c FROM %s WHERE owner=?" % t,
                          (owner,)).fetchone()["c"]
    return n


def is_empty(owner):
    return record_count(owner) == 0


# ── the delete-everything button ────────────────────────────────────────────

def wipe_all(owner):
    """Delete everything in THIS ledger — and nothing in anyone else's.

    The first version of this dropped the whole database file, which was right
    when the module had a single user and is catastrophic now: it would take
    every other shop with it. Ownership turned a file operation into a row
    operation, and that is the kind of change that has to be made deliberately.
    """
    conn = db()
    with _DB_LOCK:
        _delete_owned(conn, owner)
        conn.commit()
    return {"ok": True, "wiped": True}


# ── PWA plumbing: manifest, installed-app tiles and the transparent UI mark ─

def manifest(own=False):
    # On the shop's own domain the app IS the site, so its scope is the whole
    # origin. Getting this wrong does not look like a bug — the tile installs,
    # opens once, and then every later launch escapes to a browser tab because
    # the URL was never inside the scope the manifest claimed.
    home = "/" if own else PREFIX + "/"
    icon = "/icon-%d.png?v=" if own else PREFIX + "/icon-%d.png?v="
    shot = "/screen-%s.webp?v=2" if own else PREFIX + "/screen-%s.webp?v=2"
    return json.dumps({
        "name": "عیار", "short_name": "عیار",
        "description": "سیستم حسابداری آنلاین طلا و جواهرات",
        # `start_url` carries `?app=1` and `id` does not, on purpose. The root
        # is a fork now — the SITE for somebody reading it in a browser, the
        # LEDGER for the installed tile — and the query is how the tile says
        # which of the two it is asking for. `id` is what the browser matches
        # an existing install against, so it stays the bare path it has always
        # been; changing it would install a SECOND «عیار» beside the first.
        "id": home, "start_url": home + APP_QUERY, "scope": home,
        "display": "standalone", "orientation": "portrait",
        # The navy the icon is painted on, so the splash screen and the icon
        # are one surface rather than a picture dropped onto a different colour.
        "background_color": BRAND_NAVY, "theme_color": BRAND_NAVY,
        "dir": "rtl", "lang": "fa",
        "categories": ["business", "finance"],
        # `platform: webapp` is the only way a page can ask the browser «am I
        # already on this device?». On Android that single answer is the
        # difference between «چرا فقط شورتکات می‌دهد» being a mystery and being
        # a two-step instruction: dragging a tile off the home screen removes
        # the TILE, not the WebAPK, and Chromium will not offer to install
        # something it has already installed. Relative, so the same manifest is
        # right on ayardevelop.com and inside the corridor.
        "related_applications": [
            {"platform": "webapp",
             "url": ("/gold.webmanifest" if own
                     else PREFIX + "/gold.webmanifest"),
             "id": home}],
        "prefer_related_applications": False,
        # The icon files are cached for a week, so the ONLY thing that makes an
        # already-installed tile change is a URL it has not seen. The route
        # matches on the path and ignores the query, so `?v=` costs nothing and
        # is the difference between «new artwork» and «new artwork in a week».
        "icons": [
            {"src": (icon % 192) + ICON_VERSION,
             "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": (icon % 512) + ICON_VERSION,
             "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": (icon % 512) + ICON_VERSION,
             "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        # Chrome Android uses these to show the richer app-install sheet,
        # rather than the visually ambiguous one-line home-screen prompt.
        "screenshots": [
            {"src": shot % "home", "sizes": "600x1182",
             "type": "image/webp", "form_factor": "narrow",
             "label": "نمای خانه و تراز عیار"},
            {"src": shot % "cust", "sizes": "600x1182",
             "type": "image/webp", "form_factor": "narrow",
             "label": "دفتر مشتریان"},
            {"src": shot % "bank", "sizes": "600x1182",
             "type": "image/webp", "form_factor": "narrow",
             "label": "حساب‌های بانکی"},
        ],
    }, ensure_ascii=False).encode("utf-8")


def _serve_install_page(handler, own):
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    path = os.path.join(base, "public", "install.html")
    with open(path, "rb") as fh:
        body = fh.read()
    head = ('<link rel="manifest" href="%s">'
            '<link rel="apple-touch-icon" href="%s">'
            '<meta name="apple-mobile-web-app-capable" content="yes">'
            '<meta name="mobile-web-app-capable" content="yes">'
            % (public_path(own, PREFIX + "/gold.webmanifest"),
               public_path(own, PREFIX + "/icon-180.png")))
    body = body.replace(b"<!--PWA-HEAD-->", head.encode("utf-8"))
    # The test lane says so on every page it serves; a checker that looked
    # identical on both lanes is one more way to test the wrong ledger.
    body = _test_lane_notice(body)
    # Never the shell: this page sits inside the app's scope and a worker that
    # mistook it for one would serve it on every launch. «keep», because the
    # shop's real shell has no business being thrown away by a visit here.
    _send_bytes(handler, body, "text/html; charset=utf-8", "no-store",
                extra=(("X-Not-Shell", "keep"),))


_ICON_CACHE = {}
# The ground the «عیار» artwork is painted on, sampled from the file itself.
# Everything that has to sit flush against the icon — the manifest, the splash,
# the status bar — is told this one value rather than guessing at it.
BRAND_NAVY = "#000817"
# Bumped whenever the artwork changes; see `manifest`.
ICON_VERSION = "ayar3"
_ICON_FILES = {32: "ayar-favicon-32.png", 64: "ayar-favicon-64.png",
               180: "ayar-apple-180.png", 192: "ayar-192.png",
               512: "ayar-512.png"}
_MARK_FILE = "ayar-mark.png"
# The five photographs the landing page shows inside its phone. They are of
# the REAL app (scripts/shot-gold-phone-screens.py takes them from a throwaway
# shop filled by the test-only scripts/_gold_demo_fixture.py), which is the only
# way a picture of a product stays true to it: a hand-drawn mock is a promise
# nobody has to keep.
_SCREEN_SHOTS = ("home", "cust", "bank", "stock", "bal", "ai")
# Twice, because the page has a night and a day: a photograph of the dark app
# on a page that has turned light is a slab of somebody else's product.
_MARK_ASSETS = dict(
    ("screen-%s%s.webp" % (skin, n),
     ("ayar-screen-%s%s.webp" % (skin, n), "image/webp"))
    for n in _SCREEN_SHOTS for skin in ("", "day-"))
_MARK_ASSETS.update({
    "mark.png": ("ayar-mark.png", "image/png"),
    "mark.webp": ("ayar-mark.webp", "image/webp"),
    "mark-256.webp": ("ayar-mark-256.webp", "image/webp"),
    "mark-256.png": ("ayar-mark-256.png", "image/png"),
    "mark-core.webp": ("ayar-mark-core.webp", "image/webp"),
    "mark-rib-a.webp": ("ayar-mark-rib-a.webp", "image/webp"),
    "mark-rib-b.webp": ("ayar-mark-rib-b.webp", "image/webp"),
})


def icon_png(size=192):
    """The home-screen icon: the artwork if it is on disk, drawn if it is not.

    The module used to draw its icon in code so the whole feature was three
    text files. It now has real artwork, and artwork is a binary — but the
    fallback stays, because an icon route that 404s is an «add to home screen»
    that silently produces a blank tile, and that is a bad trade for tidiness.
    Regenerate the files with scripts/make-gold-icon.py.
    """
    asked = int(size)
    size = (512 if asked >= 512 else 192 if asked >= 192 and asked != 180
            else 180 if asked >= 180 else 64 if asked >= 64 else 32)
    if size in _ICON_CACHE:
        return _ICON_CACHE[size]

    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    path = os.path.join(base, "public", "icons", _ICON_FILES[size])
    if os.path.exists(path):
        with open(path, "rb") as fh:
            _ICON_CACHE[size] = fh.read()
        return _ICON_CACHE[size]

    def px(x, y):
        # A warm diagonal gold sweep, with an ingot silhouette cut into it.
        u, v = x / size, y / size
        t = max(0.0, min(1.0, (u + v) / 2))
        r = int(126 + 129 * t)
        g = int(88 + 118 * t)
        b = int(28 + 70 * t)
        # the bar: a trapezoid across the middle third
        cy = v - 0.56
        half = 0.30 - abs(cy) * 0.55
        if -0.12 < cy < 0.10 and abs(u - 0.5) < half:
            return (26, 20, 8)
        # a small dot above it, the «gram» being weighed
        if (u - 0.5) ** 2 + (v - 0.31) ** 2 < 0.0125:
            return (26, 20, 8)
        return (r, g, b)

    raw = bytearray()
    for y in range(size):
        raw.append(0)                       # filter type 0 for every scanline
        for x in range(size):
            raw.extend(px(x, y))

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
           + chunk(b"IEND", b""))
    _ICON_CACHE[size] = png
    return png


def _icons_dir():
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    return os.path.join(base, "public", "icons")


def mark_png():
    """The official transparent mark used inside the product itself."""
    return mark_asset("mark.png")[0]


def mark_asset(name):
    """Return (bytes, content_type) for a named mark file."""
    spec = _MARK_ASSETS.get(name)
    if not spec:
        raise FileNotFoundError(name)
    filename, ctype = spec
    cache_key = "asset:" + filename
    if cache_key in _ICON_CACHE:
        return _ICON_CACHE[cache_key], ctype
    path = os.path.join(_icons_dir(), filename)
    with open(path, "rb") as fh:
        _ICON_CACHE[cache_key] = fh.read()
    return _ICON_CACHE[cache_key], ctype


# ── routing: two functions, called from one tagged block in app.py ──────────

def _send_bytes(handler, body, ctype, cache, csrf=False, status=200,
                extra=()):
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Cache-Control", cache)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
    handler.send_header("Content-Security-Policy", "frame-ancestors 'none'")
    for name, value in extra:
        handler.send_header(name, value)
    if csrf:
        _set_csrf_cookie(handler)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


_NOT_FOUND_HTML = (
    "<!DOCTYPE html><html lang=fa dir=rtl><head><meta charset=utf-8>"
    "<meta name=viewport content=\"width=device-width,initial-scale=1\">"
    "<title>پیدا نشد — عیار</title>"
    "<meta name=description content=\"این صفحه در عیار وجود ندارد.\">"
    "<style>html,body{margin:0;min-height:100%;background:#05070d;color:#f3f6ff;"
    "font-family:Vazirmatn,Tahoma,sans-serif;display:flex;align-items:center;"
    "justify-content:center;text-align:center}"
    ".box{padding:32px 22px}img{width:120px;height:120px;border-radius:50%;"
    "object-fit:contain}h1{font-size:22px;margin:14px 0 8px}p{color:#aeb9d1;"
    "font-size:14px}a{color:#ffd86d;font-weight:700;text-decoration:none}"
    "</style></head><body><div class=box>"
    "<img src=\"/apps/gold/mark.webp?v=ayar3\" width=120 height=120 alt=عیار>"
    "<h1>این صفحه پیدا نشد</h1>"
    "<p>عیار اینجا چیزی با این نشانی ندارد.</p>"
    "<p><a href=\"/\">بازگشت به عیار</a></p></div></body></html>"
)


def send_not_found(handler):
    """Branded 404 for the shop domain. Replaces the raw white not-found."""
    own = own_domain(handler)
    body = _rehome(_NOT_FOUND_HTML.encode("utf-8"), own)
    _send_bytes(handler, body, "text/html; charset=utf-8", "no-store", status=404)


def _attachment(name, inline=False):
    """A Content-Disposition a Persian filename survives.

    Both forms, always: `filename=` for anything that only speaks ASCII, and
    RFC 5987 `filename*=` for the real name. CR/LF and quotes are stripped
    because a filename that reaches a header is a filename that can inject
    one. The host has the same helper, but this module keeps its own so it
    stays liftable in one piece (docs/GOLD-SHOP-REMOVAL.md).
    """
    from urllib.parse import quote
    name = "".join(ch for ch in str(name or "receipt.pdf")
                   if ch not in '\r\n"\\/' and ord(ch) > 31) or "receipt.pdf"
    # A fully-Persian name leaves nothing but the date behind, and a file
    # called «-2026-08-25.pdf» looks broken in a downloads list even though
    # every modern browser will prefer the filename* above it.
    ascii_name = "".join(ch for ch in name
                         if 32 <= ord(ch) < 127).strip(" -_.")
    if ascii_name.lower().endswith(".pdf"):
        ascii_name = ascii_name[:-4].strip(" -_.")
    ascii_name = ("receipt-" + ascii_name if ascii_name else "receipt") + ".pdf"
    return '%s; filename="%s"; filename*=UTF-8\'\'%s' % (
        "inline" if inline else "attachment", ascii_name, quote(name, safe=""))


# ── the shop's own domain ───────────────────────────────────────────────────
# «عیار» is sold on its own now, so it answers on its own name — and on that
# name it lives at the ROOT, not down a corridor. A customer reading
# `ayardevelop.com/apps/gold/` in the address bar has been told they are a
# wing of somebody else's building, which is exactly what a product must not
# say about itself.
#
# The whole of it is this: one host test, one path map, one rewrite on the way
# out. The module keeps ONE set of canonical routes (`/apps/gold/…`) that the
# rest of the system, the tests and the admin's own door all still use — the
# root domain is a second spelling of them, translated at the edge of this
# file and nowhere else. Nothing downstream knows which door it came in by.
PREFIX = "/apps/gold"

# ── the site and the app share one address ─────────────────────────────────
# `ayardevelop.com` is BOTH the shop's advert and the shop's ledger, and which
# one you get is not about who you are — it is about how you arrived. Somebody
# reading the domain in a browser wants the site, even if they are signed in
# (they may be showing it to a colleague); the installed tile on the home
# screen wants the ledger and nothing else, and a person who taps it did not
# ask to read a sales page.
#
# So the tile ASKS, in the URL: its `start_url` is `/?app=1`, and that query is
# the whole signal. Anything else at the root is the site. Two things make it
# robust: an older tile installed before this existed still lands on `/`, and
# the landing page's own first line sends a standalone window here; and a
# caller with no session that asks for the app gets the door, never the pitch.
APP_QUERY = "?app=1"
APP_FLAG = "app"


def wants_app(query):
    """True when this request is the installed tile asking for the ledger."""
    try:
        return (query.get(APP_FLAG) or [""])[0] in ("1", "true", "yes")
    except Exception:
        return False


GOLD_HOSTS = tuple(h.strip().lower() for h in (
    os.environ.get("GOLD_HOSTS")
    or "ayardevelop.com,www.ayardevelop.com").split(",") if h.strip())

# What a bare-root request means. Only these — anything else on that domain is
# not part of the shop and must not resolve, which is the point of the domain.
_ROOT_PATHS = {
    "/": PREFIX + "/",
    "/login": PREFIX + "/login",
    "/login/": PREFIX + "/login",
    "/landing": PREFIX + "/landing",
    "/landing/": PREFIX + "/landing",
    "/gold.webmanifest": PREFIX + "/gold.webmanifest",
    "/install": PREFIX + "/install",
    "/install/": PREFIX + "/install",
    "/service-worker.js": PREFIX + "/service-worker.js",
    "/mark.png": PREFIX + "/mark.png",
    "/mark.webp": PREFIX + "/mark.webp",
    "/mark-256.webp": PREFIX + "/mark-256.webp",
    "/mark-256.png": PREFIX + "/mark-256.png",
    "/mark-core.webp": PREFIX + "/mark-core.webp",
    "/mark-rib-a.webp": PREFIX + "/mark-rib-a.webp",
    "/mark-rib-b.webp": PREFIX + "/mark-rib-b.webp",
    "/icon-32.png": PREFIX + "/icon-32.png",
    "/icon-64.png": PREFIX + "/icon-64.png",
    "/icon-192.png": PREFIX + "/icon-192.png",
    "/icon-512.png": PREFIX + "/icon-512.png",
    "/icon-180.png": PREFIX + "/icon-180.png",
    "/favicon.ico": PREFIX + "/favicon.ico",
}
# The mark, and the five photographs of the app the landing page shows. Taken
# from `_MARK_ASSETS` rather than typed again, so a new brand file is reachable
# on both doors the moment it exists rather than 404ing on the one that matters.
_ROOT_PATHS.update(("/" + name, PREFIX + "/" + name) for name in _MARK_ASSETS)


def own_domain(handler):
    """True when this request arrived on a domain that IS the shop."""
    try:
        host = (handler.headers.get("Host") or "").split(":")[0]
    except Exception:
        return False
    return host.strip("[]").lower() in GOLD_HOSTS


def public_path(own, path):
    """The canonical path as the BROWSER should be told to spell it."""
    if not own or not path.startswith(PREFIX):
        return path
    return path[len(PREFIX):] or "/"


def _serve_file(handler, name, ctype="text/html; charset=utf-8", own=False):
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    page = os.path.join(base, "public", name)
    if not os.path.exists(page):
        handler.send_error(404)
        return
    with open(page, "rb") as fh:
        body = fh.read()
    html = ctype.startswith("text/html")
    if html:
        body = _test_lane_notice(body)
    _send_bytes(handler, _rehome(body, own), ctype, "no-cache", csrf=html)


def _rehome(body, own):
    """Move a served file's own links up to the root of the shop's domain.

    Every link the two pages carry to themselves — the manifest, the icons,
    the «your session ended» bounce to the login screen — is written once, as
    `/apps/gold/…`, and lands correct on both domains because of this line.
    `/api/gold/…` does not contain the prefix and is untouched: the API is
    already root-absolute and identical on either door.
    """
    return body.replace(b"/apps/gold/", b"/") if own else body


# The one line of the login page that is not a constant: how many free days
# the signup form is allowed to promise. Substituting it here rather than
# fetching it from the page keeps the offer correct in the FIRST paint — a
# promo that says thirty and corrects itself to seven a moment later is worse
# than either number on its own.
_TRIAL_MARK = b"window.GOLD_TRIAL_DAYS = 30;"

# Same trick, same reason, for the channels that have no sender. The page ships
# with SMS already marked closed so the first paint is right with no script and
# no round trip; this line replaces that guess with what THIS server actually
# believes, so `_CHANNEL_LIVE` stays the single source of truth and the pill
# lights up again the moment a gateway is added — with no edit to the HTML.
_CHANNEL_MARK = b"window.GOLD_CHANNELS_DOWN = {\"phone\":1};"

# Deliberately present in both the signed-out door and the signed-in app.  A
# copied customer database makes the test lane look real enough that a real
# shopkeeper can sign in there, while its outbox (correctly) prevents every
# email from leaving the box.  The page must therefore say what the transport
# cannot: this is a rehearsal, and account codes only arrive from stable.
_TEST_LANE_MARK = b"<!--AYAR-TEST-LANE-NOTICE-->"
_TEST_LANE_NOTICE = """<aside role="alert" style="position:fixed;z-index:100001;top:0;left:0;right:0;padding:calc(10px + env(safe-area-inset-top,0px)) 14px 10px;background:#7a1f1f;color:#fff;text-align:center;font:700 13px/1.8 Tahoma,Vazirmatn,system-ui,sans-serif;box-shadow:0 4px 18px #0008">
  نسخهٔ آزمایشی عیار — اینجا هیچ کد یا ایمیلی به مشتری ارسال نمی‌شود.
  <a href="https://ayardevelop.com" style="color:#fff;text-decoration:underline;text-underline-offset:3px;margin-right:8px">ورود به عیار اصلی</a>
</aside>""".encode("utf-8")


def _test_lane_notice(body):
    """Fill the lane marker without ever exposing a switch to the browser."""
    notice = _TEST_LANE_NOTICE if os.environ.get("AYAR_LANE") == "test" else b""
    return body.replace(_TEST_LANE_MARK, notice)


def _channels_down_js():
    down = dict((c, 1) for c in _CHANNEL_DOWN if not channel_live(c))
    return ("window.GOLD_CHANNELS_DOWN = %s;"
            % json.dumps(down, sort_keys=True)).encode("utf-8")


# Told to the service worker, and to nothing else. The shell worker caches
# whatever HTML a navigation inside its scope answers with — which is right
# for the app and wrong for every other page the shop serves, because on this
# domain the scope IS the root and the login form and the landing page are
# navigations inside it. Without this header, a visitor who read the sales
# page and then signed up would have the SALES PAGE as their offline app.
# One header, read in `public/service-worker.js`, and both pages are exempt.
_NOT_SHELL = (("X-Not-Shell", "1"),)
# The landing page needs the same exemption and NOT the same side effect. «1»
# means «drop whatever shell you have» — right for the login form, because a
# session that has ended is entitled to nothing that was cached under it. The
# sales page is a different situation entirely: a shopkeeper who opens the
# domain in a browser to show somebody the product must not thereby wipe the
# offline copy of his own ledger. «keep» is «never become the shell, never
# touch the one that is there».
# `Vary: Cookie` alongside it, because this page now has two versions and the
# cookie is what chooses between them. Nothing private is in either one — the
# difference is a button's label — but a shared cache that handed the «ورود به
# عیار» copy to a stranger would be showing them a door they cannot open.
_NOT_SHELL_KEEP = (("X-Not-Shell", "keep"), ("Vary", "Cookie"))


def _serve_login_page(handler, own=False):
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    page = os.path.join(base, "public", "gold-login.html")
    if not os.path.exists(page):
        handler.send_error(404)
        return
    with open(page, "rb") as fh:
        html = fh.read()
    html = html.replace(
        _TRIAL_MARK,
        b"window.GOLD_TRIAL_DAYS = %d;" % signup_days())
    html = html.replace(_CHANNEL_MARK, _channels_down_js())
    html = _test_lane_notice(html)
    _send_bytes(handler, _rehome(html, own),
                "text/html; charset=utf-8", "no-cache", csrf=True,
                extra=_NOT_SHELL)


# ── day and night ───────────────────────────────────────────────────────────
# The sales page is dark after dusk and light in the daytime, and the clock it
# obeys is TEHRAN's. Not the visitor's device: a phone can be set to any zone
# on earth, and «the shop's day is decided in Tehran» is a rule this codebase
# has already learned once, expensively, in the بیلان (see `tehran_today`).
#
# Deciding it HERE rather than in the page also means the first paint is
# already the right theme — no white flash at midnight, no dark flash at noon
# — and it costs nothing: the landing page is built per request anyway.
LANDING_DAY_FROM = 6      # 06:00 Tehran, the page turns light
LANDING_DAY_TO = 18       # 18:00 Tehran, it goes back to dark


def landing_theme(now=None):
    """('day'|'night', seconds until that flips) by the clock in Tehran.

    `GOLD_LANDING_THEME=day|night` pins it. That exists so both themes can be
    photographed and asserted through the REAL server path rather than by
    poking a class onto <html> in a test — a theme that is only ever looked at
    by hand is a theme that breaks in the half nobody is awake for.
    """
    forced = (os.environ.get("GOLD_LANDING_THEME") or "").strip().lower()
    if forced in ("day", "night"):
        return forced, 12 * 3600
    # `astimezone` and not just a default: a caller that hands over an aware
    # datetime in some other zone (a test, a future scheduler) must get the
    # answer for TEHRAN, not the answer for their own clock with Tehran's
    # numbers written on it. That is the whole point of this function.
    now = (now or datetime.now(TEHRAN_TZ)).astimezone(TEHRAN_TZ)
    dawn = now.replace(hour=LANDING_DAY_FROM, minute=0, second=0, microsecond=0)
    dusk = now.replace(hour=LANDING_DAY_TO, minute=0, second=0, microsecond=0)
    if now < dawn:
        return "night", int((dawn - now).total_seconds())
    if now < dusk:
        return "day", int((dusk - now).total_seconds())
    return "night", int((dawn + timedelta(days=1) - now).total_seconds())


# ── the front lawn ──────────────────────────────────────────────────────────
# What somebody who has never heard of «عیار» sees when they type the domain.
# Before it, the root of the shop's own name opened onto a password form — a
# door with no building attached to it — so the landing page IS the root now,
# and the form is one button on it.
#
# Deliberately the same route, not a second URL: `ayardevelop.com` stays the
# one address anybody has to remember. Who gets the site and who gets the
# ledger is decided by `APP_QUERY`, above — by HOW the request arrived, not by
# who is making it — and a shopkeeper reading his own domain in a browser gets
# the site like everybody else, with the buttons on it pointing at his ledger
# instead of at a password form. `/landing` exists beside it only so the page
# can be looked at (and tested) from inside the installed app.
#
# One line of it is not a constant: whether the person reading it already has
# a ledger. Substituted here rather than fetched, because a page that says
# «شروع کن» and corrects itself to «ورود به عیار» a moment later has told the
# reader, in the only way that counts, that it does not know who they are.
_SIGNED_IN_MARK = b"window.GOLD_SIGNED_IN = 0;"

# ── «۳۲ قابلیت» is COUNTED, and counted in one place ────────────────────────
# The app's pro card and the sales page each kept a hand-written list of the
# same features, so the app said ۳۲ and the site said ۲۷ — and neither number
# was wrong about its own list, which is exactly what lets that kind of bug
# survive being proof-read. There is one list now: `PERKS` in
# `public/gold.html`, the one a shopkeeper actually reads inside the app. The
# sales page is BUILT from it at serve time, so adding a feature to the card
# adds it to the site, counted, with no second edit to remember.
#
# Parsed rather than duplicated into Python because the app has to keep
# working with the server module deleted (see the module docstring: عیار is a
# removable module, and `gold.html` is the whole app in one file). Cached on
# mtime — this runs on every landing hit and the file is 700KB.
_PERKS_MARK = b"window.GOLD_PERKS = null;"
_CURRENCIES_MARK = b"window.GOLD_CURRENCIES = null;"
_PERKS_CACHE = {}


def _js_entry_fields(src):
    """The comma-separated fields of one JS array literal, `+` joined.

    Small on purpose: it understands single-quoted strings, backslash escapes
    and the `'…' + '…'` continuation the perk list wraps its long lines with,
    and nothing else. Anything it does not understand is skipped by the caller
    rather than guessed at.
    """
    out, cur, i, n = [], None, 0, len(src)
    while i < n:
        ch = src[i]
        if ch == "'":
            j, buf = i + 1, []
            while j < n:
                if src[j] == "\\":
                    buf.append(src[j + 1])
                    j += 2
                    continue
                if src[j] == "'":
                    break
                buf.append(src[j])
                j += 1
            piece = "".join(buf)
            cur = piece if cur is None else cur + piece
            i = j + 1
            continue
        if ch == ",":
            out.append(cur if cur is not None else "")
            cur = None
        i += 1
    if cur is not None:
        out.append(cur)
    return out


def pro_perks():
    """Every feature «عیار پرو» claims, read off the app's own card."""
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    path = os.path.join(base, "public", "gold.html")
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return []
    hit = _PERKS_CACHE.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return []
    block = re.search(r"var PERKS = \[(.*?)\n\];", text, re.S)
    perks = []
    if block:
        # The list carries prose comments, and one of them has an apostrophe
        # in it — so they come out before a single quote means «string».
        body = re.sub(r"/\*.*?\*/", "", block.group(1), flags=re.S)
        for chunk in body.split("],"):
            if "[" not in chunk:
                continue
            fields = _js_entry_fields(chunk[chunk.index("[") + 1:])
            if len(fields) < 3 or not fields[1].strip():
                continue
            perks.append({"title": fields[1].strip(),
                          "body": fields[2].strip()})
    _PERKS_CACHE[path] = (stamp, perks)
    return perks


# The sales page keeps two house rules the app does not: no Arabic diacritics
# (a dictated «ِ» that a screen reader pronounces and a jeweller never writes)
# and no em dash anywhere. They are asserted in test-gold-landing.py against
# the rendered text, so the app's own wording is translated into the site's
# voice HERE rather than being copied into it — which is the whole point of
# having one list: the app writes it once, in its own register.
_DIACRITICS = str.maketrans("", "", "\u064b\u064c\u064d\u064e\u064f"
                                    "\u0650\u0651\u0652\u0670\u0653")


def _landing_voice(text):
    return str(text or "").replace(" — ", "؛ ").replace("—", "؛") \
                          .translate(_DIACRITICS)


def _perks_js():
    perks = [{"title": _landing_voice(p["title"]),
              "body": _landing_voice(p["body"])} for p in pro_perks()]
    return ("window.GOLD_PERKS = %s;"
            % json.dumps(perks, ensure_ascii=False)).encode("utf-8")


def _currencies_js():
    """The landing page's currency list, from the ledger's source of truth."""
    currencies = [{"code": code, "name": name}
                  for code, name in CURRENCIES.items()]
    return ("window.GOLD_CURRENCIES = %s;"
            % json.dumps(currencies, ensure_ascii=False)).encode("utf-8")


# The theme is four small substitutions rather than one: the class the whole
# stylesheet keys off, the colour the browser paints its own chrome with, the
# photographs inside the phone, and how long this answer stays true — so a page
# left open through dusk turns over by itself instead of lying until reloaded.
_THEME_MARKS = (
    (b'<html lang="fa" dir="rtl">', b'<html lang="fa" dir="rtl" class="theme-day">'),
    (b'<meta name="theme-color" content="#05070d">',
     b'<meta name="theme-color" content="#eef2fb">'),
    (b"/apps/gold/screen-", b"/apps/gold/screen-day-"),
)
_THEME_TTL_MARK = b"window.GOLD_THEME_IN = 0;"


def _serve_landing_page(handler, own=False, signed_in=False):
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))
    page = os.path.join(base, "public", "gold-landing.html")
    if not os.path.exists(page):
        # Never a dead end: the door still works even if this file is gone.
        handler.redirect(public_path(own, PREFIX + "/login"))
        return
    with open(page, "rb") as fh:
        html = fh.read()
    if signed_in:
        html = html.replace(_SIGNED_IN_MARK, b"window.GOLD_SIGNED_IN = 1;")
    theme, flips_in = landing_theme()
    if theme == "day":
        for mark, day in _THEME_MARKS:
            html = html.replace(mark, day)
    html = html.replace(_THEME_TTL_MARK,
                        b"window.GOLD_THEME_IN = %d;" % flips_in)
    html = html.replace(_PERKS_MARK, _perks_js())
    html = html.replace(_CURRENCIES_MARK, _currencies_js())
    _send_bytes(handler, _rehome(html, own),
                "text/html; charset=utf-8", "no-cache",
                extra=_NOT_SHELL_KEEP)


# ── who is asking ───────────────────────────────────────────────────────────

COOKIE = "gold_session"
# The admin's «open someone else's ledger» switch. A SECOND cookie, and one
# that means nothing on its own: it is read only after the caller has already
# proved they hold the system admin session, so a copy of it in anyone else's
# browser is an inert string.
VIEW_COOKIE = "gold_viewing"
CSRF_COOKIE = "gold_csrf"
CSRF_HEADER = "X-CSRF-Token"


def make_view_token(uid, ttl=6 * 3600):
    exp = int(time.time()) + int(ttl)
    msg = b"gold-view1:%d:%d" % (int(uid), exp)
    sig = hmac.new(_secret(), msg, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(
        ("%d:%d:%s" % (int(uid), exp, sig)).encode("utf-8")).decode("utf-8")


def read_view_token(token):
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        uid_s, exp_s, sig = raw.split(":", 2)
        uid, exp = int(uid_s), int(exp_s)
    except Exception:
        return None
    if exp < time.time():
        return None
    expected = hmac.new(_secret(), b"gold-view1:%d:%d" % (uid, exp),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return uid if user_row(uid) else None


def _cookie(handler, name):
    raw = handler.headers.get("Cookie") or ""
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


# ── who may run the console ─────────────────────────────────────────────────
# «عیار» is sold on a domain of its own now, and on that domain the system's
# admin session does not exist — a cookie is bound to its host, and the whole
# point of that domain is that nothing of the main system is reachable there.
# The console would have been the one feature you had to leave the product to
# use, which is not a product.
#
# So the module can recognise its OWN admin: a normal gold account whose
# username is listed here. It lives in the environment rather than in a column
# because a flag in the database is one SQL injection or one careless admin
# screen away from being set by the very people it gates — this cannot be
# granted from inside the running app at all.
GOLD_ADMINS = frozenset(
    u.strip().lower()
    for u in (os.environ.get("GOLD_ADMINS") or "").split(",") if u.strip())

# GOLD_MANAGERS is the narrower cousin of GOLD_ADMINS: a normal gold account
# whose username is listed here can list users, see their status, set a new
# password for them, and toggle their access on or off, but cannot
# impersonate them, edit their profiles, change their plans, create or
# delete accounts, wipe data, or read the admin's private notes. The role is
# recognised here in the environment for the same reason as GOLD_ADMINS
# above: a column in the database would be one careless admin screen away
# from being set by the very people it gates. A manager whose own plan has
# expired still keeps the role - account management is about OTHER accounts
# rather than the manager's billing.
GOLD_MANAGERS = frozenset(
    u.strip().lower()
    for u in (os.environ.get("GOLD_MANAGERS") or "").split(",") if u.strip())


def _admin_session(handler):
    """The admin identity — identical whichever door proved it.

    Built in one place precisely because there are two doors now (the system
    session on the main domain, an admin gold account on the shop's own). Two
    copies of this dict would drift, and the way they would drift is one door
    quietly granting less — or more — than the other.
    """
    me = {"owner": ADMIN_OWNER, "kind": "admin", "admin": True,
          "username": "مدیر", "display": "مدیر",
          "plan": {"plan": "pro", "plan_fa": PLANS["pro"], "forever": True,
                   "days_left": None, "expired": False, "locked": False,
                   "needs_contact": False, "lock_reason": ""},
          "viewing": None}
    # «احاطهٔ کامل»: while this is set, the admin IS inside that user's
    # ledger — reads and writes both — and the app says so on every screen
    # so it can never be mistaken for their own books.
    view = read_view_token(_cookie(handler, VIEW_COOKIE))
    if view is not None:
        row = user_row(view)
        me["owner"] = view
        me["viewing"] = {"id": view, "username": row["username"],
                         "display": (row["display"] or ""),
                         "plan": plan_state(row)}
    return me


def whoami(handler, authorized=None):
    """Resolve the caller to an owner, or to nobody.

    Independent doors lead here and they are deliberately not merged: the
    admin's system-wide session (owner 0), this module's own admin account,
    and an ordinary gold cookie (owner = that user's id). A gold user's cookie
    grants nothing anywhere else in the system, because nothing else in the
    system reads it.
    """
    uid = read_token(_cookie(handler, COOKIE))
    if uid is not None:
        row = user_row(uid)
        if row and (row["username"] or "").lower() in GOLD_ADMINS:
            # GOLD_ADMINS takes precedence. A name that ends up in BOTH lists
            # is recognised as admin, not as manager - admin is the stronger
            # role and the more dangerous one, so the smaller surface area is
            # the right tiebreaker.
            # The expressive button kit used to be gated to one named
            # account here while it was being designed. It ships to every
            # account now, so the page carries it in its own markup and the
            # session says nothing about how anything looks.
            me = _admin_session(handler)
            me["actor_id"] = uid
            return me
        me = {"owner": uid, "actor_id": uid, "kind": "user", "admin": False,
              "username": row["username"] if row else "",
              "display": (row["display"] if row else "") or "",
              # The person's OWN address and number, and only ever returned to
              # the person themselves. «ارسال تیکت» offers to answer at the
              # address on the account, and without these it had nothing to
              # offer: every shopkeeper was told «در حساب ثبت نشده» whether
              # they had given one or not.
              "email": (row["email"] if row else "") or "",
              "phone": (row["phone"] if row else "") or "",
              "active": bool(row["active"]) if (row and "active" in row.keys()) else True,
              # «تأیید ایمیل»: the app puts up a card nobody can close until
              # this is false (see `needs_email_verify`).
              "verify_email": needs_email_verify(row),
              "plan": plan_state(row), "viewing": None}
        if row and (row["username"] or "").lower() in GOLD_MANAGERS:
            # A manager keeps their OWN ledger, their OWN owner id and their
            # OWN plan/billing state. The flag is additive - it never strips
            # anything from the normal-user session, and never picks up the
            # impersonation cookie: only the admin session reads it.
            me["manage"] = True
        return me
    if authorized is not None and authorized():
        return _admin_session(handler)
    return None


# ══════════════════════════════════════════════════════════════════════════
# Notification Center
# ══════════════════════════════════════════════════════════════════════════

def can_send_notifications(session):
    """Authorization check: Primary owner/admin and alibros only."""
    if not session:
        return False
    if session.get("admin") or session.get("owner") == ADMIN_OWNER:
        return True
    uname = (session.get("username") or "").lower().strip()
    if uname in GOLD_ADMINS:
        return True
    # By NAME only. The old «or owner == 1» clause handed the broadcast
    # console to whichever account happened to be row 1 of gs_user — on a
    # fresh ledger that is the first shopkeeper who signs up.
    if uname == "alibros":
        return True
    return False


def session_person(session):
    """WHO is holding this session — never whose books are on the screen.

    They are the same for everybody except the admin standing inside somebody
    else's ledger, and there they are two different people. A notification
    belongs to the person: the admin who taps «متوجه شدم» on a panel while
    impersonating must be dismissing HIS notification, not silently marking
    the shopkeeper's as read, and the phone the switches on that screen turn
    on is his own. Every notification, push and preference read goes through
    this rather than through `owner`.
    """
    s = session or {}
    if s.get("viewing"):
        return ADMIN_OWNER
    return int(s.get("owner", ADMIN_OWNER))


def users_active_brief():
    """List of active users for recipient selection in notifications."""
    conn = db()
    out = []
    for r in conn.execute("SELECT id, username, display FROM gs_user WHERE active=1 ORDER BY username COLLATE NOCASE"):
        out.append({"id": r["id"], "username": r["username"], "display": r["display"] or r["username"]})
    return out


# ── the three ways a notification can arrive ───────────────────────────────
#
# `silent`     — a card in the centre, found when you open the bell.
# `prominent`  — the card, plus a panel the app puts in front of you on entry.
# `push`       — the card, plus a real notification on the phone.
# `push_loud`  — all three, for the one announcement that must not be missed.
#
# Written as a set of stored strings rather than as two booleans because the
# mode is already a column with a year of rows in it, and every one of those
# rows means «silent» or «prominent» exactly as it always did.
NOTIF_MODES = ("silent", "prominent", "push", "push_loud")
_PROMINENT_MODES = ("prominent", "push_loud")
_PUSH_MODES = ("push", "push_loud")


def _notif_mode(raw):
    """Fold whatever the form sent into one of the four. Silent is the floor:
    an unknown value must never quietly become the loudest one."""
    raw = str(raw or "").strip().lower()
    if raw in ("push_loud", "push_prominent", "push+prominent", "همه"):
        return "push_loud"
    if raw in ("push", "notification", "notify", "نوتیف", "گوشی"):
        return "push"
    if raw in ("prominent", "modal", "نمایشی", "مهم"):
        return "prominent"
    return "silent"


def is_push_mode(mode):
    return str(mode or "") in _PUSH_MODES


def send_notification(session, body):
    """Compose and fan-out a new notification to active users or selected recipients."""
    if not can_send_notifications(session):
        raise GoldError("اجازهٔ ارسال اعلان را نداری.")
    body = body or {}
    title = _s(body.get("title"), 120)
    msg_body = str(body.get("body") or "").strip()[:2000]
    if not title:
        raise GoldError("عنوان اعلان را بنویس.")
    if not msg_body:
        raise GoldError("متن اعلان را بنویس.")
    mode = _notif_mode(body.get("mode"))
    raw_aud = str(body.get("audience") or "").strip().lower()
    audience = "selected" if raw_aud in ("selected", "user", "custom") else "all"

    sender_uid = int(session.get("owner", 0))
    if session.get("admin") or sender_uid == ADMIN_OWNER:
        sender_name = "مدیر سیستم"
    else:
        sender_name = session.get("display") or session.get("username") or "alibros"

    conn = db()
    recipients = []
    if audience == "selected":
        raw_recips = body.get("recipients") or body.get("recipient_ids") or []
        if isinstance(raw_recips, (int, str)):
            raw_recips = [raw_recips]
        wanted_ids = {int(_i(x)) for x in raw_recips if _i(x) > 0 or _i(x) == ADMIN_OWNER}
        if not wanted_ids:
            raise GoldError("حداقل یک گیرنده برای اعلان انتخاب کن.")
        valid_uids = {r["id"] for r in conn.execute("SELECT id FROM gs_user WHERE active=1")}
        valid_uids.add(ADMIN_OWNER)
        recipients = [uid for uid in wanted_ids if uid in valid_uids]
        if not recipients:
            raise GoldError("هیچ گیرندهٔ معتبری پیدا نشد.")
    else:
        recipients = [r["id"] for r in conn.execute("SELECT id FROM gs_user WHERE active=1")]
        if ADMIN_OWNER not in recipients:
            recipients.append(ADMIN_OWNER)

    # De-duplicate recipients
    recipients = sorted(list(set(recipients)))

    now = now_iso()
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_notification (sender_user_id, sender_name, title, body, mode, audience, created_at, archived) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (sender_uid, sender_name, title, msg_body, mode, audience, now)
        )
        nid = cur.lastrowid
        for r_uid in recipients:
            conn.execute(
                "INSERT OR IGNORE INTO gs_notification_recipient (notification_id, recipient_user_id, created_at) "
                "VALUES (?, ?, ?)",
                (nid, r_uid, now)
            )
        conn.commit()

    # After the commit, never inside it: the queue hands these to a thread
    # that will take `_DB_LOCK` itself to write down what the push service
    # answered, and a fast push service can answer before a slow disk has
    # flushed the row the answer belongs to.
    devices = 0
    if is_push_mode(mode):
        devices = push_to_users(
            recipients,
            _push_payload(title, msg_body, kind="notice", notif_id=nid),
            urgency="high")

    return {
        "id": nid,
        "title": title,
        "body": msg_body,
        "mode": mode,
        "audience": audience,
        "recipient_count": len(recipients),
        "push_devices": devices,
        "created_at": now
    }


def get_notifications(user_id, unread_only=False, limit=50):
    conn = db()
    user_id = int(user_id)
    where = ["r.recipient_user_id=?", "n.archived=0"]
    args = [user_id]
    if unread_only:
        where.append("r.read_at IS NULL")
    sql = (
        "SELECT n.id, n.title, n.body, n.mode, n.created_at, n.sender_name, "
        "n.audience, r.read_at "
        "FROM gs_notification_recipient r "
        "JOIN gs_notification n ON n.id = r.notification_id "
        "WHERE " + " AND ".join(where) + " "
        "ORDER BY n.id DESC LIMIT ?"
    )
    args.append(int(limit))
    out = []
    for row in conn.execute(sql, args):
        out.append(dict(row))
    return out


def unread_notification_count(user_id):
    conn = db()
    row = conn.execute(
        "SELECT COUNT(*) AS c "
        "FROM gs_notification_recipient r "
        "JOIN gs_notification n ON n.id = r.notification_id "
        "WHERE r.recipient_user_id=? AND r.read_at IS NULL AND n.archived=0",
        (int(user_id),)
    ).fetchone()
    return int(row["c"]) if row else 0


# ── «تغییرات نسخهٔ …» — the release note a person sees once ─────────────────
#
# Mohsen, 2026-09-24: «وقتی کاربر وارد برنامه‌ی آپدیت‌شده می‌شه، یک اعلانی
# براش نشون داده بشه … با هر بار انتشار … یک‌بارمصرف … اگر بعد از سه آپدیت
# وارد برنامه شد، فقط و فقط اون آپدیت آخری».
#
# The notes themselves never touch this ledger: they are written in «مرکز
# انتشار», live in the release control plane, and reach the page with the
# release token (`window.__AYAR_RELEASE__.release`, injected by the gateway).
# All this book keeps is the highest release number each PERSON has tapped
# «فهمیدم» on — one `gs_meta` row under the system owner, the same shape as
# `email_ok:` and for the same reasons (no schema change, out of reach of the
# wipe button and of «بازگردانی دفتر»). A higher number is the only thing that
# can ever replace it, so «only the latest» and «only once» are one comparison
# on the page: the current release's number against this.
_RELEASE_SEEN_KEY = "release_seen:%d"


def release_seen(person):
    row = db().execute("SELECT value FROM gs_meta WHERE owner=? AND key=?",
                       (_SYSTEM_OWNER, _RELEASE_SEEN_KEY % int(person))).fetchone()
    try:
        return max(0, int(json.loads(row["value"]))) if row else 0
    except (ValueError, TypeError):
        return 0


def mark_release_seen(person, seq):
    """Remember «فهمیدم» on release `seq`. Never lowers what is stored: a tap
    replayed from a phone that was offline since an older release must not
    bring that older note back."""
    seq = _i(seq)
    if seq < 1 or seq > 10 ** 6:
        raise GoldError("شمارهٔ نسخه نامعتبر است.")
    conn = db()
    with _DB_LOCK:
        conn.execute(
            "INSERT INTO gs_meta(owner,key,value) VALUES(?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value=CASE WHEN "
            "CAST(gs_meta.value AS INTEGER) < CAST(excluded.value AS INTEGER) "
            "THEN excluded.value ELSE gs_meta.value END",
            (_SYSTEM_OWNER, _RELEASE_SEEN_KEY % int(person), json.dumps(seq)))
        conn.commit()
    return release_seen(person)


def release_state(person):
    """What the page needs to decide on its own, with no second request.

    `joined` is when this person's account was made: a note about what changed
    is noise to somebody who never saw the version before it, so a release
    published before they signed up is not put in front of them.
    """
    joined = 0
    row = user_row(person) if person and person != ADMIN_OWNER else None
    if row is not None and row["created_at"]:
        try:
            joined = int(datetime.fromisoformat(row["created_at"]).timestamp())
        except (ValueError, TypeError):
            joined = 0
    return {"seen": release_seen(person), "joined": joined, "who": int(person)}


def get_prominent_unread_notifications(user_id):
    conn = db()
    sql = (
        "SELECT n.id, n.title, n.body, n.mode, n.created_at, n.sender_name "
        "FROM gs_notification_recipient r "
        "JOIN gs_notification n ON n.id = r.notification_id "
        "WHERE r.recipient_user_id=? AND r.read_at IS NULL "
        "AND n.mode IN ('prominent','push_loud') AND n.archived=0 "
        "ORDER BY n.id ASC"
    )
    return [dict(r) for r in conn.execute(sql, (int(user_id),))]


def mark_notification_read(user_id, notification_id):
    conn = db()
    with _DB_LOCK:
        conn.execute(
            "UPDATE gs_notification_recipient SET read_at=? "
            "WHERE recipient_user_id=? AND notification_id=? AND read_at IS NULL",
            (now_iso(), int(user_id), int(notification_id))
        )
        conn.commit()
    return True


def mark_all_notifications_read(user_id):
    conn = db()
    with _DB_LOCK:
        conn.execute(
            "UPDATE gs_notification_recipient SET read_at=? "
            "WHERE recipient_user_id=? AND read_at IS NULL",
            (now_iso(), int(user_id))
        )
        conn.commit()
    return True


def admin_notifications(session):
    if not can_send_notifications(session):
        raise GoldError("اجازهٔ مشاهدهٔ گزارش اعلانات را نداری.")
    conn = db()
    sql = (
        "SELECT n.id, n.sender_user_id, n.sender_name, n.title, n.body, n.mode, n.audience, "
        "n.created_at, n.archived, "
        "COUNT(r.id) AS total_recipients, "
        "COUNT(r.read_at) AS read_count "
        "FROM gs_notification n "
        "LEFT JOIN gs_notification_recipient r ON r.notification_id = n.id "
        # The nightly reminder is not something a person SENT, and one row a
        # night would push every real announcement off this list inside a
        # fortnight. Its own report is on the یادآوری card.
        "WHERE n.archived=0 AND n.audience<>'" + AUTO_AUDIENCE + "' "
        # A purchase notice («فاکتور فعال»، «فعال شد») is the system talking
        # to ONE buyer about their own invoice — not an announcement anybody
        # sent, and not something to list beside the ones that were.
        "AND n.audience NOT LIKE '" + BILLING_AUDIENCE + "%' "
        "GROUP BY n.id ORDER BY n.id DESC LIMIT 40"
    )
    items = []
    for r in conn.execute(sql):
        d = dict(r)
        total = int(d["total_recipients"] or 0)
        read = int(d["read_count"] or 0)
        d["unread_count"] = max(0, total - read)
        d["read_pct"] = round((read * 100.0 / total), 1) if total > 0 else 0.0

        recip_sql = (
            "SELECT r.recipient_user_id, r.read_at, u.username, u.display "
            "FROM gs_notification_recipient r "
            "LEFT JOIN gs_user u ON u.id = r.recipient_user_id "
            "WHERE r.notification_id=? ORDER BY (r.read_at IS NOT NULL) DESC, r.read_at DESC"
        )
        recips = []
        for rr in conn.execute(recip_sql, (d["id"],)):
            ruid = rr["recipient_user_id"]
            uname = rr["username"] or ("مدیر" if ruid == ADMIN_OWNER else f"کاربر {ruid}")
            disp = rr["display"] or uname
            recips.append({
                "user_id": ruid,
                "username": uname,
                "display": disp,
                "read_at": rr["read_at"],
                "is_read": bool(rr["read_at"])
            })
        d["recipients"] = recips
        items.append(d)
    return items


def archive_notification(session, notification_id):
    if not can_send_notifications(session):
        raise GoldError("اجازهٔ بایگانی اعلان را نداری.")
    conn = db()
    with _DB_LOCK:
        conn.execute("UPDATE gs_notification SET archived=1 WHERE id=?", (int(notification_id),))
        conn.commit()
    return True


# ══════════════════════════════════════════════════════════════════════════
# The phone half of the notification centre — Web Push
# ══════════════════════════════════════════════════════════════════════════
#
# The centre above is a screen you have to OPEN. That is fine for «the price
# list changed» and useless for «you have not written today's book», which is
# a message whose entire job is to arrive when the app is closed. So the same
# notification can now leave the building: a real push, on the lock screen,
# through the browser's own push service.
#
# THREE THINGS THAT ARE NOT INCIDENTAL:
#
# 1. **The VAPID keypair is an identity, not a secret to be rotated.** Every
#    subscription a browser ever minted is bound to the public half. Generate
#    a new pair and every phone on earth goes quiet, with no error anywhere —
#    the pushes are simply refused with a 403 nobody is reading. So it is
#    written ONCE, into `gs_meta` under the system owner, and read from there
#    forever. `_vapid_keys()` will create one if the row is missing and will
#    never replace one that is there.
#
# 2. **A push is queued, never sent on the request thread.** A push service
#    that has gone slow would otherwise turn «send this notice» into a
#    thirty-second POST for the admin, and the nightly reminder into a
#    thread that holds the write lock while it talks to Google.
#
# 3. **404 and 410 are the only «forget this device».** Everything else — a
#    429, a 500, a DNS failure — is about the attempt, and deleting the row
#    for one of those is how a shop silently stops getting notifications
#    after a bad night on the push service's side.

_VAPID_KEY = "vapid_keys"
#: A device that has failed this many times in a row is answering nothing.
#: Not deleted — reported, so the person can see WHY their phone is silent.
#: It is not a life sentence either: `save_push_subscription` zeroes the
#: counter, and the app re-registers its subscription on every launch
#: (`pushSyncBoot`), so simply opening «عیار» on that phone brings it back.
_PUSH_MAX_FAILS = 20
#: Per person. A browser mints a fresh endpoint whenever it likes; without a
#: ceiling one loop in one page fills the table.
_PUSH_MAX_DEVICES = 12

_PUSH_SUBJECT = os.environ.get("GOLD_PUSH_SUBJECT") or "mailto:admin@ayardevelop.com"


#: Answered once and then remembered. The probe behind it imports
#: `cryptography` — about 155ms of native module on this box — and
#: `push_status()` is on the path of EVERY `state()` call, which is the first
#: thing a shop's phone asks for. Paid once at boot by `_push_warm()`, never
#: on a request, and free from then on.
_PUSH_READY = [None]


def push_available():
    """True when this process could actually deliver a push."""
    if _PUSH_READY[0] is not None:
        return _PUSH_READY[0]
    try:
        import gold_push
        _PUSH_READY[0] = bool(gold_push.available())
    except Exception:
        _PUSH_READY[0] = False
    return _PUSH_READY[0]


def _push_warm():
    """Pay the import and mint the keypair OFF the request path.

    Without this the first person to open «عیار» after a deploy pays ~155ms of
    module loading plus a keypair generation inside their own page load, on a
    box with one core. Started from `start_reminder_scheduler()`, which app.py
    calls at boot.
    """
    try:
        _vapid_keys()
    except Exception:
        pass


def _vapid_keys(create=True):
    """The application-server keypair, minted on first use and then fixed."""
    conn = db()
    row = conn.execute("SELECT value FROM gs_meta WHERE owner=? AND key=?",
                       (_SYSTEM_OWNER, _VAPID_KEY)).fetchone()
    if row:
        try:
            keys = json.loads(row["value"])
            if keys.get("private") and keys.get("public"):
                return keys
        except (ValueError, TypeError):
            pass
    if not create or not push_available():
        return None
    import gold_push
    keys = gold_push.generate_keys()
    with _DB_LOCK:
        # INSERT OR IGNORE, not an upsert: two requests racing on the first
        # ever push must not each write a keypair, or the second one silently
        # invalidates the subscription the first one just handed out.
        conn.execute("INSERT OR IGNORE INTO gs_meta(owner,key,value) "
                     "VALUES(?,?,?)",
                     (_SYSTEM_OWNER, _VAPID_KEY,
                      json.dumps(keys, ensure_ascii=False)))
        conn.commit()
    row = conn.execute("SELECT value FROM gs_meta WHERE owner=? AND key=?",
                       (_SYSTEM_OWNER, _VAPID_KEY)).fetchone()
    return json.loads(row["value"]) if row else keys


def vapid_public_key():
    """What the browser is told to subscribe against. Public by definition."""
    keys = _vapid_keys()
    return (keys or {}).get("public") or ""


# ── per-person switches ────────────────────────────────────────────────────

PUSH_PREF_DEFAULT = {"push_on": True, "daily_on": True}


def push_prefs(user_id):
    """Both switches for one person. A missing row means ON, on purpose."""
    row = db().execute(
        "SELECT push_on, daily_on FROM gs_push_pref WHERE user_id=?",
        (int(user_id),)).fetchone()
    if not row:
        return dict(PUSH_PREF_DEFAULT)
    return {"push_on": bool(row["push_on"]), "daily_on": bool(row["daily_on"])}


def set_push_prefs(user_id, body):
    cur = push_prefs(user_id)
    body = body or {}
    for key in ("push_on", "daily_on"):
        if key in body:
            cur[key] = bool(body[key])
    conn = db()
    with _DB_LOCK:
        conn.execute(
            "INSERT INTO gs_push_pref(user_id, push_on, daily_on, updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "push_on=excluded.push_on, daily_on=excluded.daily_on, "
            "updated_at=excluded.updated_at",
            (int(user_id), 1 if cur["push_on"] else 0,
             1 if cur["daily_on"] else 0, now_iso()))
        conn.commit()
    return cur


# ── the devices themselves ─────────────────────────────────────────────────

def _valid_endpoint(url):
    """A push endpoint is an https URL at somebody else's host.

    Checked because this string is later handed to `urlopen` by a background
    thread: a `file://` or a private address arriving from a request body is
    a server-side request forgery with a queue in front of it.
    """
    url = str(url or "").strip()
    if not url.startswith("https://") or len(url) > 800:
        return ""
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    if not host or "." not in host:
        return ""
    if host in ("localhost",) or host.endswith(".local"):
        return ""
    # Numeric hosts are never a push service and are the whole shape of an
    # SSRF attempt. Names are left alone: resolving them here would be a
    # check that a later resolve is free to disagree with.
    if all(part.isdigit() for part in host.split(".")) or ":" in host:
        return ""
    return url


def save_push_subscription(user_id, body, agent=""):
    """Remember one device. Idempotent — the same endpoint updates in place."""
    body = body or {}
    keys = body.get("keys") or {}
    endpoint = _valid_endpoint(body.get("endpoint"))
    p256dh = _s(keys.get("p256dh") or body.get("p256dh"), 200)
    auth = _s(keys.get("auth") or body.get("auth"), 60)
    if not endpoint:
        raise GoldError("آدرس اعلان این دستگاه معتبر نیست.")
    if not p256dh or not auth:
        raise GoldError("کلیدهای اعلان این دستگاه ناقص است.")
    conn = db()
    now = now_iso()
    with _DB_LOCK:
        conn.execute(
            "INSERT INTO gs_push_sub(user_id, endpoint, p256dh, auth, agent, "
            "created_at, seen_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id, "
            "p256dh=excluded.p256dh, auth=excluded.auth, "
            "agent=excluded.agent, seen_at=excluded.seen_at, "
            "last_error='', fails=0",
            (int(user_id), endpoint, p256dh, auth, _s(agent, 160), now, now))
        # Oldest first, so the device in your hand is never the one dropped.
        conn.execute(
            "DELETE FROM gs_push_sub WHERE user_id=? AND id NOT IN ("
            "SELECT id FROM gs_push_sub WHERE user_id=? "
            "ORDER BY seen_at DESC, id DESC LIMIT ?)",
            (int(user_id), int(user_id), _PUSH_MAX_DEVICES))
        conn.commit()
    # Subscribing IS the switch being turned on. A device that asked for
    # notifications and then got none because a row said `push_on=0` from six
    # months ago is the worst possible answer to a granted permission.
    set_push_prefs(user_id, {"push_on": True})
    return push_status(user_id)


def delete_push_subscription(user_id, endpoint):
    conn = db()
    with _DB_LOCK:
        conn.execute("DELETE FROM gs_push_sub WHERE user_id=? AND endpoint=?",
                     (int(user_id), str(endpoint or "")[:800]))
        conn.commit()
    return push_status(user_id)


def forget_push_device(user_id, sub_id):
    """Drop somebody ELSE'S phone from my list — an old handset, a borrowed
    laptop. Addressed by row id and scoped to the caller, because the endpoint
    that would otherwise identify it is exactly the thing that never leaves
    this process."""
    conn = db()
    with _DB_LOCK:
        conn.execute("DELETE FROM gs_push_sub WHERE id=? AND user_id=?",
                     (int(sub_id), int(user_id)))
        conn.commit()
    return push_status(user_id)


def _drop_push_endpoint(endpoint):
    conn = db()
    with _DB_LOCK:
        conn.execute("DELETE FROM gs_push_sub WHERE endpoint=?", (endpoint,))
        conn.commit()


def push_devices(user_id):
    rows = db().execute(
        "SELECT id, endpoint, agent, created_at, seen_at, last_ok, "
        "last_error, fails FROM gs_push_sub WHERE user_id=? "
        "ORDER BY id DESC", (int(user_id),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # The endpoint is a capability: anyone holding it can push to that
        # phone. It never leaves the server; the screen gets a stub that is
        # enough to tell two devices apart and useless to anyone else.
        d["endpoint"] = ""
        d["ref"] = hashlib.sha256(r["endpoint"].encode("utf-8")).hexdigest()[:8]
        out.append(d)
    return out


def push_status(user_id):
    """Everything one person's «اعلان‌ها» screen needs, in one read."""
    devices = push_devices(user_id)
    return {
        "supported": push_available(),
        "vapid": vapid_public_key(),
        "prefs": push_prefs(user_id),
        "devices": len(devices),
        "device_list": devices,
    }


# ── the delivery worker ────────────────────────────────────────────────────
#
# One thread, one bounded queue — the same shape, and the same reasoning, as
# the OTP worker above.

_PUSH_QUEUE = queue.Queue(maxsize=4000)
_PUSH_WORKER = None
_PUSH_WORKER_LOCK = threading.Lock()
_PUSH_PENDING = 0
_PUSH_IDLE = threading.Condition()
#: Counted for the admin screen and for the tests. Never persisted — this is
#: «what has this process done since it started», not a ledger.
PUSH_STATS = {"sent": 0, "failed": 0, "dropped": 0}


def _push_worker():
    global _PUSH_PENDING
    import gold_push
    while True:
        job = _PUSH_QUEUE.get()
        try:
            keys = _vapid_keys(create=False)
            if not keys:
                raise gold_push.PushError("کلید اعلان ساخته نشده است.")
            gold_push.send(
                {"endpoint": job["endpoint"],
                 "keys": {"p256dh": job["p256dh"], "auth": job["auth"]}},
                job["payload"], keys, subject=_PUSH_SUBJECT,
                ttl=job.get("ttl", 86400), urgency=job.get("urgency", "normal"))
            PUSH_STATS["sent"] += 1
            _push_mark(job["endpoint"], ok=True)
        except Exception as exc:
            gone = bool(getattr(exc, "gone", False))
            if gone:
                PUSH_STATS["dropped"] += 1
                _drop_push_endpoint(job["endpoint"])
            else:
                PUSH_STATS["failed"] += 1
                _push_mark(job["endpoint"], ok=False,
                           error="%s" % (str(exc) or type(exc).__name__))
        finally:
            with _PUSH_IDLE:
                _PUSH_PENDING -= 1
                _PUSH_IDLE.notify_all()


def _push_mark(endpoint, ok, error=""):
    conn = db()
    try:
        with _DB_LOCK:
            if ok:
                conn.execute(
                    "UPDATE gs_push_sub SET last_ok=?, last_error='', fails=0 "
                    "WHERE endpoint=?", (now_iso(), endpoint))
            else:
                conn.execute(
                    "UPDATE gs_push_sub SET last_error=?, fails=fails+1 "
                    "WHERE endpoint=?", (str(error)[:160], endpoint))
            conn.commit()
    except Exception:
        # A worker that dies takes every FUTURE push with it. Nothing in the
        # bookkeeping is worth that.
        pass


def _push_enqueue(rows, payload, ttl=86400, urgency="normal"):
    global _PUSH_WORKER, _PUSH_PENDING
    if not rows:
        return 0
    with _PUSH_WORKER_LOCK:
        if _PUSH_WORKER is None or not _PUSH_WORKER.is_alive():
            _PUSH_WORKER = threading.Thread(target=_push_worker,
                                            name="ayar-push", daemon=True)
            _PUSH_WORKER.start()
    queued = 0
    for r in rows:
        job = {"endpoint": r["endpoint"], "p256dh": r["p256dh"],
               "auth": r["auth"], "payload": payload, "ttl": ttl,
               "urgency": urgency}
        with _PUSH_IDLE:
            _PUSH_PENDING += 1
        try:
            _PUSH_QUEUE.put_nowait(job)
            queued += 1
        except queue.Full:
            with _PUSH_IDLE:
                _PUSH_PENDING -= 1
                _PUSH_IDLE.notify_all()
    return queued


def _push_rows_for(user_ids, respect_prefs=True, daily=False):
    """The devices that should actually be woken, prefs applied."""
    ids = sorted({int(u) for u in (user_ids or [])})
    if not ids:
        return []
    conn = db()
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT s.user_id, s.endpoint, s.p256dh, s.auth FROM gs_push_sub s "
        "WHERE s.user_id IN (%s) AND s.fails < ? ORDER BY s.id" % marks,
        ids + [_PUSH_MAX_FAILS]).fetchall()
    if not respect_prefs:
        return rows
    allowed = set(ids)
    for r in conn.execute(
            "SELECT user_id, push_on, daily_on FROM gs_push_pref "
            "WHERE user_id IN (%s)" % marks, ids):
        if not r["push_on"] or (daily and not r["daily_on"]):
            allowed.discard(int(r["user_id"]))
    return [r for r in rows if int(r["user_id"]) in allowed]


def push_to_users(user_ids, payload, daily=False, respect_prefs=True,
                  urgency="normal"):
    """Wake every device of these people. Returns how many were queued."""
    if not push_available():
        return 0
    if not _vapid_keys():
        return 0
    rows = _push_rows_for(user_ids, respect_prefs=respect_prefs, daily=daily)
    return _push_enqueue(rows, payload, urgency=urgency)


def push_settled(timeout=20.0):
    """Block until the queue has drained. Tests and scripts only."""
    end = time.time() + timeout
    with _PUSH_IDLE:
        while _PUSH_PENDING > 0:
            left = end - time.time()
            if left <= 0:
                return False
            _PUSH_IDLE.wait(min(0.25, left))
    return True


# ── what a notification looks like on a lock screen ────────────────────────

#: A lock screen shows two lines. Anything past this is for the card in the
#: centre, which carries the whole message.
_PUSH_BODY_MAX = 220


def _push_payload(title, body, kind="notice", notif_id=0, tag=""):
    """Small on purpose: it is encrypted into a 4KB record, and every push
    service on earth rejects the one that does not fit."""
    text = str(body or "").strip()
    # The «…» is not decoration: a notice cut mid-sentence with no mark reads
    # as the whole message, and nobody opens the app to find the rest.
    if len(text) > _PUSH_BODY_MAX:
        text = text[:_PUSH_BODY_MAX - 1].rstrip() + "…"
    return {
        "title": _s(title, 90) or "عیار",
        "body": text,
        "kind": kind,
        "id": int(notif_id or 0),
        # A tag lets a second reminder REPLACE the first on the lock screen
        # rather than stack under it. Notices keep their own id so two
        # different notices stay two notifications.
        "tag": tag or ("ayar-%s-%d" % (kind, int(notif_id or 0))),
        "at": now_iso(),
    }


# ══════════════════════════════════════════════════════════════════════════
# «یادآوری شبانه» — the reminder nobody has to remember to send
# ══════════════════════════════════════════════════════════════════════════
#
# One push, every night, to everyone who has not turned it off: come back and
# write today's book. It is the only notification this system sends on its
# own, and everything about it is answerable to the admin — the text, the
# hour, and whether it happens at all.
#
# THE CLOCK IS TEHRAN'S. Not the container's, not the phone's. The shop's day
# is a Tehran day everywhere else in this file (see `tehran_today`), and a
# reminder that fires at 22:00 UTC would reach a shopkeeper at half past one
# in the morning. That lesson has been paid for once already, in the بیلان.
#
# THE CATCH-UP WINDOW is the other half. A server that was down at ten and
# came back at eleven should still send; one that comes back at four in the
# morning must NOT. So the reminder is due inside a window after its hour and
# nowhere else, and a day it missed entirely stays missed rather than
# arriving as a buzz in the dark.

#: A time field must contain a DIGIT in each half. Without this, «۲۲:» and
#: «صبح:شب» both fold to 0 through `_i` and save silently as midnight.
_ASCII_DIGITS = re.compile(r"[0-9۰-۹٠-٩]")

_REMINDER_KEY = "daily_reminder"
#: How long after the hour a restarted server may still deliver.
_REMINDER_WINDOW_MIN = 120
#: How often the thread looks at the clock. A minute is finer than the
#: setting's own resolution, so the reminder is never late by more than one.
_REMINDER_TICK = 60.0

REMINDER_DEFAULT = {
    "enabled": True,
    "hour": 22,
    "minute": 0,
    "title": "دفتر امروز",
    "body": "تراکنش‌های امروز مغازه را ثبت کردی؟ یک دقیقه وقت بگذار و دفتر امروز را ببند.",
    # OFF by default because Mohsen asked for «هر شب» and meant it. On, it
    # spares the shops that already wrote their book today.
    "skip_active": False,
}


def _reminder_row():
    row = db().execute("SELECT value FROM gs_meta WHERE owner=? AND key=?",
                       (_SYSTEM_OWNER, _REMINDER_KEY)).fetchone()
    if not row:
        return {}
    try:
        return json.loads(row["value"]) or {}
    except (ValueError, TypeError):
        return {}


def _reminder_write(cfg):
    conn = db()
    with _DB_LOCK:
        conn.execute(
            "INSERT INTO gs_meta(owner,key,value) VALUES(?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
            (_SYSTEM_OWNER, _REMINDER_KEY,
             json.dumps(cfg, ensure_ascii=False)))
        conn.commit()


def reminder_config():
    """The stored settings over the factory ones, plus what last happened."""
    cfg = dict(REMINDER_DEFAULT)
    stored = _reminder_row()
    for key in REMINDER_DEFAULT:
        if key in stored:
            cfg[key] = stored[key]
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["skip_active"] = bool(cfg["skip_active"])
    cfg["hour"] = max(0, min(23, _i(cfg["hour"])))
    cfg["minute"] = max(0, min(59, _i(cfg["minute"])))
    cfg["last_day"] = str(stored.get("last_day") or "")
    cfg["last_at"] = str(stored.get("last_at") or "")
    cfg["last_devices"] = _i(stored.get("last_devices"))
    cfg["last_users"] = _i(stored.get("last_users"))
    cfg["at"] = "%02d:%02d" % (cfg["hour"], cfg["minute"])
    return cfg


def set_reminder_config(session, body):
    if not can_send_notifications(session):
        raise GoldError("اجازهٔ تنظیم یادآوری خودکار را نداری.")
    body = body or {}
    cfg = reminder_config()
    if "enabled" in body:
        cfg["enabled"] = bool(body["enabled"])
    if "skip_active" in body:
        cfg["skip_active"] = bool(body["skip_active"])
    # «22:00» from a time input, or two numbers. Persian digits arrive here
    # from a phone keyboard, and `_i` already folds them.
    raw_at = str(body.get("at") or "").strip()
    if raw_at:
        parts = re.split(r"[:：]", raw_at)
        if len(parts) != 2 or not all(_ASCII_DIGITS.search(p) for p in parts):
            raise GoldError("ساعت را به شکل ۲۲:۰۰ بنویس.")
        hour, minute = _i(parts[0]), _i(parts[1])
    else:
        hour = _i(body.get("hour", cfg["hour"]))
        minute = _i(body.get("minute", cfg["minute"]))
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        raise GoldError("ساعت باید بین ۰۰:۰۰ تا ۲۳:۵۹ باشد.")
    cfg["hour"], cfg["minute"] = hour, minute
    if "title" in body:
        title = _s(body.get("title"), 90)
        if not title:
            raise GoldError("عنوان یادآوری را بنویس.")
        cfg["title"] = title
    if "body" in body:
        text = str(body.get("body") or "").strip()[:220]
        if not text:
            raise GoldError("متن یادآوری را بنویس.")
        cfg["body"] = text
    stored = _reminder_row()
    keep = {k: stored[k] for k in ("last_day", "last_at", "last_devices",
                                   "last_users") if k in stored}
    out = {k: cfg[k] for k in REMINDER_DEFAULT}
    out.update(keep)
    _reminder_write(out)
    return reminder_config()


def _reminder_due(cfg, now):
    """True when `now` (Tehran) is inside today's window and today is unsent."""
    if not cfg.get("enabled"):
        return False
    day = now.date().isoformat()
    if cfg.get("last_day") == day:
        return False
    minutes_now = now.hour * 60 + now.minute
    scheduled = cfg["hour"] * 60 + cfg["minute"]
    return scheduled <= minutes_now < scheduled + _REMINDER_WINDOW_MIN


def _wrote_today(user_ids, day):
    """Who already has an entry in today's book. Used only by `skip_active`."""
    ids = sorted({int(u) for u in user_ids})
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    rows = db().execute(
        "SELECT DISTINCT owner FROM gs_txn WHERE owner IN (%s) AND day=?"
        % marks, ids + [day]).fetchall()
    return {int(r["owner"]) for r in rows}


def reminder_audience():
    """Everyone the nightly reminder is for: active accounts, and the admin."""
    ids = [r["id"] for r in db().execute(
        "SELECT id FROM gs_user WHERE active=1")]
    if ADMIN_OWNER not in ids:
        ids.append(ADMIN_OWNER)
    return sorted(set(ids))


def run_daily_reminder(now=None, force=False, only=None):
    """Send tonight's reminder if it is time. Returns what it did, always.

    `force` skips the clock and the already-sent-today mark — it is the
    admin's «ارسال آزمایشی» button and the tests, never the scheduler.
    `only` narrows it to one person, which is what makes that button safe to
    press at three in the afternoon.
    """
    now = now or datetime.now(TEHRAN_TZ)
    cfg = reminder_config()
    if not force and not _reminder_due(cfg, now):
        return {"sent": False, "reason": "not-due", "devices": 0, "users": 0}
    if not push_available():
        return {"sent": False, "reason": "no-push", "devices": 0, "users": 0}

    day = now.date().isoformat()
    audience = [int(only)] if only is not None else reminder_audience()
    if cfg.get("skip_active") and only is None:
        audience = [u for u in audience if u not in _wrote_today(audience, day)]

    # The devices are resolved BEFORE anything is written, and an empty answer
    # ends the run without a trace. Two reasons, and the second is the one
    # that matters: a reminder nobody can receive is not a reminder, and
    # marking the night «done» because it was sent to zero phones would mean
    # the shop that installs the app at half past ten never hears from it.
    # (It also keeps a test that happens to run at 22:30 Tehran from finding a
    # notification it never created.)
    rows = _push_rows_for(audience, respect_prefs=(only is None), daily=True)
    users = sorted({int(r["user_id"]) for r in rows})
    if not users:
        return {"sent": False, "reason": "no-devices", "devices": 0,
                "users": 0}

    payload = _push_payload(cfg["title"], cfg["body"], kind="reminder",
                            tag="ayar-reminder")
    # The reminder is also a row in the centre, so somebody who had their
    # phone face-down still finds it on the bell when they open the app. One
    # notification, two doors — which is the whole design of this section.
    # Addressed to the people who were actually pushed, so the bell and the
    # lock screen can never disagree about who was told.
    notif_id = _log_system_notification(cfg["title"], cfg["body"], users,
                                        mode="push")
    payload["id"] = notif_id
    devices = _push_enqueue(rows, payload, urgency="high")

    if not force:
        stored = _reminder_row() or {}
        stored.update({k: cfg[k] for k in REMINDER_DEFAULT})
        stored.update({"last_day": day, "last_at": now_iso(),
                       "last_devices": devices, "last_users": len(users)})
        _reminder_write(stored)
    return {"sent": True, "reason": "", "devices": devices,
            "users": len(users), "notification_id": notif_id, "day": day}


#: The `audience` of a notification the SYSTEM wrote. Not a value any form
#: can produce (`send_notification` folds everything to «all» or «selected»),
#: which is what makes it safe to key behaviour off.
AUTO_AUDIENCE = "auto"
#: The `audience` prefix of a notice «عیار پرو» wrote about one invoice:
#: `billing:inv:<id>` — the app turns it into a button that opens that invoice.
BILLING_AUDIENCE = "billing"
#: Archived auto-reminders older than this are deleted outright. They are one
#: sentence repeated every night; there is no history in them worth keeping.
_AUTO_KEEP_DAYS = 45


def _log_system_notification(title, body, recipients, mode="push"):
    """A notification with no human sender, written straight into the centre.

    LAST NIGHT'S IS ARCHIVED FIRST, and that is the whole point rather than
    housekeeping. The reminder is the same sentence every night: a shopkeeper
    who is away for a month would come back to thirty identical unread cards
    and a bell reading «۳۰», which is not a reminder, it is a reason to stop
    opening the app. One live reminder at a time — exactly what the `tag` on
    the lock screen already does to the banner.
    """
    conn = db()
    now = now_iso()
    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=_AUTO_KEEP_DAYS)).date().isoformat()
    with _DB_LOCK:
        conn.execute("UPDATE gs_notification SET archived=1 "
                     "WHERE audience=? AND archived=0", (AUTO_AUDIENCE,))
        # Rows, and the recipient rows under them. Deleting the parent alone
        # would leave the children behind: SQLite enforces ON DELETE CASCADE
        # only with `PRAGMA foreign_keys=ON`, which this connection does not
        # promise.
        conn.execute(
            "DELETE FROM gs_notification_recipient WHERE notification_id IN ("
            "SELECT id FROM gs_notification WHERE audience=? AND archived=1 "
            "AND created_at < ?)", (AUTO_AUDIENCE, cutoff))
        conn.execute("DELETE FROM gs_notification WHERE audience=? "
                     "AND archived=1 AND created_at < ?",
                     (AUTO_AUDIENCE, cutoff))
        cur = conn.execute(
            "INSERT INTO gs_notification (sender_user_id, sender_name, title, "
            "body, mode, audience, created_at, archived) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (ADMIN_OWNER, "یادآوری خودکار", _s(title, 120),
             str(body or "")[:2000], mode, AUTO_AUDIENCE, now))
        nid = cur.lastrowid
        for uid in recipients:
            conn.execute(
                "INSERT OR IGNORE INTO gs_notification_recipient "
                "(notification_id, recipient_user_id, created_at) "
                "VALUES (?, ?, ?)", (nid, int(uid), now))
        conn.commit()
    return nid


def billing_notification(user_id, title, body, ref="", tag=""):
    """One notice from «عیار پرو» to one buyer: a card on the bell AND a push.

    Unlike the nightly reminder nothing is archived first — «فاکتور فعال» and
    «فعال شد» are two different facts about the same invoice and both belong
    on the bell. `ref` rides in `audience` (`billing:inv:12`), which is how the
    card grows a «مشاهدهٔ فاکتور» button without a column the published build
    does not have. Pushes respect the person's switch, never the daily one.
    """
    uid = int(user_id)
    audience = BILLING_AUDIENCE + ((":" + _s(ref, 40)) if ref else "")
    conn = db()
    now = now_iso()
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_notification (sender_user_id, sender_name, title, "
            "body, mode, audience, created_at, archived) "
            "VALUES (?, ?, ?, ?, 'push', ?, ?, 0)",
            (ADMIN_OWNER, "عیار پرو", _s(title, 120), str(body or "")[:2000],
             audience, now))
        nid = cur.lastrowid
        conn.execute(
            "INSERT OR IGNORE INTO gs_notification_recipient "
            "(notification_id, recipient_user_id, created_at) VALUES (?, ?, ?)",
            (nid, uid, now))
        conn.commit()
    try:
        rows = _push_rows_for([uid], respect_prefs=True)
        if rows:
            payload = _push_payload(title, body, kind="billing", notif_id=nid,
                                    tag=tag or ("ayar-billing-" + (ref or "x")))
            _push_enqueue(rows, payload, urgency="high")
    except Exception:
        # The card is written; a phone that could not be woken is not a
        # reason to lose it.
        pass
    return nid


def offer_notification(user_ids, title, body, audience):
    """«اعلان آفر ویژه»: ONE notice with many recipients, and a push to each
    of them that has pushes on. `audience` (`billing:offer`) is what grows the
    card its «مشاهدهٔ آفر» button and what makes a tap on the push open the
    plans instead of the centre."""
    ids = sorted({int(u) for u in (user_ids or [])})
    conn = db()
    now = now_iso()
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_notification (sender_user_id, sender_name, title, "
            "body, mode, audience, created_at, archived) "
            "VALUES (?, ?, ?, ?, 'push', ?, ?, 0)",
            (ADMIN_OWNER, "عیار پرو", _s(title, 120), str(body or "")[:2000],
             _s(audience, 40), now))
        nid = cur.lastrowid
        for uid in ids:
            conn.execute(
                "INSERT OR IGNORE INTO gs_notification_recipient "
                "(notification_id, recipient_user_id, created_at) VALUES (?, ?, ?)",
                (nid, uid, now))
        conn.commit()
    try:
        push_to_users(ids, _push_payload(title, body, kind="billing", notif_id=nid,
                                         tag="ayar-offer-%d" % nid),
                      urgency="high")
    except Exception:
        pass
    return nid


_REMINDER_THREAD = None
_REMINDER_LOCK = threading.Lock()


_HOUSEKEEPING_EVERY = 3600.0
_HOUSEKEEPING_AT = [0.0]


def housekeeping(force=False):
    """The disk chores nobody's request pays for. At most once an hour.

    So far there is one: an import upload somebody abandoned. It used to be
    swept only when THAT account started another import, so a shop that opened
    the wizard once and never came back left its `.BAK` on the disk forever.
    """
    now = time.monotonic()
    if not force and now - _HOUSEKEEPING_AT[0] < _HOUSEKEEPING_EVERY:
        return False
    _HOUSEKEEPING_AT[0] = now
    try:
        import gold_import
        gold_import.sweep_all()
    except Exception:
        # Housekeeping is never allowed to take the scheduler with it.
        pass
    try:
        # «عیار پرو»: expired card invoices, receipt photos past their keep,
        # and the two «رو به پایان» reminders. Each chore guards itself.
        import ayar_billing
        ayar_billing.housekeeping()
    except Exception:
        pass
    return True


def _reminder_loop():
    while True:
        try:
            run_daily_reminder()
        except Exception:
            # A scheduler that dies stops being a scheduler and says nothing
            # about it. Every tick is independent.
            pass
        try:
            housekeeping()
        except Exception:
            pass
        time.sleep(_REMINDER_TICK)


_WARMED = [False]


def start_reminder_scheduler():
    """One daemon thread. Safe to call twice; only the first one starts."""
    global _REMINDER_THREAD
    # Warming happens even when the schedule itself is switched off: the cost
    # this avoids belongs to the notification SCREEN, which exists either way.
    with _REMINDER_LOCK:
        warm = not _WARMED[0]
        _WARMED[0] = True
    if warm:
        threading.Thread(target=_push_warm, name="ayar-push-warm",
                         daemon=True).start()
        # Once at boot, and on its own thread: a leftover upload should not
        # wait for the first tick, and sweeping a directory must not sit in
        # front of the port opening.
        threading.Thread(target=housekeeping, kwargs={"force": True},
                         name="ayar-housekeeping", daemon=True).start()
    if os.environ.get("GOLD_REMINDER_OFF") == "1":
        return False
    with _REMINDER_LOCK:
        if _REMINDER_THREAD is not None and _REMINDER_THREAD.is_alive():
            return False
        _REMINDER_THREAD = threading.Thread(target=_reminder_loop,
                                            name="ayar-reminder", daemon=True)
        _REMINDER_THREAD.start()
    return True


def _cookie_secure(handler=None):
    """Secure in production. Tests set GOLD_COOKIE_SECURE=0.

    Host=localhost must NOT drop Secure on a reachable process: the
    container is published only to loopback, but a cookie minted without
    Secure would still travel on a later HTTP request if the process
    were ever exposed.
    """
    flag = (os.environ.get("GOLD_COOKIE_SECURE") or "").strip().lower()
    if flag in ("0", "false", "no"):
        return False
    if flag in ("1", "true", "yes"):
        return True
    proto = ""
    if handler is not None:
        proto = ((handler.headers.get("X-Forwarded-Proto")
                  or handler.headers.get("X-Forwarded-Protocol")
                  or "").split(",")[0].strip().lower())
        host = (handler.headers.get("Host") or "").split(":")[0].strip("[]").lower()
        if proto == "https" or host in GOLD_HOSTS:
            return True
    return True


def _set_session_cookie(handler, token, max_age=_SESSION_TTL, name=COOKIE):
    attrs = ("Path=/; Max-Age=%d; SameSite=Lax; HttpOnly" % max_age)
    if _cookie_secure(handler):
        attrs += "; Secure"
    handler.send_header("Set-Cookie", "%s=%s; %s" % (name, token, attrs))


def _set_csrf_cookie(handler, token=None, max_age=_SESSION_TTL):
    token = token or _cookie(handler, CSRF_COOKIE) or secrets.token_urlsafe(32)
    attrs = ("Path=/; Max-Age=%d; SameSite=Lax" % max_age)
    if _cookie_secure(handler):
        attrs += "; Secure"
    handler.send_header("Set-Cookie", "%s=%s; %s" % (CSRF_COOKIE, token, attrs))
    return token


def csrf_ok(handler):
    cookie = _cookie(handler, CSRF_COOKIE) or ""
    header = (handler.headers.get(CSRF_HEADER)
              or handler.headers.get("X-Csrf-Token") or "")
    if not cookie or not header:
        return False
    if len(cookie) != len(header):
        return False
    return hmac.compare_digest(cookie, header)


def _client_ip(handler):
    try:
        remote = handler.client_address[0]
    except Exception:
        remote = ""
    if remote in ("127.0.0.1", "::1"):
        xff = (handler.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if xff:
            return xff
        xri = (handler.headers.get("X-Real-IP") or "").strip()
        if xri:
            return xri
    return remote or ""


# One ticket writes a row of up to 4KB and posts one email through a paid
# provider. Both are somebody else's resource, and neither had a ceiling: a
# stuck retry loop — or a bored account — could have filled the table and the
# month's email quota between two taps. Three limits, cheapest first, all of
# them served by the index that already exists on (owner, created_at).
_TICKET_GAP_SECONDS = 45          # between two tickets from one account
_TICKET_SAME_MINUTES = 15         # before the SAME text may be sent again
_TICKET_DAILY_MAX = 20            # in any rolling 24 hours


def _stamp_age(stamp, now):
    """Seconds since a stored `now_iso()` stamp, or a very large number.

    `now_iso()` writes LOCAL time with its offset attached, so a stamp written
    before a timezone change still says what it meant. A stamp with no offset
    at all (an older row, a hand-written fixture) is read as local time, which
    is what wrote it.
    """
    try:
        when = datetime.fromisoformat(str(stamp))
    except Exception:
        return 10 ** 9
    if when.tzinfo is None:
        when = when.astimezone()
    return (now - when).total_seconds()


def _ticket_allowance(owner, msg):
    """Raise GoldError unless this account may send one more ticket now."""
    now = datetime.now(timezone.utc)
    # Built the same way `created_at` is, so comparing the two as TEXT in
    # SQLite compares like with like.
    day_ago = (now - timedelta(hours=24)).astimezone().isoformat(timespec="seconds")
    rows = db().execute(
        "SELECT message, created_at FROM gs_ticket "
        "WHERE owner=? AND created_at>=? ORDER BY created_at DESC",
        (owner, day_ago)).fetchall()
    if len(rows) >= _TICKET_DAILY_MAX:
        raise GoldError("امروز به اندازهٔ کافی تیکت فرستادی. فردا دوباره باز "
                        "می‌شود؛ اگر کار فوری است همان‌جا در تیکت قبلی بنویس.")
    if not rows:
        return
    if _stamp_age(rows[0]["created_at"], now) < _TICKET_GAP_SECONDS:
        raise GoldError("تیکت قبلی همین الان رفت. چند لحظه صبر کن.")
    for row in rows:
        if _stamp_age(row["created_at"], now) > _TICKET_SAME_MINUTES * 60:
            break
        if (row["message"] or "").strip() == msg:
            raise GoldError("همین پیام را چند دقیقه پیش فرستادی؛ رسیده است.")


def send_ticket(owner, body, me, ip="", user_agent=""):
    """Handle support/feedback ticket submission and email to TICKET_TARGET_EMAIL."""
    msg = _s((body or {}).get("message"), 4000).strip()
    if not msg:
        raise GoldError("متن پیام یا سوال خود را بنویسید.")
    cat = _s((body or {}).get("category"), 50).strip() or "پیشنهاد"
    email = _s((body or {}).get("email") or (body or {}).get("contact"), 150).strip()
    if not email or "@" not in email or "." not in email.split("@")[-1] or len(email.split("@")[-1].split(".")[-1]) < 2:
        raise GoldError("لطفاً یک آدرس ایمیل معتبر برای پاسخ و پیگیری وارد کنید.")
    # After the form is known to be filled in properly, and before anything is
    # written or sent: a malformed request should hear what is wrong with it,
    # not «چند لحظه صبر کن».
    _ticket_allowance(owner, msg)
    contact = email
    user_info = me.get("username", "") or ("کاربر %s" % owner)
    # From the row, not from the session dict the caller happened to hand in:
    # an admin's session has no address at all, and a browser's copy of one is
    # not evidence of anything.
    who = user_row(owner)
    user_email = (who["email"] if who else "") or me.get("email", "")
    user_phone = (who["phone"] if who else "") or me.get("phone", "")
    shop_title = settings(owner).get("shop_name", "") or "عیار"
    created_at = now_iso()
    tehran_tz = timezone(timedelta(hours=3, minutes=30))
    local_time = datetime.now(timezone.utc).astimezone(tehran_tz).strftime("%Y/%m/%d %H:%M:%S")

    subject = "تیکت پشتیبانی عیار [%s] - %s (%s)" % (cat, shop_title, user_info)
    body_text = (
        "پیام پشتیبانی و تیکت جدید در عیار\n"
        "------------------------------------\n"
        "دسته‌بندی: %s\n"
        "نام مغازه: %s\n"
        "شناسه کاربر: %s (نام کاربری: %s)\n"
        "ایمیل پاسخ و پیگیری: %s\n"
        "اطلاعات حساب کاربر: ایمیل: %s | موبایل: %s\n"
        "زمان ارسال: %s (تهران) | %s (UTC)\n"
        "آدرس IP: %s\n"
        "مرورگر: %s\n"
        "\nمتن درخواست:\n%s\n"
    ) % (cat, shop_title, owner, user_info, email, user_email or "-", user_phone or "-",
         local_time, created_at, ip or "-", user_agent or "-", msg)

    body_html = (
        '<div dir="rtl" style="font-family: Tahoma, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif; '
        'line-height: 1.6; color: #1e293b; max-width: 620px; margin: 0 auto; border: 1px solid #e2e8f0; '
        'border-radius: 12px; overflow: hidden; background: #ffffff;">'
        '<div style="background: #0f172a; color: #fbbf24; padding: 20px 24px; font-size: 18px; font-weight: bold;">'
        '✉️ پیام پشتیبانی جدید در عیار'
        '</div>'
        '<div style="padding: 24px;">'
        '<p style="margin-top:0; font-size: 14px; color: #475569;">تیکت جدید با مشخصات زیر در سیستم ثبت شد:</p>'
        '<table style="width: 100%%; border-collapse: collapse; margin-bottom: 20px; font-size: 13.5px;">'
        '<tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 8px 0; color: #64748b; width: 140px;">دسته‌بندی:</td>'
        '<td style="padding: 8px 0; font-weight: bold; color: #0f172a;">%s</td></tr>'
        '<tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 8px 0; color: #64748b;">نام مغازه:</td>'
        '<td style="padding: 8px 0; font-weight: bold; color: #b45309;">%s</td></tr>'
        '<tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 8px 0; color: #64748b;">شناسه و نام کاربری:</td>'
        '<td style="padding: 8px 0; color: #0f172a;">%s (شناسه: %s)</td></tr>'
        '<tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 8px 0; color: #64748b;">ایمیل پاسخ و پیگیری:</td>'
        '<td style="padding: 8px 0; font-weight: bold; color: #2563eb;">%s</td></tr>'
        '<tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 8px 0; color: #64748b;">اطلاعات حساب کاربر:</td>'
        '<td style="padding: 8px 0; color: #0f172a;">ایمیل: %s | موبایل: %s</td></tr>'
        '<tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 8px 0; color: #64748b;">زمان ارسال:</td>'
        '<td style="padding: 8px 0; color: #0f172a;">%s (تهران)</td></tr>'
        '<tr style="border-bottom: 1px solid #f1f5f9;"><td style="padding: 8px 0; color: #64748b;">آدرس IP:</td>'
        '<td style="padding: 8px 0; color: #64748b; font-size: 12px;">%s</td></tr>'
        '</table>'
        '<div style="font-size: 13px; color: #64748b; margin-bottom: 8px;">متن پیام:</div>'
        '<div style="background: #f8fafc; border: 1px solid #e2e8f0; border-right: 4px solid #f59e0b; '
        'padding: 16px; border-radius: 8px; white-space: pre-wrap; font-size: 14.5px; color: #0f172a; line-height: 1.7;">'
        '%s'
        '</div>'
        '</div>'
        '<div style="background: #f8fafc; padding: 12px 24px; font-size: 11.5px; color: #94a3b8; text-align: center; border-top: 1px solid #f1f5f9;">'
        'سیستم حسابداری طلا و جواهر عیار — ayardevelop.com'
        '</div>'
        '</div>'
    ) % (html.escape(cat), html.escape(shop_title), html.escape(user_info), owner,
         html.escape(email), html.escape(user_email or "—"), html.escape(user_phone or "—"),
         local_time, html.escape(ip or "—"), html.escape(msg))

    email_status = ""
    email_ref = ""
    if _resend_key():
        idem_key = "ticket-" + hashlib.sha256(("%d:%s:%s" % (owner, created_at, msg)).encode("utf-8")).hexdigest()[:32]
        payload = {
            "from": _email_from(),
            "to": [TICKET_TARGET_EMAIL],
            "reply_to": email,
            "subject": subject,
            "html": body_html,
            "text": body_text,
        }
        status, parsed, neterr = _resend_post(payload, idem_key, timeout=_email_timeout())
        if 200 <= status < 300 and isinstance(parsed, dict):
            email_ref = str(parsed.get("id") or "")[:64]
            email_status = "sent"
        else:
            tag = neterr or _resend_error_tag(status, parsed)
            email_status = "failed:" + tag
    else:
        email_status = "skipped:no-key"

    conn = db()
    with _DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_ticket(owner,username,category,message,contact,ip,user_agent,email_status,email_ref,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (owner, user_info, cat, msg, contact, ip, user_agent, email_status, email_ref, created_at))
        conn.commit()
        tid = cur.lastrowid

    # The letter becomes a conversation right away, so «تیکت‌های من» shows it
    # the moment the sheet closes. The bot's worker would lift it within
    # seconds anyway — this is only about the shop not waiting for that.
    try:
        import ayar_support
        ayar_support.import_ledger_tickets()
    except Exception:
        pass

    return {
        "id": tid,
        "status": "ok",
        "email_status": email_status,
        "created_at": created_at,
    }


def _send_json_with_cookie(handler, data, token=None, max_age=_SESSION_TTL,
                           status=200, view=None, view_age=6 * 3600):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    if token is not None:
        _set_session_cookie(handler, token, max_age)
        _set_csrf_cookie(handler)
    if view is not None:
        _set_session_cookie(handler, view, view_age, VIEW_COOKIE)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


# ── routing: two functions, called from one tagged block in app.py ──────────

def route_get(handler, path, query, authorized=None):
    """Return True when this module owned the request. Never raises upward.

    The module decides its OWN access rules rather than being slotted into the
    host's gate, so `app.py` needs exactly one call site per verb and removing
    it can't leave a half-wired route behind. Manifest and icon stay public for
    the same reason the rest of the system's PWA assets do: the browser fetches
    them without cookies, and a 302 there silently breaks «add to home screen».

    On the shop's own domain the same routes answer from the root. That is
    done ONCE, here, by rewriting the path into the canonical spelling before
    a single rule below has looked at it — so there is exactly one router, not
    two that have to be kept in agreement.
    """
    own = own_domain(handler)
    if own:
        if path in _ROOT_PATHS:
            path = _ROOT_PATHS[path]
        elif path.startswith(PREFIX):
            # The corridor spelling still resolves on this domain, but it is
            # not where the shop lives — one canonical URL, or a customer
            # bookmarks the long one and it outlives the short one.
            handler.redirect(public_path(True, path))
            return True

    if path == "/apps/gold/gold.webmanifest":
        _send_bytes(handler, manifest(own),
                    "application/manifest+json; charset=utf-8", "no-cache")
        return True
    if path in ("/apps/gold/icon-32.png", "/apps/gold/icon-64.png",
                "/apps/gold/icon-192.png", "/apps/gold/icon-512.png",
                "/apps/gold/icon-180.png"):
        want = next(n for n in (32, 64, 180, 192, 512)
                    if ("icon-%d.png" % n) in path)
        _send_bytes(handler, icon_png(want),
                    "image/png", "public, max-age=604800")
        return True
    # «بررسی نصب» — the one page that answers «چرا نصب نمی‌شود؟» from the
    # device itself rather than from the server. Public: whoever needs it is
    # standing outside, with no session and a phone that will only make a
    # shortcut. It carries the shop's manifest so the browser will answer for
    # THIS app — a manifest applies only inside its own scope.
    if path in ("/apps/gold/install", "/apps/gold/install/"):
        _serve_install_page(handler, own)
        return True
    if path == "/apps/gold/favicon.ico":
        _send_bytes(handler, icon_png(32),
                    "image/png", "public, max-age=604800")
        return True
    mark_name = path.rsplit("/", 1)[-1]
    if path.startswith("/apps/gold/") and mark_name in _MARK_ASSETS:
        try:
            blob, ctype = mark_asset(mark_name)
        except FileNotFoundError:
            send_not_found(handler)
            return True
        _send_bytes(handler, blob, ctype, "public, max-age=604800")
        return True
    # The shared app-shell worker, served under this module's own scope so the
    # shop opens from cache like every other app. The file is scope-agnostic —
    # it reads its own registration scope — so there is nothing gold-specific
    # to keep in step here. Public for the same reason the manifest is: the
    # browser re-fetches a worker script on its own schedule, and a 302 to a
    # login form would register a login page as the shop's worker.
    # The shared install engine. On this domain nothing outside the shop's own
    # allowlist exists, so without this line «بررسی نصب» loaded a 404 and
    # printed «سیستم‌عامل: نامشخص» beside a manifest it had just read itself —
    # a checker that fails silently is worse than none. Public static code.
    if path in ("/pwa.js", "/apps/gold/pwa.js"):
        _serve_file(handler, "pwa.js", "text/javascript; charset=utf-8", own)
        return True
    if path == "/apps/gold/service-worker.js":
        _serve_file(handler, "service-worker.js",
                    "text/javascript; charset=utf-8", own)
        return True
    # The module's own login screen. Public by necessity, and deliberately NOT
    # the system's /login — the shopkeeper must never be sent to a form that
    # asks for the admin's password.
    if path in ("/apps/gold/login", "/apps/gold/login/"):
        _serve_login_page(handler, own)
        return True
    # The sales page, at its own name. The ROOT serves it too (below) to
    # anything that did not ask for the app — this spelling is the one that
    # survives the standalone check on the page itself, so it is how the site
    # is read from INSIDE the installed app, and how a test looks at it.
    if path in ("/apps/gold/landing", "/apps/gold/landing/"):
        _serve_landing_page(handler, own,
                            signed_in=whoami(handler, authorized) is not None)
        return True

    if path == "/api/gold/auth/csrf":
        token = _cookie(handler, CSRF_COOKIE) or secrets.token_urlsafe(32)
        body = json.dumps({"ok": True, "csrfToken": token},
                          ensure_ascii=False).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        _set_csrf_cookie(handler, token)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(body)
        return True

    is_page = path in ("/apps/gold", "/apps/gold/")
    if not is_page and not path.startswith("/api/gold/"):
        return False

    me = whoami(handler, authorized)
    # Which of the two things the root is, this time. The app is what the
    # installed tile asks for by name (`?app=1`); everything else arriving at
    # the shop's own domain is somebody READING the site, and gets the site —
    # signed in or not, because a shopkeeper showing the product to a colleague
    # is not asking to be dropped into his own books. On the main domain
    # `/apps/gold/` stays the internal corridor it has always been.
    as_site = own and not wants_app(query)
    if me is None:
        if is_page and as_site:
            # A stranger at the root gets the story, not a password box.
            _serve_landing_page(handler, True)
        elif is_page:
            # A support email's «مشاهده و پاسخ در عیار» carries `ticket`; a
            # session that ended in the meantime must not cost that pointer.
            target = public_path(own, "/apps/gold/login")
            wanted = _i((query.get("ticket") or [0])[0])
            if wanted > 0:
                target += "?ticket=%d" % wanted
            handler.redirect(target)
        else:
            handler.send_json_nostore({"ok": False, "error": "unauthorized"}, 401)
        return True
    owner = me["owner"]

    if is_page:
        if path == "/apps/gold":
            handler.redirect(public_path(own, "/apps/gold/"))
        elif as_site:
            _serve_landing_page(handler, True, signed_in=True)
        else:
            _serve_file(handler, "gold.html", own=own)
        return True

    tail = path[len("/api/gold/"):]

    def one(key, default=None):
        return (query.get(key) or [default])[0] or default

    try:
        if tail == "brand-logo":
            blob = brand_logo(owner)
            if not blob:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
            else:
                _send_bytes(handler, blob, "image/png", "private, no-store")
        elif tail == "state":
            online = refresh_online_rate(owner)
            handler.send_json_nostore(
                {"ok": True, "state": state(owner, session=me,
                                             online_rate=online)})
        elif tail == "notifications":
            unread = one("unread") in ("1", "true")
            limit = _i(one("limit", 50)) or 50
            who = session_person(me)
            notifs = get_notifications(who, unread_only=unread, limit=limit)
            handler.send_json_nostore(
                {"ok": True, "notifications": notifs,
                 "unread_count": unread_notification_count(who),
                 "push": push_status(who)})
        elif tail == "notifications/admin":
            if not can_send_notifications(me):
                handler.send_json_nostore({"ok": False, "error": "دسترسی غیرمجاز"}, 403)
                return True
            data = admin_notifications(me)
            users_list = users_active_brief()
            handler.send_json_nostore({"ok": True, "admin_notifications": data, "active_users": users_list})
        elif tail == "statement":
            cid = _i((query.get("customer") or [0])[0])
            handler.send_json_nostore({"ok": True, **statement(
                owner, cid, one("from"), one("to"))})
        elif tail == "returnable-deliveries":
            handler.send_json_nostore({"ok": True, "deliveries":
                returnable_deliveries(owner, _i(one("customer")),
                                      one("from"), one("to"),
                                      _i(one("editing")))})
        elif tail == "bank":
            handler.send_json_nostore({"ok": True, **bank_statement(
                owner, _i(one("id")), one("from"), one("to"))})
        elif tail == "cat":
            handler.send_json_nostore({"ok": True, **cat_statement(
                owner, _i(one("id")), one("from"), one("to"))})
        elif tail == "item":
            handler.send_json_nostore({"ok": True, **item_statement(
                owner, _i(one("id")), one("from"), one("to"))})
        elif tail == "discounts":
            handler.send_json_nostore({"ok": True, "discounts": discounts(
                owner, one("from"), one("to"))})
        elif tail == "txns":
            handler.send_json_nostore({"ok": True, "txns": txns(
                owner,
                limit=_i((query.get("limit") or [400])[0]) or 400,
                customer_id=_i((query.get("customer") or [0])[0]) or None,
                day=(query.get("day") or [None])[0],
                kind=(query.get("kind") or [None])[0],
                frm=one("from"), to=one("to"))})
        elif tail == "report":
            handler.send_json_nostore({"ok": True, "report": report(
                owner, _i((query.get("days") or [30])[0]) or 30)})
        # ── «خرید عیار پرو» ──────────────────────────────────────────────
        # Reads only. The app polls `billing/invoice` every few seconds while
        # a checkout is on screen, so it answers with ONE invoice, not state.
        elif tail.startswith("billing/") or tail.startswith("admin/billing/"):
            _route_billing_get(handler, tail, one, me)
        # ── «پشتیبانی عیار»: a shop's own ticket threads ──────────────────
        elif tail.startswith("support/"):
            _route_support_get(handler, tail, one, me)
        elif tail == "delete-impact":
            handler.send_json_nostore({"ok": True, "impact": delete_impact(
                owner, _s(one("kind"), 20), _i(one("id")))})
        elif tail == "rewind/options":
            import ayar_history
            person = _rewind_person(me)
            if person is None:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
            else:
                handler.send_json_nostore({"ok": True, **ayar_history.options(person)})
        # ── «عیار AI» ────────────────────────────────────────────────────
        # Every route below re-asks `gate()` rather than trusting the flag it
        # put in `state`: a screen the app decided not to draw is not a screen
        # the server has decided not to answer.
        elif tail == "ai/pulse":
            import gold_ai
            gold_ai.gate(me)
            body = gold_ai.pulse(owner)
            handler.send_json_nostore(
                {"ok": True, "pulse": body,
                 "chat": gold_ai.chat_history(owner, 12),
                 "ready": gold_ai.ai_ready(),
                 "suggestions": gold_ai.SUGGESTIONS})
        elif tail in ("receipt.pdf", "export.pdf"):
            # A file, not JSON — the browser is following a link, so an error
            # has to arrive as something a person can read on a blank tab
            # rather than as a JSON body they will never see.
            blob, name = (export_pdf(owner, query) if tail == "export.pdf"
                          else receipt_pdf(owner, query))
            handler.send_response(200)
            handler.send_header("Content-Type", "application/pdf")
            handler.send_header("Content-Disposition",
                                _attachment(name, inline=(
                                    (query.get("inline") or ["0"])[0] == "1")))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(blob)))
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(blob)
        else:
            handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
    except GoldGate as e:
        handler.send_json_nostore(
            {"ok": False, "error": str(e), "gate": e.code}, 403)
    except GoldError as e:
        if tail in ("receipt.pdf", "export.pdf"):
            # This route is opened as a LINK, so its failure lands on a blank
            # tab. A JSON body there is a wall of braces; the reason has to be
            # a sentence — and it names the thing that failed, because these
            # two are reached from different screens.
            what = "خروجی" if tail == "export.pdf" else "رسید"
            body = ("<!doctype html><meta charset=utf-8>"
                    "<meta name=viewport content='width=device-width'>"
                    "<title>%s ساخته نشد</title>"
                    "<body style=\"font:16px system-ui;direction:rtl;"
                    "padding:40px;text-align:center;background:#111;color:#eee\">"
                    "<h2 style='color:#e0b64a'>%s ساخته نشد</h2><p>%s</p>"
                    % (what, what, html.escape(str(e)))).encode("utf-8")
            handler.send_response(400)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            if handler.command != "HEAD":
                handler.wfile.write(body)
        else:
            handler.send_json_nostore({"ok": False, "error": str(e)}, 400)
    return True


# owner-scoped mutations: (owner, body) → extra fields for the response
_POST_ROUTES = {
    "customer":  lambda o, b: {"id": save_customer(o, b)},
    "bank":      lambda o, b: {"id": save_bank(o, b)},
    "cashbox":   lambda o, b: {"id": ensure_cash_box(o)},
    "balance":   lambda o, b: {"id": save_balance(o, b)},
    "cat":       lambda o, b: {"id": save_cat(o, b)},
    "item":      lambda o, b: {"id": save_item(o, b)},
    "item/archive": lambda o, b: {"id": archive_item(o, _i(b.get("id")), b.get("folder_id"))},
    "item/restore": lambda o, b: {"id": restore_item(o, _i(b.get("id")))},
    "folder":    lambda o, b: {"id": save_folder(o, b)},
    "item/merge": lambda o, b: {"id": merge_item(o, _i(b.get("keep")),
                                                 _i(b.get("drop")))},
    "cheque":    lambda o, b: {"id": save_cheque(o, b)},
    "investment": lambda o, b: {"id": save_investment(o, b)},
    "investment/status": set_investment_active,
    "investment/settle": settle_investment,
    "txn":       lambda o, b: {"id": add_txn(o, b)},
    "txn/batch": add_money_batch,
    "melt":      lambda o, b: {"id": save_melt(o, b)},
    "txn/update": lambda o, b: {"id": update_txn(o, _i(b.get("id")), b)},
    "settle":    lambda o, b: {"id": settle(o, b)},
    "convert/coin-to-gold": lambda o, b: {"id": convert_coin_to_gold(o, b)},
    "convert_coin_gold": lambda o, b: {"id": convert_coin_to_gold(o, b)},
    "discount":  lambda o, b: discount(o, b),
    "damage":    lambda o, b: damage(o, b),
    "transfer":  lambda o, b: transfer(o, b),
    "transfer/batch": transfer_batch,
    "rate":      lambda o, b: {"rates": save_rate(o, b)},
    "rate/online": request_online_rate,
    "settings":  lambda o, b: {"settings": save_settings(o, b)},
    "brand-logo": lambda o, b: {"brand": save_brand_logo(o, b)},
    "brand-logo/delete": lambda o, b: {"brand": delete_brand_logo(o)},
    "close":     lambda o, b: close_day(o, b),
    # Answers with the fresh state the generic handler appends anyway. There
    # is deliberately no «demo» beside it any more: invented rows written into
    # a shopkeeper's real ledger were removed from the product on 2026-09-12
    # (scripts/gold-remove-demo-data.py cleaned every ledger that had them).
    "wipe":      lambda o, b: wipe_all(o),
}
_DELETE_ROUTES = {
    "customer": delete_customer, "bank": delete_bank, "cat": delete_cat,
    "item": delete_item, "folder": delete_folder,
    "cheque": delete_cheque, "txn": delete_txn,
    "balance": delete_balance, "melt": delete_melt,
    "investment": delete_investment,
    "investment/settlement": delete_investment_settlement,
}


# The routes that run BEFORE a session exists. Spelled out as a set rather
# than matched on the `auth/` prefix, because `auth/password` is NOT one of
# them — it needs a session, and a prefix test silently swallowed it into the
# pre-session branch, where it could only ever answer «not found».
_PRE_SESSION = {"auth/login", "auth/signup", "auth/signup-code", "auth/logout",
                "auth/me", "auth/forgot", "auth/reset"}


def _route_auth_post(handler, tail, body, authorized):
    """The routes that run BEFORE there is a session, plus logout."""
    if tail == "auth/login":
        uid, username = login(body, ip=_client_ip(handler))
        _send_json_with_cookie(handler, {"ok": True, "username": username},
                               token=make_token(uid))
        return True
    if tail == "auth/signup-code":
        handler.send_json_nostore(
            {"ok": True, "code": request_signup_code(body, ip=_client_ip(handler))})
        return True
    if tail == "auth/signup":
        uid = signup(body)
        _send_json_with_cookie(handler, {"ok": True, "plan": "demo",
                                         "days": signup_days()},
                               token=make_token(uid))
        return True
    if tail == "auth/forgot":
        handler.send_json_nostore(
            {"ok": True, **request_reset(body, ip=_client_ip(handler))})
        return True
    if tail == "auth/reset":
        # Straight into a session: the person just proved they hold the
        # account's contact channel AND set a new password, which is strictly
        # more than a login proves.
        uid, username = confirm_reset(body)
        _send_json_with_cookie(handler, {"ok": True, "username": username},
                               token=make_token(uid))
        return True
    if tail == "auth/logout":
        # The impersonation cookie goes with it. Leaving it behind would put
        # the admin back inside somebody else's ledger on their next login.
        _send_json_with_cookie(handler, {"ok": True}, token="", max_age=0,
                               view="", view_age=0)
        return True
    if tail == "auth/me":
        me = whoami(handler, authorized)
        handler.send_json_nostore({"ok": bool(me), "session": me or {}})
        return True
    return False


def _support_unread(person):
    try:
        import ayar_support
        return ayar_support.unread_count(person) if person else 0
    except Exception:
        return 0


def _support_person(me):
    """The shop a support route may speak for, or None.

    Only a shopkeeper in their own session. The admin has no tickets of his
    own, and an admin standing inside somebody's ledger is not that person —
    he answers tickets from the bot, never by impersonating the sender."""
    if not me or me.get("admin") or me.get("viewing"):
        return None
    return int(me.get("owner") or 0) or None


def _rewind_person(me):
    """The shop whose books «بازگردانی» may move, or None (feature off, admin,
    or an admin viewing somebody else's ledger)."""
    if not release_on("ledger_rewind", me):
        return None
    return _support_person(me)


def _route_support_get(handler, tail, one, me):
    import ayar_support
    person = _support_person(me)
    if person is None:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
        return
    if tail == "support/tickets":
        handler.send_json_nostore({"ok": True,
                                   "tickets": ayar_support.customer_tickets(person),
                                   "unread": ayar_support.unread_count(person)})
    elif tail == "support/ticket":
        out = ayar_support.customer_thread(person, _i(one("id")))
        out.update(ok=True, unread=ayar_support.unread_count(person))
        handler.send_json_nostore(out)
    elif tail == "support/file":
        blob, mime = ayar_support.customer_file(person, _i(one("id")))
        if not blob:
            handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
        else:
            _send_bytes(handler, blob, mime or "application/octet-stream",
                        "private, max-age=86400")
    else:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)


def _route_support_post(handler, tail, body, me):
    import ayar_support
    person = _support_person(me)
    if person is None:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
        return
    if tail == "support/reply":
        out = ayar_support.customer_reply(person, _i(body.get("id")), body.get("text"))
    elif tail == "support/close":
        out = ayar_support.customer_close(person, _i(body.get("id")))
    else:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
        return
    out.update(ok=True, unread=ayar_support.unread_count(person))
    handler.send_json_nostore(out)


SUPPORT_UPLOAD_MAX = 8 * 1024 * 1024


def support_upload(handler, query, authorized=None):
    """`POST /api/gold/support/upload?ticket=N&caption=…` with the raw image.

    Raw bytes for the same reason as a receipt: base64 inside JSON is a third
    bigger and the host's JSON reader refuses large bodies. Called by both
    doors (app.py and ayar_web.py) BEFORE their JSON readers."""
    import ayar_support
    try:
        if not csrf_ok(handler):
            handler.send_json_nostore({"ok": False, "error": "درخواست نامعتبر است."}, 403)
            return
        me = whoami(handler, authorized)
        if me is None:
            handler.send_json_nostore({"ok": False, "error": "unauthorized"}, 401)
            return
        person = _support_person(me)
        if person is None:
            handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
            return
        length = int(handler.headers.get("Content-Length") or "-1")
        if length < 0:
            raise GoldError("اندازهٔ عکس معلوم نیست.")
        if length > SUPPORT_UPLOAD_MAX:
            raise GoldError("عکس باید کمتر از ۸ مگابایت باشد.")
        blob = handler.rfile.read(length) if length else b""
        if len(blob) < length:
            raise GoldError("بارگذاری عکس ناتمام ماند؛ دوباره بفرست.")
        caption = _s((query.get("caption") or [""])[0], ayar_support.MSG_MAX_CHARS)
        out = ayar_support.customer_upload(
            person, _i((query.get("ticket") or [0])[0]), blob, caption)
        out.update(ok=True, unread=ayar_support.unread_count(person))
        handler.send_json_nostore(out)
    except GoldError as e:
        handler.send_json_nostore({"ok": False, "error": str(e)}, 400)
    except sqlite3.Error:
        handler.send_json_nostore({"ok": False, "error": "خطای پایگاه داده."}, 500)


def _billing_gate(me):
    """Every billing route answers «not found» until `pro_billing` is on HERE."""
    import ayar_billing
    if not ayar_billing.feature_on(me):
        raise _BillingOff()
    return ayar_billing


class _BillingOff(Exception):
    pass


def _route_billing_get(handler, tail, one, me):
    try:
        billing = _billing_gate(me)
    except _BillingOff:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
        return
    if tail == "billing/state":
        handler.send_json_nostore({"ok": True, "billing": billing.client_state(me)})
    elif tail == "billing/invoice":
        handler.send_json_nostore(
            {"ok": True, "invoice": billing.invoice_view(me, _i(one("id")))})
    elif tail.startswith("admin/billing/"):
        if not me.get("admin"):
            handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
            return
        what = tail[len("admin/billing/"):]
        if what == "state":
            handler.send_json_nostore({"ok": True, "billing": billing.admin_state()})
        elif what == "receipt-image":
            blob, mime = billing.receipt_file(_i(one("id")))
            if not blob:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
            else:
                _send_bytes(handler, blob, mime or "application/octet-stream",
                            "private, no-store")
        else:
            handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
    else:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)


def _route_billing_post(handler, tail, body, me):
    """The buyer's writes. Deliberately above the write gate: an EXPIRED shop
    is exactly the shop that needs to be able to pay."""
    try:
        billing = _billing_gate(me)
    except _BillingOff:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
        return
    what = tail[len("billing/"):]
    if what == "invoice":
        out = {"invoice": billing.create_invoice(me, body)}
    elif what == "cancel":
        out = {"invoice": billing.cancel_invoice(me, _i(body.get("id")))}
    elif what == "credit-activate":
        out = {"invoice": billing.activate_with_credit(me, body)}
    else:
        handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
        return
    # The purchase may have changed the plan itself, so the session is read
    # again and the whole state comes back with the answer.
    handler.send_json_nostore(dict(out, ok=True, billing=billing.client_state(me)))


def _route_admin_billing_post(what, body, me):
    try:
        billing = _billing_gate(me)
    except _BillingOff:
        return None
    actor = "admin:%s" % (me.get("actor_id") or 0)
    if what == "prices":
        billing.set_prices(body)
    elif what == "card":
        billing.set_card(body)
    elif what == "receipt":
        billing.decide_receipt(_i(body.get("id")), _s(body.get("action"), 12), actor)
    elif what == "revoke":
        billing.revoke_invoice(_i(body.get("id")), actor, _s(body.get("reason"), 200))
    elif what == "credit":
        billing.admin_adjust_credit(_i(body.get("user")), body, actor)
    elif what == "offer-broadcast":
        billing.offer_broadcast(body, actor)
    else:
        return None
    return {"billing": billing.admin_state()}


#: The largest receipt photo the upload route reads, plus room for nothing.
BILLING_UPLOAD_MAX = 10 * 1024 * 1024


def billing_receipt_upload(handler, query, authorized=None):
    """`POST /api/gold/billing/receipt?invoice=N` with the raw image as body.

    Raw bytes, not JSON: a ten-megabyte photo is fourteen as base64, and the
    host's JSON reader refuses anything over 256KB on this path. Called by
    both doors (app.py and ayar_web.py) BEFORE their JSON readers."""
    try:
        if not csrf_ok(handler):
            handler.send_json_nostore({"ok": False, "error": "درخواست نامعتبر است."}, 403)
            return
        me = whoami(handler, authorized)
        if me is None:
            handler.send_json_nostore({"ok": False, "error": "unauthorized"}, 401)
            return
        try:
            billing = _billing_gate(me)
        except _BillingOff:
            handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
            return
        length = int(handler.headers.get("Content-Length") or "-1")
        if length < 0:
            raise GoldError("اندازهٔ عکس معلوم نیست.")
        if length > BILLING_UPLOAD_MAX:
            raise GoldError("عکس رسید باید کمتر از ۱۰ مگابایت باشد.")
        blob = handler.rfile.read(length) if length else b""
        if len(blob) < length:
            raise GoldError("بارگذاری عکس ناتمام ماند؛ دوباره بفرست.")
        invoice_id = _i((query.get("invoice") or [0])[0])
        out = billing.upload_receipt(me, invoice_id, blob)
        handler.send_json_nostore({"ok": True, "invoice": out,
                                   "billing": billing.client_state(me)})
    except GoldError as e:
        handler.send_json_nostore({"ok": False, "error": str(e)}, 400)
    except sqlite3.Error:
        handler.send_json_nostore({"ok": False, "error": "خطای پایگاه داده."}, 500)


def _route_admin_post(handler, what, body, me):
    """Everything the admin can do TO an account rather than inside one."""
    if what == "user/create":
        return {"id": admin_create_user(body)}
    # The trial every self-service signup opens on. Not attached to any uid —
    # it is a fact about the door, not about a person — so it is answered
    # before the id is read.
    if what == "signup-days":
        return {"signup_days": set_signup_days(body.get("days"))}
    if what.startswith("billing/"):
        return _route_admin_billing_post(what[len("billing/"):], body, me)
    uid = _i(body.get("id"))
    if what == "user/active":
        set_user_active(uid, bool(body.get("active")))
    elif what == "user/delete":
        delete_user(uid)
        # Deleting the account you are standing INSIDE leaves the session
        # pointing at a ledger that no longer exists. `read_view_token` would
        # drop it on the next request anyway, but «anyway» is one whole
        # response spent describing a deleted person.
        if (me.get("viewing") or {}).get("id") == uid:
            me["viewing"] = None
            me["owner"] = ADMIN_OWNER
            return {"__clear_view": True}
    elif what == "user/update":
        admin_update_user(uid, body)
    elif what == "user/plan":
        # «نشان عیار پرو» brings the console onto the purchase rule: days are
        # added to what the account still has. Before that update is on, the
        # console keeps the from-today rule it always had.
        return set_user_plan(uid, body.get("plan"), body.get("days"),
                             body.get("until"),
                             stack=release_on("pro_badge", me))
    elif what == "user/password":
        admin_set_password(uid, body.get("password"))
    elif what == "user/wipe":
        # The ledger, not the account. «پاک کردن دفتر» and «حذف کاربر» are two
        # different sentences and the console must be able to say both.
        if uid == ADMIN_OWNER and not me.get("viewing"):
            raise GoldError("این دکمه برای دفتر کاربران است.")
        if not user_row(uid):
            raise GoldError("این حساب پیدا نشد.")
        wipe_all(uid)
    else:
        return None
    return {}


def _route_manage_post(handler, what, body, me):
    """The narrower cousin of `_route_admin_post`. Two writes, nothing more.

    Only account/active and account/password. Impersonation, plan edits,
    profile edits, deletion, wipe, account creation and signup-days are
    omitted on purpose - the manager role does not own those rights. A
    `None` return means «this route does not exist for you», which
    `route_post` translates into the same 404 a gold user gets for any
    `admin/...` they ask for.
    """
    uid = _i(body.get("id"))
    if what == "user/active":
        _manage_target_check(uid, me)
        set_user_active(uid, bool(body.get("active")))
    elif what == "user/password":
        _manage_target_check(uid, me)
        admin_set_password(uid, body.get("password"))
    else:
        return None
    return {}


def route_post(handler, path, body, authorized=None):
    if not path.startswith("/api/gold/"):
        return False
    tail = path[len("/api/gold/"):]
    body = body or {}
    try:
        _CSRF_EXEMPT = {"auth/login", "auth/signup", "auth/signup-code",
                        "auth/forgot", "auth/reset", "auth/me", "auth/csrf"}
        if tail not in _CSRF_EXEMPT and not csrf_ok(handler):
            handler.send_json_nostore(
                {"ok": False, "error": "درخواست نامعتبر است."}, 403)
            return True
        if tail in _PRE_SESSION:
            _route_auth_post(handler, tail, body, authorized)
            return True

        me = whoami(handler, authorized)
        if me is None:
            handler.send_json_nostore({"ok": False, "error": "unauthorized"}, 401)
            return True
        owner = me["owner"]
        # The LEDGER is `owner`; the PERSON is this. See `session_person`.
        owner_me = session_person(me)

        # Account management belongs to the admin alone. A gold user asking for
        # it is not an error worth explaining — it simply does not exist.
        if tail.startswith("admin/"):
            if not me["admin"]:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            what = tail[len("admin/"):]
            # Stepping into (or out of) somebody else's books changes WHO the
            # session is, so it has to answer with a cookie and with the state
            # of the ledger it just moved to — not the one it came from.
            if what == "view":
                uid = _i(body.get("id"))
                if uid and not user_row(uid):
                    raise GoldError("این حساب پیدا نشد.")
                token = make_view_token(uid) if uid else ""
                me = dict(me)
                if uid:
                    row = user_row(uid)
                    me["owner"] = uid
                    me["viewing"] = {"id": uid, "username": row["username"],
                                     "display": row["display"] or "",
                                     "plan": plan_state(row)}
                else:
                    me["owner"] = ADMIN_OWNER
                    me["viewing"] = None
                _send_json_with_cookie(
                    handler,
                    {"ok": True, "state": state(me["owner"], session=me)},
                    view=token, view_age=(6 * 3600 if uid else 0))
                return True
            extra = _route_admin_post(handler, what, body, me)
            if extra is None:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            if extra.pop("__clear_view", False):
                _send_json_with_cookie(
                    handler,
                    {"ok": True, "state": state(me["owner"], session=me),
                     **extra},
                    view="", view_age=0)
                return True
            handler.send_json_nostore(
                {"ok": True, "state": state(owner, session=me), **extra})
            return True

        # The narrower cousin of the admin route group, for manager sessions.
        # Same 404-the-route-doesn't-exist shape: a non-manager gets `not
        # found`, never `not authorised`, because a 403 confirms the URL is
        # the right one with the wrong key — the wrong address should look
        # like the wrong address. `manage` never has `admin` set, so this
        # branch is unreachable for admins themselves; their requests still
        # go through the admin block above.
        if tail.startswith("manage/"):
            if not me.get("manage"):
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            what = tail[len("manage/"):]
            extra = _route_manage_post(handler, what, body, me)
            if extra is None:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            # The manager keeps their own ledger view, so we rebuild the
            # session dict from scratch (whoami may have changed since the
            # request started — token bump on password reset, for instance).
            handler.send_json_nostore(
                {"ok": True,
                 "state": state(owner, session=dict(me, manage=True))})
            return True

        if tail == "auth/password":
            if me["admin"]:
                raise GoldError("رمز مدیر از این‌جا عوض نمی‌شود.")
            if account_security_on(me):
                change_password_verified(owner, body)
            else:
                change_password(owner, body)
            _send_json_with_cookie(handler, {"ok": True},
                                   token=make_token(owner))
            return True

        # «تغییر رمز با کد ایمیل»، «فراموشی» و «تغییر ایمیل» (account_security).
        # Only a shopkeeper in their own session; none of these exist while
        # the update is off, so the published build is not offered a door
        # its screen does not have.
        if tail in ("auth/code", "auth/password-forgot", "auth/email"):
            if me["admin"] or me.get("viewing") or not account_security_on(me):
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            if tail == "auth/code":
                handler.send_json_nostore({"ok": True, "code": request_account_code(
                    owner, body, ip=_client_ip(handler))})
            elif tail == "auth/password-forgot":
                change_password_verified(owner, body, forgot=True)
                _send_json_with_cookie(handler, {"ok": True}, token=make_token(owner))
            else:
                change_email_verified(owner, body)
                me = whoami(handler, authorized)
                handler.send_json_nostore(
                    {"ok": True, "state": state(owner, session=me), "session": me})
            return True

        # «تأیید ایمیل»: the card's two buttons. A shopkeeper in their own
        # session only, and above every lock — an expired plan must still be
        # able to prove its address.
        if tail in ("auth/verify-code", "auth/verify-email"):
            if me["admin"] or me.get("viewing"):
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            if tail == "auth/verify-code":
                code = request_account_code(owner, {"purpose": "verify"},
                                            ip=_client_ip(handler))
                # The card already shows the address in full; a masked copy
                # right under it would read as a different address.
                code["dest"] = me.get("email") or code["dest"]
                handler.send_json_nostore({"ok": True, "code": code})
            else:
                confirm_email_verify(owner, body)
                me = whoami(handler, authorized)
                handler.send_json_nostore(
                    {"ok": True, "state": state(owner, session=me), "session": me})
            return True

        # The contact gate's own door. Never blocked by the gate it opens —
        # that would be a locked room whose key is inside it.
        if tail == "auth/contact":
            if me["admin"]:
                raise GoldError("دفتر مدیر ایمیل و شماره نمی‌خواهد.")
            if account_security_on(me):
                set_contact_verified(owner, body)
            else:
                set_contact(owner, body)
            me = whoami(handler, authorized)
            handler.send_json_nostore(
                {"ok": True, "state": state(owner, session=me), "session": me})
            return True

        # ── «عیار AI» ────────────────────────────────────────────────────
        # Deliberately ABOVE `assert_writable`: nothing here writes a ledger
        # row. It reads, it asks a model, and the worst it stores is one
        # sentence in its own table — a plan state has no business gating a
        # question. `gate()` is the access rule that actually applies, and it
        # already refuses an expired account on its own terms.
        if tail.startswith("ai/"):
            import gold_ai
            gold_ai.gate(me)
            what = tail[len("ai/"):]
            if what == "brief":
                handler.send_json_nostore(
                    {"ok": True, "brief": gold_ai.brief(
                        owner, force=bool(body.get("force")))})
            elif what == "ask":
                handler.send_json_nostore(
                    {"ok": True, "answer": gold_ai.ask(
                        owner, body.get("question"), session=me)})
            elif what == "invoice":
                handler.send_json_nostore(
                    {"ok": True, "invoice": gold_ai.read_invoice(owner, body)})
            elif what == "voice":
                # The iPhone's half of the microphone button: Safari has no
                # usable speech recogniser inside an installed app, so the app
                # records and this turns the recording into text. It answers
                # with the SENTENCE ONLY — it never asks it. The question is
                # still the shopkeeper's to send.
                handler.send_json_nostore(
                    {"ok": True, **gold_ai.transcribe(owner, body)})
            elif what == "collect":
                handler.send_json_nostore(
                    {"ok": True, "collect": gold_ai.collect(
                        owner, body.get("ids"), _s(body.get("tone"), 20)
                        or "نرم")})
            elif what == "weekly":
                handler.send_json_nostore(
                    {"ok": True, "weekly": gold_ai.weekly(
                        owner, force=bool(body.get("force")))})
            elif what == "clear":
                gold_ai.chat_clear(owner)
                handler.send_json_nostore({"ok": True, "chat": []})
            else:
                handler.send_json_nostore({"ok": False, "error": "not found"},
                                          404)
            return True

        if tail == "notifications/read":
            nid = _i(body.get("id"))
            mark_notification_read(owner_me, nid)
            handler.send_json_nostore(
                {"ok": True,
                 "unread_count": unread_notification_count(owner_me)})
            return True

        if tail == "notifications/read-all":
            mark_all_notifications_read(owner_me)
            handler.send_json_nostore(
                {"ok": True,
                 "unread_count": unread_notification_count(owner_me)})
            return True

        # «فهمیدم» on a release note. The PERSON's, like a notification read,
        # and allowed on a locked account: it writes nothing into any book.
        if tail == "release/seen":
            handler.send_json_nostore(
                {"ok": True, "seen": mark_release_seen(owner_me, body.get("seq"))})
            return True

        if tail == "notifications/send":
            if not can_send_notifications(me):
                handler.send_json_nostore({"ok": False, "error": "دسترسی غیرمجاز"}, 403)
                return True
            res = send_notification(me, body)
            handler.send_json_nostore({"ok": True, "notification": res, "state": state(owner, session=me)})
            return True

        if tail == "notifications/archive":
            if not can_send_notifications(me):
                handler.send_json_nostore({"ok": False, "error": "دسترسی غیرمجاز"}, 403)
                return True
            nid = _i(body.get("id"))
            archive_notification(me, nid)
            handler.send_json_nostore({"ok": True, "admin_notifications": admin_notifications(me)})
            return True

        # ── «خرید عیار پرو» ─────────────────────────────────────────────
        # ABOVE `assert_writable`: paying is how a locked shop gets unlocked.
        if tail.startswith("billing/"):
            _route_billing_post(handler, tail, body, me)
            return True

        # ── support / feedback ticket ──────────────────────────────────────
        # Deliberately ABOVE `assert_writable`. A user whose plan has run out or
        # is having issues must be able to send support tickets and contact us.
        if tail == "ticket":
            res = send_ticket(owner_me, body, me, ip=_client_ip(handler),
                              user_agent=handler.headers.get("User-Agent") or "")
            handler.send_json_nostore({"ok": True, "ticket": res})
            return True
        # The conversation behind a ticket — above `assert_writable` for the
        # same reason: a locked shop is exactly the shop that needs support.
        if tail.startswith("support/"):
            _route_support_post(handler, tail, body, me)
            return True

        # ── the phone ──────────────────────────────────────────────────────
        # Deliberately ABOVE `assert_writable`. A demo that has run out still
        # gets its notifications and can still turn them off; silencing a
        # phone is not a write to a ledger, and a person locked out of their
        # own notification switches by a billing state is a support call.
        if tail == "push/subscribe":
            agent = ""
            try:
                agent = handler.headers.get("User-Agent") or ""
            except Exception:
                pass
            handler.send_json_nostore(
                {"ok": True, "push": save_push_subscription(owner_me, body,
                                                            agent)})
            return True

        if tail == "push/unsubscribe":
            handler.send_json_nostore(
                {"ok": True,
                 "push": delete_push_subscription(owner_me,
                                                  body.get("endpoint"))})
            return True

        if tail == "push/forget":
            handler.send_json_nostore(
                {"ok": True,
                 "push": forget_push_device(owner_me, _i(body.get("id")))})
            return True

        if tail == "push/prefs":
            set_push_prefs(owner_me, body)
            handler.send_json_nostore({"ok": True,
                                       "push": push_status(owner_me)})
            return True

        # «یک اعلان آزمایشی برای خودم». Only ever to the caller's own
        # devices — there is no recipient in the body to get wrong.
        if tail == "push/test":
            if not push_available():
                raise GoldError("این سرور فعلاً نمی‌تواند اعلان گوشی بفرستد.")
            rows = _push_rows_for([owner_me], respect_prefs=False)
            if not rows:
                raise GoldError("هنوز هیچ دستگاهی برای اعلان ثبت نشده است.")
            n = _push_enqueue(rows, _push_payload(
                "اعلان آزمایشی عیار",
                "اگر این را روی گوشی‌ات می‌بینی، اعلان‌ها درست کار می‌کنند.",
                kind="test"), urgency="high")
            handler.send_json_nostore({"ok": True, "devices": n})
            return True

        if tail == "notifications/reminder":
            if not can_send_notifications(me):
                handler.send_json_nostore(
                    {"ok": False, "error": "دسترسی غیرمجاز"}, 403)
                return True
            handler.send_json_nostore(
                {"ok": True, "reminder": set_reminder_config(me, body)})
            return True

        # Two buttons, two blast radii, and the difference is the whole
        # reason they are two routes: `test` reaches the admin's own phone,
        # `run` reaches every shop in the country.
        if tail in ("notifications/reminder/test",
                    "notifications/reminder/run"):
            if not can_send_notifications(me):
                handler.send_json_nostore(
                    {"ok": False, "error": "دسترسی غیرمجاز"}, 403)
                return True
            only = owner_me if tail.endswith("/test") else None
            out = run_daily_reminder(force=True, only=only)
            handler.send_json_nostore({"ok": True, "result": out,
                                       "reminder": reminder_config()})
            return True

        # «ورود اطلاعات از برنامهٔ قبلی». Kept out of _POST_ROUTES because
        # none of these answer with the whole state: the wizard polls
        # `import/status` about twice a second while a file is read, and
        # rebuilding a five-hundred-customer payload on every poll would cost
        # more than the import itself.
        #
        # It also sits ABOVE the write gate and takes that gate itself, for
        # three of its five routes. Watching the progress of a job and giving
        # up on one are not writes, and a trial that expires in the middle of
        # an import must not leave the shop staring at a frozen bar with no
        # way to cancel it.
        if tail.startswith("import/"):
            import gold_import
            what = tail[len("import/"):]
            if what in ("begin", "analyze", "commit"):
                assert_writable(me)
            try:
                if what == "begin":
                    out = gold_import.begin(owner, body.get("name"),
                                            body.get("size"))
                elif what == "analyze":
                    out = gold_import.start_analyze(owner, _s(body.get("id"), 40))
                elif what == "commit":
                    out = gold_import.start_commit(owner, _s(body.get("id"), 40),
                                                   body.get("options") or {})
                elif what == "status":
                    out = gold_import.job_status(owner, _s(body.get("id"), 40))
                elif what == "cancel":
                    out = gold_import.cancel(owner, _s(body.get("id"), 40))
                else:
                    handler.send_json_nostore(
                        {"ok": False, "error": "not found"}, 404)
                    return True
            except gold_import.ImportError_ as e:
                raise GoldError(str(e))
            # Only the finished import has changed anything worth re-reading.
            if what == "status" and (out or {}).get("stage") == "done":
                out = dict(out, state=state(owner, session=me))
            handler.send_json_nostore({"ok": True, **out})
            return True

        # Everything past this line WRITES, so everything past this line is
        # gated. Reads are deliberately never gated: a demo that expires must
        # still show the shop everything it typed, or «داده‌ها می‌ماند» is a
        # promise the app breaks on the screen where it matters.
        assert_writable(me)

        # ── «بازگردانی دفتر» (update `ledger_rewind`) ─────────────────────
        # The shop's OWN books only: never the admin, never an admin standing
        # inside somebody's ledger (Mohsen: «فقط صاحب مغازه»).
        if tail in ("rewind/preview", "rewind/apply"):
            import ayar_history
            person = _rewind_person(me)
            if person is None:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            if tail == "rewind/preview":
                handler.send_json_nostore({"ok": True, "preview": ayar_history.preview(person, body)})
            else:
                out = ayar_history.rewind(person, body)
                handler.send_json_nostore({"ok": True, "rewind": out,
                                           "state": state(owner, session=me)})
            return True

        if tail == "tag.pdf":
            import gold_tag
            try:
                blob, name = gold_tag.build(body, settings(owner).get("shop_name"),
                                            brand_logo(owner) or mark_png())
            except ValueError as e:
                raise GoldError(str(e))
            handler.send_response(200)
            handler.send_header("Content-Type", "application/pdf")
            handler.send_header("Content-Disposition", _attachment(name, inline=True))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(blob)))
            handler.end_headers()
            if handler.command != "HEAD": handler.wfile.write(blob)
            return True

        if tail.startswith("delete/"):
            fn = _DELETE_ROUTES.get(tail[len("delete/"):])
            if not fn:
                handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
                return True
            fn(owner, _i(body.get("id")))
            handler.send_json_nostore(
                {"ok": True, "state": state(owner, session=me)})
            return True

        fn = _POST_ROUTES.get(tail)
        if not fn:
            handler.send_json_nostore({"ok": False, "error": "not found"}, 404)
            return True
        extra = fn(owner, body) or {}
        # Every mutation answers with the whole new world. The dataset is a few
        # hundred rows; a round trip per screen is cheaper than the bugs that
        # come from a client patching its own copy.
        handler.send_json_nostore(
            {"ok": True, "state": state(owner, session=me), **extra})
    except GoldGate as e:
        # 403, and the reason as a CODE — the app has a whole screen for each
        # of these and a red line under a button for neither.
        handler.send_json_nostore(
            {"ok": False, "error": str(e), "gate": e.code}, 403)
    except GoldError as e:
        handler.send_json_nostore({"ok": False, "error": str(e)}, 400)
    except sqlite3.Error:
        handler.send_json_nostore(
            {"ok": False, "error": "خطای پایگاه داده."}, 500)
    return True
