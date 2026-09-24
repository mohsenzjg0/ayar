"""«پشتیبانی عیار» — the conversation behind a ticket.

A ticket used to be a one-way letter: the shop wrote it, `gold_shop.send_ticket`
stored it in `gs_ticket` and mailed it to Mohsen, and there was no way to write
back (2026-09-15: «برای پاسخ به طرف مقابل ما نمی‌توانیم پاسخ ارسال کنیم»).
This module is the other half: every ticket becomes a THREAD, Mohsen answers
it from his bot, and the answer reaches the shop three ways at once — an email,
a push on the phone and a card in «عیار»'s own notification centre. The shop
can answer back from «تیکت‌های من», close the ticket, and attach a screenshot.

WHY its own database (`data/ayar-support.sqlite`), exactly like «خرید عیار پرو»:
every published customer build bakes the ledger's schema fingerprint in and
refuses to start when it changes, so a thread table added to
`data/gold-shop.sqlite` would take ayardevelop.com down on its next restart.
`gs_ticket` stays where it is and stays the record of the ORIGINAL letter —
the build customers run today still writes there and knows nothing about
threads — and `import_ledger_tickets` lifts every new row into a thread here,
from whichever process gets to it first (idempotent: the thread's id IS the
`gs_ticket` id).

Two processes use this file. The customer site (`ayar_web.py`) only ever
writes what a customer did; `ayar_support_worker`, in the main container
beside «عیار»'s own bot, does everything that needs the bot token or the mail
key: cards to the admins, and delivering their answers. Nothing here imports
the bot.
"""
import hashlib
import html
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone

from ayar_lock import LedgerLock
import gold_shop
from gold_shop import GoldError, _i, _s, TEHRAN_TZ

SENDER_NAME = "پشتیبانی عیار"
AUDIENCE_PREFIX = "support:ticket:"
STATUS_FA = {"open": "در انتظار پاسخ", "answered": "پاسخ داده شد",
             "closed": "بسته شد"}

#: Mohsen: a ticket he has answered and the shop has not written back on for
#: this long closes itself. Writing on a closed ticket opens it again.
AUTO_CLOSE_SECONDS = 48 * 3600
#: Screenshots are for the conversation, not an archive; the message stays.
FILE_KEEP_DAYS = 90
FILE_MAX_BYTES = 8 * 1024 * 1024
FILE_MIN_BYTES = 128
MSG_MAX_CHARS = 4000
#: A conversation is chattier than a first letter, so its ceilings are wider
#: than `gs_ticket`'s — but it still costs a bot message and a stored row, so
#: it has ceilings (see [[gold-housekeeping-and-ceilings]]).
REPLY_GAP_SECONDS = 3
REPLY_SAME_SECONDS = 120
REPLY_DAILY_MAX = 60
UPLOAD_DAILY_MAX = 15
#: On the very first import, a letter older than this is filed, not announced:
#: the bot should not wake Mohsen with a week-old backlog in one burst.
BOT_FRESH_DAYS = 3
#: A delivery that claimed a message and then died is retried after this.
DELIVERY_STALE_SECONDS = 600
PUBLIC_APP_URL = (os.environ.get("AYAR_PUBLIC_URL") or "https://ayardevelop.com/").rstrip("/") + "/"

_IMAGE_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
)

WAKE = threading.Event()


def _base():
    return os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(
        os.path.abspath(__file__))


def db_path():
    return os.path.join(_base(), "data", "ayar-support.sqlite")


def files_dir():
    return os.path.join(_base(), "data", "ayar-support", "files")


_LOCK = LedgerLock(lambda: db_path() + ".process-lock")
_TLS = threading.local()
_SCHEMA_READY = {}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sp_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL);

/* One row per ticket. `id` IS gs_ticket.id, so the ledger's letter and this
   thread can never disagree about which ticket is which. */
CREATE TABLE IF NOT EXISTS sp_ticket (
    id INTEGER PRIMARY KEY,
    owner INTEGER NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    contact TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    answered_ts REAL NOT NULL DEFAULT 0,
    last_customer_ts REAL NOT NULL DEFAULT 0,
    closed_ts REAL NOT NULL DEFAULT 0,
    closed_by TEXT NOT NULL DEFAULT '',
    customer_seen_ts REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_sp_ticket_owner ON sp_ticket(owner, updated_ts);
CREATE INDEX IF NOT EXISTS ix_sp_ticket_status ON sp_ticket(status, updated_ts);

/* side: customer | support | system.
   tg: does Mohsen's bot still owe him a card for this row (pending/sent/skip).
   delivery: does the SHOP still owe an answer its email/push/card
   ('' for rows that are not answers; pending → sending → done). */
CREATE TABLE IF NOT EXISTS sp_msg (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL,
    side TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    file TEXT NOT NULL DEFAULT '',
    file_mime TEXT NOT NULL DEFAULT '',
    file_bytes INTEGER NOT NULL DEFAULT 0,
    file_gone INTEGER NOT NULL DEFAULT 0,
    created_ts REAL NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    tg TEXT NOT NULL DEFAULT 'skip',
    tg_ts REAL NOT NULL DEFAULT 0,
    delivery TEXT NOT NULL DEFAULT '',
    delivery_ts REAL NOT NULL DEFAULT 0,
    delivery_json TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS ix_sp_msg_ticket ON sp_msg(ticket_id, id);
CREATE INDEX IF NOT EXISTS ix_sp_msg_tg ON sp_msg(tg, id);
CREATE INDEX IF NOT EXISTS ix_sp_msg_delivery ON sp_msg(delivery, id);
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
            conn.commit()
        _SCHEMA_READY[path] = True
    _TLS.conn, _TLS.path = conn, path
    return conn


class _Tx:
    """`with _tx() as c:` — the process lock, BEGIN IMMEDIATE, commit/rollback.

    Never taken while holding `gold_shop._DB_LOCK`, and that lock is never
    taken inside this one: the two files have two locks and one order."""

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


def _epoch(stamp, fallback):
    try:
        when = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return fallback
    if when.tzinfo is None:
        when = when.astimezone()
    return when.timestamp()


def fa_digits(value):
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def tehran_stamp(ts, with_date=True):
    """«۲۴ شهریور ۱۴۰۵، ۲۰:۲۹» — how a moment reads to a shopkeeper."""
    try:
        moment = datetime.fromtimestamp(float(ts), TEHRAN_TZ)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    clock = fa_digits(moment.strftime("%H:%M"))
    if not with_date:
        return clock
    jy, jm, jd = gold_shop._g2j(moment.year, moment.month, moment.day)
    months = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
              "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
    return "%s %s %s، %s" % (fa_digits(jd), months[jm - 1], fa_digits(jy), clock)


def _clean_text(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text).strip()
    if len(text) > MSG_MAX_CHARS:
        raise GoldError("پیام طولانی است؛ حداکثر %s نویسه."
                        % fa_digits(MSG_MAX_CHARS))
    return text


# ── from the ledger's letter to a thread ──────────────────────────────────


def import_ledger_tickets(now=None):
    """Lift every `gs_ticket` row not yet threaded into a thread. Idempotent.

    Read under the LEDGER's lock (its one shared connection is not safe to walk
    from two threads), written under THIS file's lock, never both at once."""
    now = now or time.time()
    conn = db()
    meta = conn.execute("SELECT value FROM sp_meta WHERE key='imported_max'").fetchone()
    first_run = meta is None
    after = int(meta["value"]) if meta else 0
    gconn = gold_shop.db()
    with gold_shop._DB_LOCK:
        rows = [dict(r) for r in gconn.execute(
            "SELECT id, owner, username, category, message, contact, created_at "
            "FROM gs_ticket WHERE id > ? ORDER BY id LIMIT 200", (after,))]
    if not rows:
        if first_run:
            with _tx() as c:
                c.execute("INSERT OR IGNORE INTO sp_meta(key,value) VALUES('imported_max','0')")
        return 0
    added = 0
    with _tx() as c:
        for r in rows:
            ts = _epoch(r["created_at"], now)
            fresh = not first_run or now - ts < BOT_FRESH_DAYS * 86400
            cur = c.execute(
                "INSERT OR IGNORE INTO sp_ticket(id, owner, username, category, contact, "
                "status, created_at, created_ts, updated_ts, last_customer_ts) "
                "VALUES(?,?,?,?,?,'open',?,?,?,?)",
                (r["id"], int(r["owner"]), r["username"] or "", r["category"] or "",
                 r["contact"] or "", r["created_at"] or "", ts, ts, ts))
            if cur.rowcount:
                c.execute("INSERT INTO sp_msg(ticket_id, side, body, created_ts, tg) "
                          "VALUES(?, 'customer', ?, ?, ?)",
                          (r["id"], r["message"] or "", ts,
                           "pending" if fresh else "skip"))
                added += 1
        c.execute(
            "INSERT INTO sp_meta(key,value) VALUES('imported_max', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(MAX(CAST(value AS INTEGER), "
            "CAST(excluded.value AS INTEGER)) AS TEXT)",
            (str(max(r["id"] for r in rows)),))
    if added:
        WAKE.set()
    return added


# ── what a shop may see ─────────────────────────────────────────────────────


def _snippet(text, size=110):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= size else text[:size - 1].rstrip() + "…"


def ticket_public(row, unread=0, last=None):
    return {
        "id": int(row["id"]),
        "category": row["category"],
        "status": row["status"],
        "status_fa": STATUS_FA.get(row["status"], row["status"]),
        "created_ts": row["created_ts"],
        "updated_ts": row["updated_ts"],
        "created_fa": tehran_stamp(row["created_ts"]),
        "updated_fa": tehran_stamp(row["updated_ts"]),
        "unread": int(unread or 0),
        "last": _snippet(last["body"]) if last is not None else "",
        "last_side": last["side"] if last is not None else "",
        "last_file": bool(last is not None and last["file"]),
    }


def msg_public(row):
    has_file = bool(row["file"])
    return {
        "id": int(row["id"]),
        "side": row["side"],
        "body": row["body"],
        "at": row["created_ts"],
        "at_fa": tehran_stamp(row["created_ts"]),
        "file": has_file and not row["file_gone"],
        "file_gone": bool(has_file and row["file_gone"]),
    }


def _ticket_for(owner, tid):
    row = db().execute("SELECT * FROM sp_ticket WHERE id=? AND owner=?",
                       (_i(tid), int(owner))).fetchone()
    if row is None:
        raise GoldError("این تیکت پیدا نشد.")
    return row


def _last_msg(conn, tid):
    return conn.execute(
        "SELECT side, body, file FROM sp_msg WHERE ticket_id=? AND side<>'system' "
        "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()


def _unread(conn, row):
    return conn.execute(
        "SELECT COUNT(*) FROM sp_msg WHERE ticket_id=? AND side='support' "
        "AND created_ts > ?", (row["id"], row["customer_seen_ts"])).fetchone()[0]


def customer_tickets(owner, limit=40):
    import_ledger_tickets()
    conn = db()
    out = []
    for row in conn.execute(
            "SELECT * FROM sp_ticket WHERE owner=? ORDER BY updated_ts DESC LIMIT ?",
            (int(owner), int(limit))).fetchall():
        out.append(ticket_public(row, _unread(conn, row), _last_msg(conn, row["id"])))
    return out


def unread_count(owner):
    """Answers the shop has not opened yet — one indexed query, safe for state()."""
    try:
        return int(db().execute(
            "SELECT COUNT(*) FROM sp_msg m JOIN sp_ticket t ON t.id=m.ticket_id "
            "WHERE t.owner=? AND m.side='support' AND m.created_ts > t.customer_seen_ts",
            (int(owner),)).fetchone()[0])
    except sqlite3.Error:
        return 0


def customer_thread(owner, tid, mark_seen=True, now=None):
    now = now or time.time()
    row = _ticket_for(owner, tid)
    conn = db()
    msgs = conn.execute("SELECT * FROM sp_msg WHERE ticket_id=? ORDER BY id",
                        (row["id"],)).fetchall()
    unread = _unread(conn, row)
    if mark_seen and unread:
        with _tx() as c:
            c.execute("UPDATE sp_ticket SET customer_seen_ts=? WHERE id=?",
                      (now, row["id"]))
        _mark_notifications_read(owner, row["id"])
        row = _ticket_for(owner, tid)
        unread = 0
    return {"ticket": ticket_public(row, unread, _last_msg(conn, row["id"])),
            "messages": [msg_public(m) for m in msgs]}


def _mark_notifications_read(owner, tid):
    """Opening the conversation IS reading the notice that pointed at it."""
    try:
        gconn = gold_shop.db()
        with gold_shop._DB_LOCK:
            gconn.execute(
                "UPDATE gs_notification_recipient SET read_at=? "
                "WHERE recipient_user_id=? AND read_at IS NULL AND notification_id IN "
                "(SELECT id FROM gs_notification WHERE audience=?)",
                (gold_shop.now_iso(), int(owner), AUDIENCE_PREFIX + str(int(tid))))
            gconn.commit()
    except Exception:
        pass


def _customer_allowance(conn, owner, text, now, upload=False):
    day_ago = now - 86400
    rows = conn.execute(
        "SELECT m.body, m.created_ts, m.file FROM sp_msg m JOIN sp_ticket t "
        "ON t.id=m.ticket_id WHERE t.owner=? AND m.side='customer' AND m.created_ts>=? "
        "ORDER BY m.created_ts DESC", (int(owner), day_ago)).fetchall()
    if len(rows) >= REPLY_DAILY_MAX:
        raise GoldError("امروز پیام زیادی فرستادی؛ فردا دوباره باز می‌شود.")
    if upload and sum(1 for r in rows if r["file"]) >= UPLOAD_DAILY_MAX:
        raise GoldError("سقف عکس‌های امروز پر شد؛ فردا دوباره می‌شود فرستاد.")
    if rows and now - rows[0]["created_ts"] < REPLY_GAP_SECONDS:
        raise GoldError("پیام قبلی همین الان رفت. چند لحظه صبر کن.")
    if text:
        for r in rows:
            if now - r["created_ts"] > REPLY_SAME_SECONDS:
                break
            if (r["body"] or "").strip() == text:
                raise GoldError("همین پیام همین الان رفت؛ رسیده است.")


def customer_reply(owner, tid, text, now=None):
    now = now or time.time()
    text = _clean_text(text)
    if not text:
        raise GoldError("متن پیام را بنویس.")
    row = _ticket_for(owner, tid)
    with _tx() as c:
        _customer_allowance(c, owner, text, now)
        c.execute("INSERT INTO sp_msg(ticket_id, side, body, created_ts, tg, actor) "
                  "VALUES(?, 'customer', ?, ?, 'pending', 'customer')",
                  (row["id"], text, now))
        _reopen_by_customer(c, row["id"], now)
    WAKE.set()
    return customer_thread(owner, tid, mark_seen=False, now=now)


def _reopen_by_customer(c, tid, now):
    c.execute("UPDATE sp_ticket SET status='open', updated_ts=?, last_customer_ts=?, "
              "customer_seen_ts=MAX(customer_seen_ts, ?), closed_ts=0, closed_by='' "
              "WHERE id=?", (now, now, now, tid))


def customer_close(owner, tid, now=None):
    now = now or time.time()
    row = _ticket_for(owner, tid)
    if row["status"] == "closed":
        return customer_thread(owner, tid, now=now)
    with _tx() as c:
        c.execute("UPDATE sp_ticket SET status='closed', closed_ts=?, closed_by='customer', "
                  "updated_ts=? WHERE id=?", (now, now, row["id"]))
        c.execute("INSERT INTO sp_msg(ticket_id, side, body, created_ts, tg, actor) "
                  "VALUES(?, 'system', 'تیکت را خودت بستی.', ?, 'pending', 'customer')",
                  (row["id"], now))
    WAKE.set()
    return customer_thread(owner, tid, now=now)


def sniff_image(blob):
    """(mime, ext) from the bytes themselves — never from a name or a header."""
    head = bytes(blob[:16])
    for magic, mime, ext in _IMAGE_MAGIC:
        if head.startswith(magic):
            return mime, ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None, None


def _store_file(tid, blob):
    mime, ext = sniff_image(blob)
    if not mime:
        raise GoldError("فقط عکس (JPG، PNG یا WebP) پذیرفته می‌شود.")
    if len(blob) < FILE_MIN_BYTES:
        raise GoldError("این فایل عکس سالمی نیست.")
    if len(blob) > FILE_MAX_BYTES:
        raise GoldError("عکس باید کمتر از ۸ مگابایت باشد.")
    folder = os.path.join(files_dir(), str(int(tid)))
    os.makedirs(folder, exist_ok=True)
    name = "%s-%s.%s" % (int(time.time()), secrets.token_hex(8), ext)
    path = os.path.join(folder, name)
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        fh.write(blob)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return os.path.join(str(int(tid)), name), mime, len(blob)


def customer_upload(owner, tid, blob, caption="", now=None):
    now = now or time.time()
    caption = _clean_text(caption)
    row = _ticket_for(owner, tid)
    with _tx() as c:
        _customer_allowance(c, owner, "", now, upload=True)
    rel, mime, size = _store_file(row["id"], blob)
    try:
        with _tx() as c:
            c.execute("INSERT INTO sp_msg(ticket_id, side, body, file, file_mime, file_bytes, "
                      "created_ts, tg, actor) VALUES(?, 'customer', ?, ?, ?, ?, ?, 'pending', "
                      "'customer')", (row["id"], caption, rel, mime, size, now))
            _reopen_by_customer(c, row["id"], now)
    except BaseException:
        _unlink(rel)
        raise
    WAKE.set()
    return customer_thread(owner, tid, mark_seen=False, now=now)


def _unlink(rel):
    try:
        os.unlink(os.path.join(files_dir(), rel))
    except OSError:
        pass


def _read_file(row):
    if not row or not row["file"] or row["file_gone"]:
        return None, None
    path = os.path.realpath(os.path.join(files_dir(), row["file"]))
    root = os.path.realpath(files_dir())
    if not path.startswith(root + os.sep):
        return None, None
    try:
        with open(path, "rb") as fh:
            return fh.read(), row["file_mime"]
    except OSError:
        return None, None


def customer_file(owner, msg_id):
    row = db().execute(
        "SELECT m.* FROM sp_msg m JOIN sp_ticket t ON t.id=m.ticket_id "
        "WHERE m.id=? AND t.owner=?", (_i(msg_id), int(owner))).fetchone()
    return _read_file(row)


def admin_file(msg_id):
    return _read_file(db().execute("SELECT * FROM sp_msg WHERE id=?",
                                   (_i(msg_id),)).fetchone())


# ── Mohsen's side (called from the bot) ─────────────────────────────────────


def ticket(tid):
    return db().execute("SELECT * FROM sp_ticket WHERE id=?", (_i(tid),)).fetchone()


def thread_rows(tid):
    return db().execute("SELECT * FROM sp_msg WHERE ticket_id=? ORDER BY id",
                        (_i(tid),)).fetchall()


def counts():
    out = {"open": 0, "answered": 0, "closed": 0}
    for row in db().execute("SELECT status, COUNT(*) n FROM sp_ticket GROUP BY status"):
        out[row["status"]] = row["n"]
    return out


def admin_tickets(status="open", limit=8, offset=0):
    conn = db()
    if status in STATUS_FA:
        rows = conn.execute(
            "SELECT * FROM sp_ticket WHERE status=? ORDER BY updated_ts DESC LIMIT ? OFFSET ?",
            (status, int(limit), int(offset))).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sp_ticket ORDER BY updated_ts DESC LIMIT ? OFFSET ?",
            (int(limit), int(offset))).fetchall()
    return [(row, _last_msg(conn, row["id"])) for row in rows]


def support_reply(tid, text, blob=None, actor="telegram", chat_msg=None, now=None,
                  chat_id=None):
    """Store an admin's answer and queue its delivery. The worker sends it.

    `chat_id`/`chat_msg` name the preview the answer was sent from, so the
    receipt edits THAT message — there is more than one admin chat now."""
    now = now or time.time()
    text = _clean_text(text)
    row = ticket(tid)
    if row is None:
        raise GoldError("این تیکت پیدا نشد.")
    if not text and not blob:
        raise GoldError("پاسخ خالی است.")
    rel, mime, size = ("", "", 0)
    if blob:
        rel, mime, size = _store_file(row["id"], blob)
    detail = {"chat_msg": chat_msg, "chat_id": chat_id} if chat_msg else {}
    try:
        with _tx() as c:
            cur = c.execute(
                "INSERT INTO sp_msg(ticket_id, side, body, file, file_mime, file_bytes, "
                "created_ts, actor, tg, delivery, delivery_json) "
                "VALUES(?, 'support', ?, ?, ?, ?, ?, ?, 'skip', 'pending', ?)",
                (row["id"], text, rel, mime, size, now, _s(actor, 60),
                 json.dumps(detail)))
            c.execute("UPDATE sp_ticket SET status='answered', answered_ts=?, updated_ts=?, "
                      "closed_ts=0, closed_by='' WHERE id=?", (now, now, row["id"]))
            msg_id = cur.lastrowid
    except BaseException:
        if rel:
            _unlink(rel)
        raise
    WAKE.set()
    return msg_id


def admin_close(tid, actor="telegram", now=None):
    now = now or time.time()
    row = ticket(tid)
    if row is None:
        raise GoldError("این تیکت پیدا نشد.")
    if row["status"] == "closed":
        return False
    with _tx() as c:
        c.execute("UPDATE sp_ticket SET status='closed', closed_ts=?, closed_by='support', "
                  "updated_ts=? WHERE id=?", (now, now, row["id"]))
        c.execute("INSERT INTO sp_msg(ticket_id, side, body, created_ts, actor) "
                  "VALUES(?, 'system', 'پشتیبانی این تیکت را بست.', ?, ?)",
                  (row["id"], now, _s(actor, 60)))
    return True


def admin_reopen(tid, now=None):
    now = now or time.time()
    row = ticket(tid)
    if row is None:
        raise GoldError("این تیکت پیدا نشد.")
    if row["status"] != "closed":
        return False
    with _tx() as c:
        c.execute("UPDATE sp_ticket SET status=CASE WHEN answered_ts > last_customer_ts "
                  "THEN 'answered' ELSE 'open' END, closed_ts=0, closed_by='', updated_ts=? "
                  "WHERE id=?", (now, row["id"]))
    return True


# ── the worker's queues ─────────────────────────────────────────────────────


def pending_for_bot(limit=10):
    return db().execute("SELECT * FROM sp_msg WHERE tg='pending' ORDER BY id LIMIT ?",
                        (int(limit),)).fetchall()


def mark_tg(msg_id, state, now=None):
    with _tx() as c:
        c.execute("UPDATE sp_msg SET tg=?, tg_ts=? WHERE id=?",
                  (state, now or time.time(), int(msg_id)))


def claim_delivery(now=None):
    """The next answer to deliver, claimed so two workers never both send it."""
    now = now or time.time()
    with _tx() as c:
        row = c.execute(
            "SELECT * FROM sp_msg WHERE side='support' AND (delivery='pending' OR "
            "(delivery='sending' AND delivery_ts < ?)) ORDER BY id LIMIT 1",
            (now - DELIVERY_STALE_SECONDS,)).fetchone()
        if row is None:
            return None
        c.execute("UPDATE sp_msg SET delivery='sending', delivery_ts=? WHERE id=?",
                  (now, row["id"]))
    return row


def finish_delivery(msg_id, result, now=None):
    with _tx() as c:
        old = c.execute("SELECT delivery_json FROM sp_msg WHERE id=?",
                        (int(msg_id),)).fetchone()
        merged = _j(old["delivery_json"] if old else "", {})
        merged.update(result or {})
        c.execute("UPDATE sp_msg SET delivery='done', delivery_ts=?, delivery_json=? "
                  "WHERE id=?", (now or time.time(), json.dumps(merged, ensure_ascii=False),
                                 int(msg_id)))
    return merged


def deliver(msg):
    """Email + push + a card in «عیار»'s centre, for ONE answer. Never raises.

    Each channel is independent: a mail provider outage must not cost the shop
    the card on its bell, and a phone that could not be woken must not cost
    the email."""
    t = ticket(msg["ticket_id"])
    result = {}
    if t is None:
        return {"error": "ticket-gone"}
    try:
        result.update(_notify(t, msg))
    except Exception as exc:
        result["notification"] = "failed:%s" % type(exc).__name__
    try:
        result["email"] = _email(t, msg)
    except Exception as exc:
        result["email"] = "failed:%s" % type(exc).__name__
    return result


def _notice_body(msg):
    # Line breaks kept: the card in the centre renders them, and an answer
    # written as two short paragraphs should not arrive as one run-on line.
    body = (msg["body"] or "").strip()
    if len(body) > 600:
        body = body[:599].rstrip() + "…"
    if msg["file"]:
        body = (body + "\n" if body else "") + "📎 یک تصویر پیوست شده است."
    return body or "پاسخ تازه‌ای برای تیکت شما رسید."


def _notify(t, msg):
    owner = int(t["owner"])
    title = "پاسخ پشتیبانی عیار — تیکت #%s" % fa_digits(t["id"])
    body = _notice_body(msg)
    conn = gold_shop.db()
    now = gold_shop.now_iso()
    with gold_shop._DB_LOCK:
        cur = conn.execute(
            "INSERT INTO gs_notification (sender_user_id, sender_name, title, body, mode, "
            "audience, created_at, archived) VALUES (?, ?, ?, ?, 'push', ?, ?, 0)",
            (gold_shop.ADMIN_OWNER, SENDER_NAME, title[:120], body[:2000],
             AUDIENCE_PREFIX + str(int(t["id"])), now))
        nid = cur.lastrowid
        conn.execute("INSERT OR IGNORE INTO gs_notification_recipient "
                     "(notification_id, recipient_user_id, created_at) VALUES (?, ?, ?)",
                     (nid, owner, now))
        conn.commit()
    pushed = 0
    try:
        rows = gold_shop._push_rows_for([owner], respect_prefs=True)
        if rows:
            payload = gold_shop._push_payload(title, body, kind="support", notif_id=nid,
                                              tag="ayar-support-%d" % int(t["id"]))
            pushed = gold_shop._push_enqueue(rows, payload, urgency="high") or 0
    except Exception:
        pushed = 0
    return {"notification": nid, "push": int(pushed)}


def email_destination(t):
    # The account address is authoritative.  A ticket can stay open after the
    # shop changes its email; replying to the address copied into the old
    # ticket would silently send every later answer to the stale mailbox.
    # `contact` is kept only for imported/legacy tickets whose owner no longer
    # has an email on the account.
    for candidate in (_account_email(t["owner"]), t["contact"]):
        try:
            return gold_shop.clean_email(candidate)
        except Exception:
            continue
    return ""


def _account_email(owner):
    try:
        row = gold_shop.user_row(int(owner))
        return (row["email"] if row else "") or ""
    except Exception:
        return ""


def _shop_title(owner):
    try:
        return gold_shop.settings(int(owner)).get("shop_name", "") or ""
    except Exception:
        return ""


def ticket_link(tid):
    return "%s?ticket=%d" % (PUBLIC_APP_URL, int(tid))


def email_bodies(t, msg, original=""):
    """(subject, html, text) for one answer. Every value is escaped; the layout
    is tables and inline styles, because that is what mail clients render."""
    tid = int(t["id"])
    shop = _shop_title(t["owner"]) or t["username"] or ""
    subject = "پاسخ پشتیبانی عیار به تیکت #%s" % fa_digits(tid)
    reply = msg["body"] or ""
    link = ticket_link(tid)
    greet = ("سلام، %s عزیز" % shop) if shop else "سلام"
    attach = bool(msg["file"])
    text = (
        "%s\n\n"
        "پاسخ پشتیبانی عیار به تیکت #%s (%s):\n\n"
        "%s\n\n"
        "%s"
        "برای دیدن کامل گفتگو و پاسخ دادن، عیار را باز کنید:\n%s\n\n"
        "این ایمیل پاسخ‌پذیر نیست؛ لطفاً از داخل عیار پاسخ دهید.\n"
        "با احترام، پشتیبانی عیار — ayardevelop.com\n"
    ) % (greet, fa_digits(tid), t["category"] or "پشتیبانی", reply,
         "📎 یک تصویر هم پیوست شده است؛ آن را در عیار ببینید.\n\n" if attach else "",
         link)
    e = lambda v: html.escape(str(v or ""), quote=True)  # noqa: E731
    reply_html = e(reply).replace("\n", "<br>")
    original_html = e(_snippet(original, 420))
    body = """<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light only"><title>SUBJECT</title></head>
<body style="margin:0;padding:0;background:#f4efe6">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#f4efe6" style="background:#f4efe6">
<tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" dir="rtl"
 style="max-width:560px;width:100%;background:#ffffff;border-radius:22px;border:1px solid #e9dfcc;overflow:hidden;
 font-family:Vazirmatn,Tahoma,'Segoe UI',Arial,sans-serif;color:#2a2620;box-shadow:0 10px 30px rgba(80,60,20,.08)">
 <tr><td bgcolor="#14161f" style="background:#14161f;background-image:linear-gradient(135deg,#1b1e2b 0%,#0f1118 100%);padding:26px 28px 22px" align="right">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
   <td align="right" style="font-size:30px;line-height:1;font-weight:bold;color:#e8c46a;letter-spacing:-.5px">عیار</td>
   <td align="left" style="font-size:12px;color:#a9a391">پشتیبانی</td>
  </tr></table>
  <div style="height:14px;line-height:14px;font-size:0">&nbsp;</div>
  <div style="font-size:19px;font-weight:bold;color:#ffffff;line-height:1.7">پاسخ تیکت شما رسید</div>
  <div style="margin-top:10px">
   <span style="display:inline-block;background:#2a2d3b;color:#e8c46a;border:1px solid #3a3d4d;border-radius:999px;padding:4px 12px;font-size:12px">تیکت #TID</span>
   <span style="display:inline-block;background:#2a2d3b;color:#cfcab9;border:1px solid #3a3d4d;border-radius:999px;padding:4px 12px;font-size:12px">CATEGORY</span>
  </div>
 </td></tr>
 <tr><td style="height:4px;line-height:4px;font-size:0;background:#e8c46a;background-image:linear-gradient(90deg,#f6dd97,#c99a33,#f6dd97)">&nbsp;</td></tr>
 <tr><td style="padding:26px 28px 6px" align="right">
  <div style="font-size:16px;font-weight:bold;color:#2a2620;line-height:1.9">GREET</div>
  <div style="font-size:14px;color:#6b6356;line-height:2;margin-top:2px">پشتیبانی عیار به پیام شما این‌طور پاسخ داد:</div>
 </td></tr>
 <tr><td style="padding:12px 28px 4px" align="right">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
   <td style="background:#fbf7ee;border:1px solid #efe4cd;border-right:4px solid #c99a33;border-radius:14px;padding:18px 18px;font-size:15.5px;line-height:2.1;color:#231f19" align="right">REPLY</td>
  </tr></table>
 </td></tr>
 ATTACH
 ORIGINAL
 <tr><td align="center" style="padding:24px 28px 8px">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
   <td bgcolor="#c99a33" style="border-radius:14px;background:#c99a33;background-image:linear-gradient(135deg,#f0cf78 0%,#c28f2c 100%)">
    <a href="LINK" target="_blank" style="display:inline-block;padding:14px 30px;font-size:15px;font-weight:bold;color:#1d1606;text-decoration:none;border-radius:14px">مشاهده و پاسخ در عیار</a>
   </td></tr></table>
 </td></tr>
 <tr><td align="center" style="padding:6px 28px 24px;font-size:12px;color:#8f8676;line-height:1.9">
  این ایمیل پاسخ‌پذیر نیست؛ برای ادامهٔ گفتگو از داخل عیار پاسخ دهید.
 </td></tr>
 <tr><td style="border-top:1px solid #f0e8d8;padding:16px 28px 20px" align="right">
  <div style="font-size:13px;color:#4a4439;line-height:1.9">با احترام،<br><b>پشتیبانی عیار</b></div>
  <div style="font-size:11.5px;color:#a39a89;margin-top:6px">سیستم حسابداری طلا و جواهر عیار · <a href="https://ayardevelop.com" style="color:#a3812f;text-decoration:none">ayardevelop.com</a></div>
 </td></tr>
</table>
</td></tr></table>
</body></html>"""
    attach_html = ""
    if attach:
        attach_html = ('<tr><td style="padding:10px 28px 0" align="right"><div style="font-size:13px;'
                       'color:#7a6a45;background:#fff8e6;border:1px dashed #e6cf95;border-radius:12px;'
                       'padding:10px 14px;line-height:1.9">📎 یک تصویر هم پیوست شده است؛ '
                       'آن را داخل عیار ببینید.</div></td></tr>')
    original_block = ""
    if original:
        original_block = ('<tr><td style="padding:16px 28px 0" align="right"><div style="font-size:12px;'
                          'color:#9a9080;margin-bottom:6px">پیام شما:</div><div style="font-size:13px;'
                          'color:#6f675a;line-height:2;background:#f7f5f1;border-radius:12px;padding:12px 14px">'
                          + original_html + '</div></td></tr>')
    body = (body.replace("SUBJECT", e(subject)).replace("TID", fa_digits(tid))
            .replace("CATEGORY", e(t["category"] or "پشتیبانی"))
            .replace("GREET", e(greet)).replace("ATTACH", attach_html)
            .replace("ORIGINAL", original_block).replace("LINK", e(link))
            .replace("REPLY", reply_html or "—"))
    return subject, body, text


def _email(t, msg):
    dest = email_destination(t)
    if not dest:
        return "skipped:no-address"
    if not gold_shop._resend_key():
        return "skipped:no-key"
    first = db().execute(
        "SELECT body FROM sp_msg WHERE ticket_id=? AND side='customer' AND id<? "
        "ORDER BY id DESC LIMIT 1", (t["id"], msg["id"])).fetchone()
    subject, body_html, body_text = email_bodies(t, msg, first["body"] if first else "")
    payload = {"from": gold_shop._email_from(), "to": [dest], "subject": subject,
               "html": body_html, "text": body_text}
    # One key per ANSWER: a retry after an ambiguous timeout cannot become a
    # second email in the shop's inbox.
    idem = "support-" + hashlib.sha256(("%s:%s" % (msg["id"], msg["created_ts"]))
                                       .encode()).hexdigest()[:32]
    status, parsed, neterr = 0, None, ""
    for attempt in range(1, 4):
        status, parsed, neterr = gold_shop._resend_post(payload, idem,
                                                        timeout=gold_shop._email_timeout())
        if 200 <= status < 300:
            ref = str((parsed or {}).get("id") or "")[:64] if isinstance(parsed, dict) else ""
            gold_shop._otp_log("support-sent", channel="email", provider="resend",
                               status=status, ref=ref or "-",
                               dest=gold_shop._mask_email(dest), attempts=attempt)
            return "sent:%s" % ref
        if not (status == 0 or status == 429 or 500 <= status < 600):
            break
        if attempt < 3:
            time.sleep(min(6.0, 1.0 * (2 ** (attempt - 1))))
    error = neterr or gold_shop._resend_error_tag(status, parsed)
    gold_shop._otp_log("support-failed", channel="email", provider="resend",
                       status=status or "-", error=error,
                       dest=gold_shop._mask_email(dest), attempts=attempt)
    return "failed:%s" % error


# ── housekeeping ────────────────────────────────────────────────────────────


def housekeeping(now=None):
    """Close answered tickets nobody wrote back on; forget old screenshots."""
    now = now or time.time()
    closed = 0
    with _tx() as c:
        rows = c.execute(
            "SELECT id FROM sp_ticket WHERE status='answered' AND answered_ts>0 "
            "AND answered_ts < ? AND last_customer_ts < answered_ts",
            (now - AUTO_CLOSE_SECONDS,)).fetchall()
        for row in rows:
            c.execute("UPDATE sp_ticket SET status='closed', closed_ts=?, closed_by='auto', "
                      "updated_ts=? WHERE id=?", (now, now, row["id"]))
            c.execute("INSERT INTO sp_msg(ticket_id, side, body, created_ts, actor) "
                      "VALUES(?, 'system', 'چون ۴۸ ساعت پیامی نیامد، تیکت خودکار بسته شد.', ?, 'auto')",
                      (row["id"], now))
            closed += 1
    gone = 0
    old = db().execute(
        "SELECT id, file FROM sp_msg WHERE file<>'' AND file_gone=0 AND created_ts < ?",
        (now - FILE_KEEP_DAYS * 86400,)).fetchall()
    for row in old:
        _unlink(row["file"])
        with _tx() as c:
            c.execute("UPDATE sp_msg SET file_gone=1 WHERE id=?", (row["id"],))
        gone += 1
    return {"closed": closed, "files_gone": gone}
