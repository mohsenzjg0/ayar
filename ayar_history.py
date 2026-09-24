"""«بازگردانی دفتر» — a shop can take its own books back to 24 hours, 7 days or
30 days ago.

Mohsen, 2026-09-15, after a shopkeeper deleted something by mistake and asked
by ticket for «حسابم را به دیروز برگردانید»: every shop gets this in its own
settings, for itself and nobody else. «دیروز» means EXACTLY twenty-four hours
ago, «هفتهٔ قبل» exactly seven days, «ماه قبل» exactly thirty. Whatever the shop
added since is removed, whatever it deleted comes back, whatever it edited
returns to how it was. The account itself (password, email, plan, invoices,
notifications, tickets, AI chat) is not part of the books and never moves.

HOW, and why this shape:

  • Every published build bakes the ledger's schema fingerprint in, so nothing
    here may add a table, column or trigger to `data/gold-shop.sqlite` — a
    trigger-based change log would take ayardevelop.com down. The history
    lives in its own file, `data/ayar-history.sqlite`.
  • Every five minutes the main container looks at the ledger's files; if
    nothing moved, that is the whole cost (two `stat` calls). If something did,
    it reads the shop-owned rows once, compares each row's digest with a mirror
    of the last reading, and stores ONLY the rows that changed — each with how
    it looked before and after. A quiet shop costs nothing; a busy one costs a
    few kilobytes a day.
  • The state of one shop at moment T is therefore exact to the capture
    (≤ 5 minutes): take the mirror (= now, after a fresh capture) and undo
    every change recorded after T, newest first.
  • Before the history existed there are only whole-ledger backups. Those
    that are consistent and newer than the last DATA migration are registered
    as «seeds». When the exact moment asked for is older than the history, the
    shop is shown the nearest point BEFORE and the nearest point AFTER it, with
    their exact times, and chooses (Mohsen: «اون چیزی که هست رو بتونه انتخاب
    کنه»).
  • A rewind runs under the ledger's own process lock, on its own connection
    with foreign-key actions off (so no cascade can touch a row we did not name),
    and inside one transaction that is rolled back unless (a) this shop's rows
    now equal the target exactly and (b) every other shop's rows are byte-for-
    byte what they were. The rewind is then captured like any other change.

Never, anywhere in this file, is a raw `open()` done on a live SQLite file:
closing such a descriptor drops the process's POSIX locks on it
([[sqlite-posix-lock-drop]]). Seeds are copied with SQLite's backup API.
"""
import base64
import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

from ayar_lock import LedgerLock
import gold_shop
from gold_shop import GoldError, TEHRAN_TZ

#: The three choices, in seconds. Mohsen: exactly 24h, exactly 7 days, exactly
#: 30 days — not «the end of yesterday».
CHOICES = (("day", "دیروز", 86400), ("week", "هفتهٔ قبل", 7 * 86400),
           ("month", "ماه قبل", 30 * 86400))
CHOICE = {key: (label, seconds) for key, label, seconds in CHOICES}
CAPTURE_EVERY = 300
KEEP_DAYS = 32
#: How far from the exact target an «exact» request may drift between the
#: preview on screen and the tap on «بازگردانی».
EXACT_SLACK = 15 * 60

#: Every table a shop writes its books into, parents before children, with its
#: row key. Nothing about the ACCOUNT is here on purpose: gs_user, the plan,
#: push, notifications, tickets, OTPs, AI chat.
TABLES = (
    ("gs_customer", ("id",)),
    ("gs_bank", ("id",)),
    ("gs_cat", ("id",)),
    ("gs_folder", ("id",)),
    ("gs_item", ("id",)),
    ("gs_investment", ("id",)),
    ("gs_txn", ("id",)),
    ("gs_investment_settlement", ("id",)),
    ("gs_txn_gem", ("id",)),
    ("gs_cheque", ("id",)),
    ("gs_close", ("id",)),
    ("gs_melt", ("id",)),
    ("gs_balance", ("id",)),
    ("gs_rate", ("owner", "day")),
    ("gs_meta", ("owner", "key")),
    ("gs_brand", ("owner",)),
)
TABLE_KEYS = dict(TABLES)

#: How a change reads to a shopkeeper. A gem line is part of its document and
#: is never counted on its own; rates the market feed wrote are not «his».
TABLE_FA = {
    "gs_txn": "سند", "gs_customer": "طرف حساب", "gs_bank": "بانک یا صندوق",
    "gs_item": "جنس", "gs_cheque": "چک", "gs_investment": "قرارداد سرمایه‌گذار",
    "gs_investment_settlement": "تسویهٔ سرمایه‌گذار", "gs_melt": "ذوب",
    "gs_close": "بستن روز", "gs_balance": "بیلان", "gs_cat": "دسته‌بندی",
    "gs_folder": "پوشه", "gs_meta": "تنظیم مغازه", "gs_brand": "لوگو",
    "gs_rate": "نرخ روز",
}
NAMED = {"gs_customer", "gs_bank", "gs_item", "gs_cat", "gs_folder"}
ONLINE_RATE_SOURCES = ("tgju", "chartix")
#: `save_rate` mirrors the day's rate into these settings on every save, the
#: market feed's included. Restored like everything else, never COUNTED: on the
#: live fake account they made a quiet ledger read «۴ تنظیم مغازه به حالت قبل».
RATE_META_KEYS = ("gram18", "mesghal", "silver_gram")

_LOCAL = threading.local()


def _base():
    return os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))


def db_path():
    return os.path.join(_base(), "data", "ayar-history.sqlite")


def seeds_dir():
    return os.path.join(_base(), "data", "ayar-history", "seeds")


_LOCK = LedgerLock(lambda: db_path() + ".process-lock")
_SCHEMA_READY = {}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hx_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL);

/* The mirror: every shop-owned ledger row as the last capture saw it. */
CREATE TABLE IF NOT EXISTS hx_row (
    tbl TEXT NOT NULL,
    rkey TEXT NOT NULL,
    owner INTEGER NOT NULL,
    digest TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (tbl, rkey));
CREATE INDEX IF NOT EXISTS ix_hx_row_owner ON hx_row(owner);

/* The column list a stored row's values are in, by a short id. */
CREATE TABLE IF NOT EXISTS hx_cols (
    sig TEXT PRIMARY KEY,
    tbl TEXT NOT NULL,
    cols TEXT NOT NULL);

/* Every change a capture saw. `before` is the whole row as it was (packed);
   an insert has none. `after` is not kept: an undo never reads it. */
CREATE TABLE IF NOT EXISTS hx_change (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner INTEGER NOT NULL,
    ts REAL NOT NULL,
    tbl TEXT NOT NULL,
    rkey TEXT NOT NULL,
    op TEXT NOT NULL,
    before TEXT,
    after TEXT,
    source TEXT NOT NULL DEFAULT 'capture');
CREATE INDEX IF NOT EXISTS ix_hx_change_owner ON hx_change(owner, ts);
CREATE INDEX IF NOT EXISTS ix_hx_change_ts ON hx_change(ts);

/* From when the chain is complete for one shop. */
CREATE TABLE IF NOT EXISTS hx_owner (
    owner INTEGER PRIMARY KEY,
    since REAL NOT NULL,
    last_change REAL NOT NULL DEFAULT 0);

/* Whole-ledger snapshots from before the chain existed. */
CREATE TABLE IF NOT EXISTS hx_seed (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL UNIQUE,
    file TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    added_ts REAL NOT NULL);

/* Every rewind a shop performed, and whether Mohsen has been told. */
CREATE TABLE IF NOT EXISTS hx_rewind (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner INTEGER NOT NULL,
    ts REAL NOT NULL,
    target_ts REAL NOT NULL,
    choice TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    tg TEXT NOT NULL DEFAULT 'pending');
CREATE INDEX IF NOT EXISTS ix_hx_rewind_tg ON hx_rewind(tg);
"""


def db():
    path = db_path()
    conn = getattr(_LOCAL, "conn", None)
    if conn is not None and getattr(_LOCAL, "path", None) == path:
        return conn
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=60000")
    if not _SCHEMA_READY.get(path):
        with _LOCK:
            conn.executescript(_SCHEMA)
            conn.commit()
        _SCHEMA_READY[path] = True
    _LOCAL.conn, _LOCAL.path = conn, path
    return conn


def _meta(key, default=None):
    row = db().execute("SELECT value FROM hx_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def fa_digits(value):
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def moment_fa(ts):
    """«۲۴ شهریور ۱۴۰۵، ساعت ۲۰:۰۵» in Tehran."""
    moment = datetime.fromtimestamp(float(ts), TEHRAN_TZ)
    jy, jm, jd = gold_shop._g2j(moment.year, moment.month, moment.day)
    months = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
              "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
    return "%s %s %s، ساعت %s" % (fa_digits(jd), months[jm - 1], fa_digits(jy),
                                  fa_digits(moment.strftime("%H:%M")))


# ── rows as data ────────────────────────────────────────────────────────────
#
# Measured on a 40,000-row ledger, the first cut (a JSON dict per row, a SHA-1
# over it, every row held in memory, before AND after stored per change) took
# 8.3 seconds and 157MB per capture and grew a 172MB history file. Mohsen:
# «بسیار کم مصرف پیاده شود». So:
#   • a row's digest is BLAKE2b over repr() of the raw tuple: C-speed, stable
#     across processes (repr does not depend on the hash seed), no dict built;
#   • the scan keeps only key → (owner, digest, rowid); the few rows that
#     actually changed are read again by rowid inside the same read snapshot;
#   • a stored row is a JSON ARRAY of values tagged with the id of its column
#     list, not a dict that repeats fifty column names;
#   • a change keeps only its before-image — the one side an undo reads;
#   • the scan is a WAL read snapshot that blocks no writer; the ledger's lock
#     is only taken by a rewind, which is a person pressing a button.


def _encode(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__b64": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _decode(value):
    if isinstance(value, dict) and "__b64" in value:
        return base64.b64decode(value["__b64"])
    return value


def _row_dict(cols, row):
    return {c: _encode(v) for c, v in zip(cols, row)}


def _dumps(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest_values(values):
    return hashlib.blake2b(repr(tuple(values)).encode("utf-8", "surrogatepass"),
                           digest_size=10).hexdigest()


_COLS = {}


def _cols_sig(tbl, cols):
    sig = hashlib.blake2b(("%s:%s" % (tbl, ",".join(cols))).encode(), digest_size=6).hexdigest()
    _COLS.setdefault(sig, list(cols))
    return sig


def _cols_for(sig):
    cols = _COLS.get(sig)
    if cols is None:
        row = db().execute("SELECT cols FROM hx_cols WHERE sig=?", (sig,)).fetchone()
        if row is None:
            raise GoldError("history row with an unknown shape")
        cols = _COLS[sig] = json.loads(row["cols"])
    return cols


def _pack(sig, values):
    return json.dumps([sig] + [_encode(v) for v in values], ensure_ascii=False,
                      separators=(",", ":"))


def _unpack(text):
    arr = json.loads(text)
    return dict(zip(_cols_for(arr[0]), arr[1:]))


def _rkey(tbl, data):
    return "|".join(str(data.get(k)) for k in TABLE_KEYS[tbl])


def _columns(conn, tbl):
    return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % tbl)]


def _raw_cursor(conn):
    cur = conn.cursor()
    cur.row_factory = None
    return cur


def _scan(conn, owner):
    """{(tbl, rkey): (owner, data)} for ONE shop — small, so dicts are fine.

    One read transaction, so every table describes the same moment."""
    opened = not conn.in_transaction
    if opened:
        conn.execute("BEGIN")
    try:
        out = {}
        for tbl, _key in TABLES:
            cols = _columns(conn, tbl)
            if not cols or "owner" not in cols:
                continue
            for row in _raw_cursor(conn).execute(
                    "SELECT * FROM %s WHERE owner = ?" % tbl, (int(owner),)):
                data = _row_dict(cols, row)
                out[(tbl, _rkey(tbl, data))] = (int(owner), data)
        return out
    finally:
        if opened:
            conn.commit()


def _digest_scan(conn):
    """{(tbl, rkey): (owner, digest, rowid)} for every shop-owned row, and the
    column list of each table. No row is kept, only its fingerprint."""
    live, shape = {}, {}
    for tbl, keys in TABLES:
        cols = _columns(conn, tbl)
        if not cols or "owner" not in cols:
            continue
        shape[tbl] = cols
        oi = cols.index("owner") + 1
        ki = [cols.index(k) + 1 for k in keys]
        single = ki[0] if len(ki) == 1 else None
        # repr() of the raw tuple is the cheapest stable fingerprint measured
        # here: SQLite-side quote()||… concatenation was 40% SLOWER.
        for row in _raw_cursor(conn).execute("SELECT rowid, * FROM %s WHERE owner > 0" % tbl):
            rkey = str(row[single]) if single is not None else "|".join(str(row[i]) for i in ki)
            live[(tbl, rkey)] = (row[oi], _digest_values(row[1:]), row[0])
    return live, shape


def _others_digest(conn, owner):
    """One digest over every ledger row that does NOT belong to `owner`,
    admin's own books included. A rewind must leave this unchanged."""
    h = hashlib.blake2b(digest_size=20)
    for tbl, keys in TABLES:
        order = ", ".join(keys)
        for row in _raw_cursor(conn).execute(
                "SELECT * FROM %s WHERE owner <> ? ORDER BY %s" % (tbl, order), (int(owner),)):
            h.update(tbl.encode())
            h.update(repr(row).encode("utf-8", "surrogatepass"))
    return h.hexdigest()


def _same_on_common(a, b):
    common = set(a) & set(b)
    return all(a[k] == b[k] for k in common)


# ── capture ─────────────────────────────────────────────────────────────────


def _ledger_signature():
    base = gold_shop._db_path()
    sig = []
    for suffix in ("", "-wal"):
        try:
            st = os.stat(base + suffix)
            sig.append("%d:%d" % (st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append("-")
    return "|".join(sig)


_LAST_SIG = {"sig": None}


def capture(now=None, source="capture", force=False):
    """Record whatever changed in any shop's books since the last capture.

    The ledger is read in a WAL snapshot WITHOUT its lock, so no shop ever
    waits on this. The history is written under this file's lock, and only if
    nobody else (a rewind, another container) captured in between — then the
    reading is stale and the next tick simply looks again. Returns the number
    of changed rows."""
    sig = _ledger_signature()
    if not force and sig == _LAST_SIG["sig"]:
        return 0
    now = now or time.time()
    gen = _meta("gen", "0")
    conn = gold_shop.db()
    opened = not conn.in_transaction
    if opened:
        conn.execute("BEGIN")
    try:
        live, shape = _digest_scan(conn)
        with _LOCK:
            if _meta("gen", "0") != gen:
                return 0
            changed = _write_capture(conn, live, shape, now, source)
    finally:
        if opened:
            conn.commit()
    # The signature seen BEFORE the scan: whatever was written during it is
    # a different signature, and is picked up on the next tick.
    _LAST_SIG["sig"] = sig
    return changed


def _capture_locked(now, source):
    """The same, for a caller that already holds the ledger lock AND this
    file's lock (preview, rewind): nothing can move underneath it."""
    conn = gold_shop.db()
    opened = not conn.in_transaction
    if opened:
        conn.execute("BEGIN")
    try:
        live, shape = _digest_scan(conn)
        changed = _write_capture(conn, live, shape, now, source)
    finally:
        if opened:
            conn.commit()
    _LAST_SIG["sig"] = None
    return changed


def _write_capture(conn, live, shape, now, source):
    h = db()
    baseline = _meta("baseline_ts")
    mirror = {(r[0], r[1]): (r[2], r[3]) for r in
              _raw_cursor(h).execute("SELECT tbl, rkey, owner, digest FROM hx_row")}
    sigs = {tbl: _cols_sig(tbl, cols) for tbl, cols in shape.items()}
    fetch = {tbl: "SELECT * FROM %s WHERE rowid=?" % tbl for tbl in shape}
    touched = set()
    count = 0
    h.execute("BEGIN IMMEDIATE")
    try:
        for tbl, cols in shape.items():
            h.execute("INSERT OR IGNORE INTO hx_cols(sig, tbl, cols) VALUES(?,?,?)",
                      (sigs[tbl], tbl, json.dumps(cols)))
        for key, (owner, digest, rowid) in live.items():
            known = mirror.get(key)
            if known is not None and known[1] == digest:
                continue
            tbl, rkey = key
            values = _raw_cursor(conn).execute(fetch[tbl], (rowid,)).fetchone()
            if values is None:
                continue
            packed = _pack(sigs[tbl], values)
            if known is None:
                h.execute("INSERT OR REPLACE INTO hx_row(tbl, rkey, owner, digest, data) "
                          "VALUES(?,?,?,?,?)", (tbl, rkey, owner, digest, packed))
                if baseline is not None:
                    h.execute("INSERT INTO hx_change(owner, ts, tbl, rkey, op, source) "
                              "VALUES(?,?,?,?, 'insert', ?)", (owner, now, tbl, rkey, source))
                    touched.add(owner)
                    count += 1
                continue
            old_text = h.execute("SELECT data FROM hx_row WHERE tbl=? AND rkey=?", key).fetchone()[0]
            h.execute("UPDATE hx_row SET owner=?, digest=?, data=? WHERE tbl=? AND rkey=?",
                      (owner, digest, packed, tbl, rkey))
            old = _unpack(old_text)
            new = _row_dict(shape[tbl], values)
            if set(old) != set(new) and _same_on_common(old, new):
                # A column was added to the table: every row «changed» and
                # none of them did. The mirror learns the new shape silently.
                continue
            if baseline is not None:
                h.execute("INSERT INTO hx_change(owner, ts, tbl, rkey, op, before, source) "
                          "VALUES(?,?,?,?, 'update', ?, ?)", (owner, now, tbl, rkey, old_text, source))
                touched.add(owner)
                count += 1
        for key, (owner, _digest) in mirror.items():
            if key in live:
                continue
            old_text = h.execute("SELECT data FROM hx_row WHERE tbl=? AND rkey=?", key).fetchone()[0]
            h.execute("DELETE FROM hx_row WHERE tbl=? AND rkey=?", key)
            if baseline is not None:
                h.execute("INSERT INTO hx_change(owner, ts, tbl, rkey, op, before, source) "
                          "VALUES(?,?,?,?, 'delete', ?, ?)", (owner, now, key[0], key[1], old_text, source))
                touched.add(owner)
                count += 1
        if baseline is None:
            h.execute("INSERT OR REPLACE INTO hx_meta(key, value) VALUES('baseline_ts', ?)", (repr(now),))
            for owner in {v[0] for v in live.values()}:
                h.execute("INSERT OR IGNORE INTO hx_owner(owner, since) VALUES(?, ?)", (owner, now))
            baseline = repr(now)
        for owner in touched:
            h.execute("INSERT INTO hx_owner(owner, since, last_change) VALUES(?, ?, ?) "
                      "ON CONFLICT(owner) DO UPDATE SET last_change=excluded.last_change",
                      (owner, float(baseline), now))
        h.execute("INSERT INTO hx_meta(key, value) VALUES('gen', '1') ON CONFLICT(key) DO UPDATE "
                  "SET value=CAST(CAST(value AS INTEGER) + 1 AS TEXT)")
        h.execute("INSERT OR REPLACE INTO hx_meta(key, value) VALUES('last_capture_ts', ?)",
                  (repr(now),))
        h.commit()
    except BaseException:
        h.rollback()
        raise
    if count > 500 or len(mirror) == 0:
        # A baseline or a big rewind wrote megabytes into the WAL; give the
        # disk back now rather than whenever the next checkpoint happens.
        with contextlib.suppress(sqlite3.Error):
            h.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return count


# ── points in time ──────────────────────────────────────────────────────────


def _migration_floor():
    """No point from before the newest DATA migration may ever be restored:
    a row in its pre-migration shape is read as something else by today's code
    ([[gold-migration-publish-gate]])."""
    floor = 0.0
    try:
        conn = gold_shop.db()
        with gold_shop._DB_LOCK:
            rows = conn.execute("SELECT value FROM gs_meta WHERE owner=-1 AND key LIKE "
                                "'migration:%'").fetchall()
        for row in rows:
            try:
                record = json.loads(row["value"])
                counts = [record[k] for k in ("items", "txns", "ambiguous_items",
                                              "ambiguous_txns", "rows") if k in record]
                if counts and not any(int(c or 0) for c in counts):
                    # A migration that moved no row changed no row's shape:
                    # everything before it still reads the same way. (A new
                    # ledger records one at its first boot.)
                    continue
                floor = max(floor, _epoch(record.get("applied_at")))
            except Exception:
                continue
    except Exception:
        pass
    return floor


def _epoch(stamp):
    when = datetime.fromisoformat(str(stamp))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def _account_created(owner):
    row = gold_shop.user_row(int(owner))
    if row is None:
        raise GoldError("این حساب پیدا نشد.")
    try:
        return _epoch(row["created_at"])
    except Exception:
        return 0.0


def _chain_since(owner):
    row = db().execute("SELECT since FROM hx_owner WHERE owner=?", (int(owner),)).fetchone()
    if row is not None:
        return float(row["since"])
    baseline = _meta("baseline_ts")
    return float(baseline) if baseline is not None else None


def seeds(floor=0.0):
    out = []
    for row in db().execute("SELECT * FROM hx_seed ORDER BY ts"):
        if row["ts"] < floor:
            continue
        if os.path.exists(os.path.join(seeds_dir(), row["file"])):
            out.append(row)
    return out


def points(owner, target, now=None):
    """Where a shop can go when it asks for `target`.

    [{"kind": "exact"|"chain"|"seed", "ts", "seed_id"?}] — ONE exact point
    when the history covers the moment, otherwise the nearest point before and
    the nearest point after it (either may be missing)."""
    now = now or time.time()
    created = _account_created(owner)
    if target < created:
        # Before the account existed its books were empty; «going back» there
        # is deleting everything, which is not what anybody means by it.
        return {"exact": None, "before": None, "after": None, "reason": "created"}
    floor = max(_migration_floor(), created)
    since = _chain_since(owner)
    if since is not None and target >= since and target >= floor:
        return {"exact": {"kind": "exact", "ts": target}, "before": None, "after": None}
    candidates = [{"kind": "seed", "ts": s["ts"], "seed_id": s["id"]} for s in seeds(floor)]
    if since is not None and floor <= since <= now:
        candidates.append({"kind": "chain", "ts": since})
    before = [c for c in candidates if c["ts"] <= target]
    after = [c for c in candidates if c["ts"] > target]
    return {"exact": None,
            "before": max(before, key=lambda c: c["ts"]) if before else None,
            "after": min(after, key=lambda c: c["ts"]) if after else None,
            "reason": "" if (before or after) else "none"}


def _state_from_chain(owner, ts):
    """This shop's rows as they were at `ts`: the mirror, with every later
    change undone newest first. The caller has just captured."""
    h = db()
    rows = {(r["tbl"], r["rkey"]): _unpack(r["data"])
            for r in h.execute("SELECT tbl, rkey, data FROM hx_row WHERE owner=?", (int(owner),))}
    for change in h.execute(
            "SELECT tbl, rkey, op, before FROM hx_change WHERE owner=? AND ts > ? "
            "ORDER BY id DESC", (int(owner), float(ts))):
        key = (change["tbl"], change["rkey"])
        if change["op"] == "insert":
            rows.pop(key, None)
        elif change["before"] is not None:
            rows[key] = _unpack(change["before"])
    return rows


def _state_from_seed(owner, seed_id):
    row = db().execute("SELECT * FROM hx_seed WHERE id=?", (int(seed_id),)).fetchone()
    if row is None:
        raise GoldError("این نسخه دیگر در دسترس نیست.")
    path = os.path.join(seeds_dir(), row["file"])
    if not os.path.exists(path):
        raise GoldError("این نسخه دیگر در دسترس نیست.")
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=30)
    try:
        return {key: data for key, (_owner, data) in _scan(conn, owner).items()}
    finally:
        conn.close()


def _target_state(owner, point):
    if point["kind"] in ("exact", "chain"):
        return _state_from_chain(owner, point["ts"])
    return _state_from_seed(owner, point["seed_id"])


def _current_state(owner):
    return {key: data for key, (_o, data) in _scan(gold_shop.db(), owner).items()}


def plan(current, target):
    """(restore, remove, revert) — rows that come back, go away, change back."""
    restore = [k for k in target if k not in current]
    remove = [k for k in current if k not in target]
    revert = [k for k in target if k in current
              and not _same_on_common(current[k], target[k])]
    return restore, remove, revert


def _counts_for(keys, rows, tbl_filter=None):
    counts, names = {}, {}
    for tbl, rkey in keys:
        data = rows.get((tbl, rkey)) or {}
        if tbl == "gs_txn_gem":
            continue
        if tbl == "gs_rate" and data.get("source") in ONLINE_RATE_SOURCES:
            continue
        if tbl == "gs_meta" and data.get("key") in RATE_META_KEYS:
            continue
        counts[tbl] = counts.get(tbl, 0) + 1
        if tbl in NAMED and data.get("name"):
            names.setdefault(tbl, [])
            if len(names[tbl]) < 3:
                names[tbl].append(str(data["name"])[:40])
    return counts, names


def summarize(current, target):
    restore, remove, revert = plan(current, target)
    both = dict(current)
    both.update(target)
    groups = []
    for kind, keys, source in (("restore", restore, target), ("remove", remove, current),
                               ("revert", revert, target)):
        counts, names = _counts_for(keys, source)
        items = []
        for tbl, _k in TABLES:
            if counts.get(tbl):
                items.append({"table": tbl, "label": TABLE_FA.get(tbl, tbl),
                              "count": counts[tbl], "names": names.get(tbl, [])})
        groups.append({"kind": kind, "items": items,
                       "total": sum(i["count"] for i in items)})
    meaningful = any(g["total"] for g in groups)
    return {"groups": groups, "meaningful": meaningful,
            "rows": {"restore": len(restore), "remove": len(remove), "revert": len(revert)}}


# ── what the shop sees ──────────────────────────────────────────────────────


def _point_public(point, target):
    if point is None:
        return None
    out = {"kind": point["kind"], "ts": point["ts"], "at_fa": moment_fa(point["ts"]),
           "drift": int(point["ts"] - target)}
    if point.get("seed_id"):
        out["seed_id"] = point["seed_id"]
    return out


def options(owner, now=None):
    """The three choices, each already resolved to what can actually be done."""
    now = now or time.time()
    capture(now)
    out = []
    for key, label, seconds in CHOICES:
        target = now - seconds
        found = points(owner, target, now)
        out.append({
            "choice": key, "label": label, "target_ts": target,
            "target_fa": moment_fa(target),
            "exact": _point_public(found["exact"], target),
            "before": _point_public(found.get("before"), target),
            "after": _point_public(found.get("after"), target),
            "reason": found.get("reason", ""),
        })
    return {"now": now, "options": out}


def _resolve(owner, body, now):
    choice = str((body or {}).get("choice") or "")
    if choice not in CHOICE:
        raise GoldError("یکی از سه گزینه را انتخاب کن.")
    kind = str((body or {}).get("kind") or "exact")
    try:
        ts = float((body or {}).get("ts"))
    except (TypeError, ValueError):
        raise GoldError("زمان بازگردانی معلوم نیست.")
    target = now - CHOICE[choice][1]
    found = points(owner, target, now)
    if kind == "exact":
        if found["exact"] is None:
            raise GoldError("برای این زمان نسخهٔ دقیق نداریم؛ یکی از نزدیک‌ترین نسخه‌ها را انتخاب کن.")
        if abs(ts - target) > EXACT_SLACK:
            raise GoldError("زمان تغییر کرده؛ صفحه را دوباره باز کن.")
        since = _chain_since(owner)
        return {"kind": "exact", "ts": max(ts, since or ts)}, choice
    allowed = [p for p in (found.get("before"), found.get("after")) if p]
    for p in allowed:
        if p["kind"] == kind and abs(p["ts"] - ts) < 1 and (
                kind != "seed" or int(p["seed_id"]) == int((body or {}).get("seed_id") or 0)):
            return p, choice
    raise GoldError("این نسخه دیگر در دسترس نیست؛ صفحه را دوباره باز کن.")


def preview(owner, body, now=None):
    now = now or time.time()
    point, choice = _resolve(owner, body, now)
    with gold_shop._DB_LOCK:
        with _LOCK:
            _capture_locked(now, "capture")
            current = _current_state(owner)
            target = _target_state(owner, point)
    out = summarize(current, target)
    out.update(choice=choice, point=_point_public(point, now - CHOICE[choice][1]))
    return out


def rewind(owner, body, now=None):
    """Take this shop's books to the chosen point. One transaction, verified."""
    now = now or time.time()
    point, choice = _resolve(owner, body, now)
    with gold_shop._DB_LOCK:
        with _LOCK:
            _capture_locked(now, "capture")
            current = _current_state(owner)
            target = _target_state(owner, point)
            summary = summarize(current, target)
            if not summary["meaningful"]:
                raise GoldError("از آن زمان تا الان تغییری در دفترت ثبت نشده؛ چیزی برای برگرداندن نیست.")
            _apply(owner, current, target)
            # Never stamped earlier than the request: the chain orders «what
            # happened after T» by time, and a rewind happened after everything
            # it undid.
            _capture_locked(max(time.time(), now + 0.001), "rewind")
            h = db()
            h.execute("BEGIN IMMEDIATE")
            try:
                cur = h.execute(
                    "INSERT INTO hx_rewind(owner, ts, target_ts, choice, kind, summary) "
                    "VALUES(?,?,?,?,?,?)",
                    (int(owner), now, point["ts"], choice, point["kind"],
                     _dumps(summary)))
                h.commit()
                rid = cur.lastrowid
            except BaseException:
                h.rollback()
                raise
    _LAST_SIG["sig"] = None
    summary.update(id=rid, choice=choice, point=_point_public(point, now - CHOICE[choice][1]))
    return summary


class _VerifyFailed(Exception):
    pass


def _apply(owner, current, target):
    """Write `target` over this shop's rows. The caller holds the ledger lock."""
    owner = int(owner)
    conn = sqlite3.connect(gold_shop._db_path(), timeout=60)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            others = _others_digest(conn, owner)
            restore, remove, revert = plan(current, target)
            cols = {tbl: _columns(conn, tbl) for tbl, _k in TABLES}
            order = [tbl for tbl, _k in TABLES]
            for tbl in reversed(order):
                keys = TABLE_KEYS[tbl]
                for (t, rkey) in remove:
                    if t != tbl:
                        continue
                    data = current[(t, rkey)]
                    where = " AND ".join("%s=?" % k for k in keys)
                    conn.execute("DELETE FROM %s WHERE %s AND owner=?" % (tbl, where),
                                 [data[k] for k in keys] + [owner])
            for tbl in order:
                keys = TABLE_KEYS[tbl]
                live_cols = set(cols[tbl])
                for (t, rkey) in restore:
                    if t != tbl:
                        continue
                    data = target[(t, rkey)]
                    if int(data.get("owner", -1)) != owner:
                        raise _VerifyFailed("foreign row in target")
                    where = " AND ".join("%s=?" % k for k in keys)
                    clash = conn.execute("SELECT owner FROM %s WHERE %s" % (tbl, where),
                                         [data[k] for k in keys]).fetchone()
                    if clash is not None:
                        raise _VerifyFailed("key %s/%s is taken" % (tbl, rkey))
                    names = [c for c in data if c in live_cols]
                    conn.execute("INSERT INTO %s (%s) VALUES (%s)" % (
                        tbl, ", ".join(names), ", ".join("?" * len(names))),
                        [_decode(data[c]) for c in names])
                for (t, rkey) in revert:
                    if t != tbl:
                        continue
                    data = target[(t, rkey)]
                    names = [c for c in data if c in live_cols and c not in keys and c != "owner"]
                    if not names:
                        continue
                    where = " AND ".join("%s=?" % k for k in keys)
                    conn.execute("UPDATE %s SET %s WHERE %s AND owner=?" % (
                        tbl, ", ".join("%s=?" % c for c in names), where),
                        [_decode(data[c]) for c in names] + [data[k] for k in keys] + [owner])
            after = {key: data for key, (_o, data) in _scan(conn, owner).items()}
            if set(after) != set(target) or any(
                    not _same_on_common(after[k], target[k]) for k in target):
                raise _VerifyFailed("the shop's rows do not match the target")
            if _others_digest(conn, owner) != others:
                raise _VerifyFailed("another shop's rows moved")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    except _VerifyFailed as exc:
        raise GoldError("بازگردانی انجام نشد و هیچ چیزی تغییر نکرد (%s)." % exc)
    finally:
        conn.close()


# ── seeds ───────────────────────────────────────────────────────────────────


def add_seed(source_path, ts, label=""):
    """Register a consistent whole-ledger backup as a point before the chain.

    Copied with SQLite's backup API into our own folder, checked, and refused
    unless it has every table this module reads. Idempotent on `ts`."""
    ts = float(ts)
    if db().execute("SELECT 1 FROM hx_seed WHERE ts=?", (ts,)).fetchone():
        return False
    src = sqlite3.connect("file:%s?mode=ro" % source_path, uri=True, timeout=30)
    try:
        if src.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise GoldError("seed failed quick_check")
        names = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = [t for t, _k in TABLES if t not in names]
        if missing:
            raise GoldError("seed lacks tables: %s" % ",".join(missing))
        os.makedirs(seeds_dir(), exist_ok=True)
        name = "seed-%d.sqlite" % int(ts)
        dest_path = os.path.join(seeds_dir(), name)
        dst = sqlite3.connect(dest_path)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    with _LOCK:
        h = db()
        h.execute("INSERT OR IGNORE INTO hx_seed(ts, file, label, added_ts) VALUES(?,?,?,?)",
                  (ts, name, label, time.time()))
        h.commit()
    return True


# ── housekeeping, notices, the capture thread ───────────────────────────────


def housekeeping(now=None):
    now = now or time.time()
    cutoff = now - KEEP_DAYS * 86400
    with _LOCK:
        h = db()
        h.execute("BEGIN IMMEDIATE")
        try:
            gone = h.execute("DELETE FROM hx_change WHERE ts < ?", (cutoff,)).rowcount
            h.execute("UPDATE hx_owner SET since=? WHERE since < ?", (cutoff, cutoff))
            old = h.execute("SELECT id, file FROM hx_seed WHERE ts < ?", (cutoff,)).fetchall()
            for row in old:
                h.execute("DELETE FROM hx_seed WHERE id=?", (row["id"],))
            h.execute("DELETE FROM hx_rewind WHERE ts < ? AND tg<>'pending'", (now - 365 * 86400,))
            h.commit()
        except BaseException:
            h.rollback()
            raise
    for row in old:
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(seeds_dir(), row["file"]))
    return {"changes": gone, "seeds": len(old)}


def pending_notices(limit=5):
    return db().execute("SELECT * FROM hx_rewind WHERE tg='pending' ORDER BY id LIMIT ?",
                        (int(limit),)).fetchall()


def mark_notice(rid, state):
    with _LOCK:
        h = db()
        h.execute("UPDATE hx_rewind SET tg=? WHERE id=?", (state, int(rid)))
        h.commit()


def summary_line(summary):
    """«۲ سند و ۱ بانک برگشت؛ ۳ سند حذف شد» — one sentence for Mohsen."""
    words = {"restore": "برگشت", "remove": "حذف شد", "revert": "به حالت قبل برگشت"}
    parts = []
    for group in summary.get("groups", []):
        if not group.get("items"):
            continue
        items = "، ".join("%s %s" % (fa_digits(i["count"]), i["label"]) for i in group["items"])
        parts.append("%s %s" % (items, words.get(group["kind"], "")))
    return "؛ ".join(parts) or "تغییری در اسناد نبود"


_THREAD = {"t": None}


def start_capture():
    """The five-minute capture, in the main container only. Idle ledger → a
    stat call. AYAR_HISTORY_OFF=1 turns it off."""
    if os.environ.get("AYAR_HISTORY_OFF") == "1":
        return False
    if _THREAD["t"] is not None and _THREAD["t"].is_alive():
        return False

    def loop():
        time.sleep(60)
        last_hk = 0.0
        while True:
            try:
                capture()
                if time.time() - last_hk > 3600:
                    last_hk = time.time()
                    housekeeping()
            except Exception as exc:
                print("ayar history: capture failed: %s: %s"
                      % (type(exc).__name__, str(exc)[:200]), flush=True)
            time.sleep(CAPTURE_EVERY)

    _THREAD["t"] = threading.Thread(target=loop, name="ayar-history", daemon=True)
    _THREAD["t"].start()
    return True
