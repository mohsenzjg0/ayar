"""music_library.py — the library behind the «موزیک» mini app.

A user makes the bot an admin of one of their channels; every audio file in
that channel becomes a track they can play, favourite, queue and put in
playlists, exactly the way Apple Music treats a music library.

Three facts about Telegram shape everything here:

  * A bot may not call messages.getHistory or messages.search — Telegram
    answers BOT_METHOD_INVALID to both. channels.getMessages by id IS allowed,
    so a channel is read by WALKING ITS MESSAGE IDS, not by paging history.
    That is why sync keeps a cursor instead of a date.

  * channels.getParticipant is also allowed, and it is the whole privacy
    model. A channel's music is shown to a user only when Telegram itself
    confirms that user is in that channel. Nobody's library is visible to
    anybody else because somebody guessed an id — and «I could not reach
    Telegram to ask» is never allowed to read as «yes».

  * A file_reference goes stale within hours, so nothing here stores one.
    Tracks store the message id and the bytes are re-resolved at play time.

Audio is streamed straight out of Telegram over HTTP Range — a seek in the
player becomes a ranged read of the original file, so a 9MB song starts
playing without 9MB being copied anywhere first. Only an explicit «دانلود»
puts a track on this server's disk, which is exactly what makes the
downloaded/not-downloaded split in the UI mean something real.
"""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

# Injected by app.py at boot so this module never owns a connection policy or
# guesses where data lives.
_db = None
_data_dir = None
_mt = None                      # the mtproto side-car (None => library is read-only)
_lock = threading.Lock()

COVER_DIR = "covers"
AUDIO_DIR = "audio"
# How much of a song already on our own disk is handed over at a time.
DISK_BLOCK = 512 * 1024

# A sync walks message ids in batches this size (Telegram's own cap is 100) and
# stops after this many consecutive all-empty batches. Channels have gaps —
# deleted posts, service messages — so one empty batch means nothing.
SYNC_BATCH = 100
SYNC_EMPTY_STREAK = 3
SYNC_MAX_BATCHES = 200          # 20k messages, then continue on the next pass

# Disk the downloaded-for-offline copies may occupy in total. Streaming needs
# none of it; this cap only bounds what «دانلود» is allowed to keep.
DOWNLOAD_CAP_BYTES = 2 * 1024 * 1024 * 1024

# The app opens in English for everybody; Persian is one tap away in Settings.
# A music library is full of Latin metadata and the people who use this one
# read both, so the neutral default is the Latin one.
DEFAULT_LANG = "en"
LANGS = ("en", "fa")


class MusicError(Exception):
    """Anything the user should be told about in their own words."""


def init(db_factory, data_dir, mtproto=None):
    global _db, _data_dir, _mt
    _db = db_factory
    _data_dir = str(data_dir)
    _mt = mtproto
    os.makedirs(os.path.join(_data_dir, COVER_DIR), exist_ok=True)
    os.makedirs(os.path.join(_data_dir, AUDIO_DIR), exist_ok=True)
    init_schema()
    normalize_albums()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_schema():
    conn = _db()
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS music_channels (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id        INTEGER NOT NULL UNIQUE,
            access_hash  TEXT NOT NULL DEFAULT '0',
            title        TEXT NOT NULL DEFAULT '',
            username     TEXT NOT NULL DEFAULT '',
            created_at   TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            last_sync_at TEXT,
            sync_cursor  INTEGER NOT NULL DEFAULT 0,
            sync_state   TEXT NOT NULL DEFAULT 'idle',
            sync_error   TEXT NOT NULL DEFAULT ''
        );
        -- Who may see a channel. One row per (channel, user), written only
        -- after Telegram confirmed the membership.
        CREATE TABLE IF NOT EXISTS music_channel_links (
            channel_id   INTEGER NOT NULL,
            user_id      INTEGER NOT NULL,
            role         TEXT NOT NULL DEFAULT 'member',
            verified_at  TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            PRIMARY KEY (channel_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS music_tracks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id  INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            title       TEXT NOT NULL DEFAULT '',
            artist      TEXT NOT NULL DEFAULT '',
            album       TEXT NOT NULL DEFAULT '',
            track_no    INTEGER NOT NULL DEFAULT 0,
            year        TEXT NOT NULL DEFAULT '',
            duration    INTEGER NOT NULL DEFAULT 0,
            file_name   TEXT NOT NULL DEFAULT '',
            mime        TEXT NOT NULL DEFAULT 'audio/mpeg',
            size_bytes  INTEGER NOT NULL DEFAULT 0,
            caption     TEXT NOT NULL DEFAULT '',
            posted_at   TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL,
            tags_state  TEXT NOT NULL DEFAULT 'pending',
            cover_state TEXT NOT NULL DEFAULT 'pending',
            UNIQUE (channel_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_music_tracks_channel
            ON music_tracks (channel_id, posted_at DESC);
        CREATE TABLE IF NOT EXISTS music_favorites (
            user_id    INTEGER NOT NULL,
            track_id   INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (user_id, track_id)
        );
        CREATE TABLE IF NOT EXISTS music_playlists (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            name       TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS music_playlist_tracks (
            playlist_id INTEGER NOT NULL,
            track_id    INTEGER NOT NULL,
            position    INTEGER NOT NULL DEFAULT 0,
            added_at    TEXT NOT NULL,
            PRIMARY KEY (playlist_id, track_id)
        );
        CREATE TABLE IF NOT EXISTS music_plays (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id   INTEGER NOT NULL,
            track_id  INTEGER NOT NULL,
            played_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_music_plays_user
            ON music_plays (user_id, played_at DESC);
        -- music_plays is a WINDOW: it is trimmed, because «recently played»
        -- only ever needed the recent ones. A lifetime count is a different
        -- question and it cannot be asked of a table that forgets, so the
        -- tally is kept separately and never trimmed. One row per person per
        -- song, for the whole history of the app.
        CREATE TABLE IF NOT EXISTS music_play_totals (
            user_id  INTEGER NOT NULL,
            track_id INTEGER NOT NULL,
            plays    INTEGER NOT NULL DEFAULT 0,
            first_at TEXT NOT NULL DEFAULT '',
            last_at  TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (user_id, track_id)
        );
        CREATE INDEX IF NOT EXISTS idx_music_play_totals_track
            ON music_play_totals (track_id);
        CREATE TABLE IF NOT EXISTS music_downloads (
            user_id    INTEGER NOT NULL,
            device_id  TEXT NOT NULL DEFAULT '',
            track_id   INTEGER NOT NULL,
            state      TEXT NOT NULL DEFAULT 'queued',
            bytes_done INTEGER NOT NULL DEFAULT 0,
            total_bytes INTEGER NOT NULL DEFAULT 0,
            error      TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            PRIMARY KEY (user_id, device_id, track_id)
        );
        CREATE TABLE IF NOT EXISTS music_pins (
            user_id    INTEGER NOT NULL,
            kind       TEXT NOT NULL,
            item_key   TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (user_id, kind, item_key)
        );
        CREATE TABLE IF NOT EXISTS music_preferences (
            user_id    INTEGER PRIMARY KEY,
            theme      TEXT NOT NULL DEFAULT 'dark',
            updated_at TEXT NOT NULL
        );
        -- The Android app «سیستم محسن» signing in through the bot. Only a
        -- HASH of the phone's secret is kept; see app_link_approve().
        CREATE TABLE IF NOT EXISTS music_app_links (
            code_hash  TEXT PRIMARY KEY,
            user_id    INTEGER NOT NULL,
            state      TEXT NOT NULL DEFAULT 'approved',
            created_at REAL NOT NULL,
            claimed_at REAL
        );
        """)
        # Databases created before progress was visible only have state and
        # created_at. Additive migration keeps every queued/ready download.
        dl_cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(music_downloads)").fetchall()}
        for name, decl in (
                ("bytes_done", "INTEGER NOT NULL DEFAULT 0"),
                ("total_bytes", "INTEGER NOT NULL DEFAULT 0"),
                ("error", "TEXT NOT NULL DEFAULT ''"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''")):
            if name not in dl_cols:
                conn.execute("ALTER TABLE music_downloads ADD COLUMN %s %s"
                             % (name, decl))
        # «دانلود شده» is a fact about ONE device, not about a person. The old
        # table was keyed by (user, track), so the same account opened on a
        # second phone showed that phone a Downloaded folder full of songs it
        # had never downloaded. The key becomes (user, device, track), which
        # a primary key cannot be altered into — hence the rebuild.
        if "device_id" not in dl_cols:
            conn.executescript("""
            CREATE TABLE music_downloads_v2 (
                user_id    INTEGER NOT NULL,
                device_id  TEXT NOT NULL DEFAULT '',
                track_id   INTEGER NOT NULL,
                state      TEXT NOT NULL DEFAULT 'queued',
                bytes_done INTEGER NOT NULL DEFAULT 0,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                error      TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, device_id, track_id)
            );
            INSERT INTO music_downloads_v2 (user_id, device_id, track_id,
                state, bytes_done, total_bytes, error, updated_at, created_at)
                SELECT user_id, '', track_id, state, bytes_done, total_bytes,
                       error, updated_at, created_at FROM music_downloads;
            DROP TABLE music_downloads;
            ALTER TABLE music_downloads_v2 RENAME TO music_downloads;
            """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_music_downloads_track"
                     " ON music_downloads (track_id)")
        # Seed the lifetime tally from whatever the window still holds. It is
        # a floor, not a fiction: every play still on record is counted once,
        # and from here on the two are written together.
        if not conn.execute(
                "SELECT 1 FROM music_play_totals LIMIT 1").fetchone():
            conn.execute(
                "INSERT INTO music_play_totals (user_id, track_id, plays,"
                " first_at, last_at)"
                " SELECT user_id, track_id, COUNT(*), MIN(played_at),"
                "        MAX(played_at)"
                " FROM music_plays GROUP BY user_id, track_id")
        # The app speaks English out of the box and Persian on request, and
        # «resume» has to mean the second the song actually stopped — both are
        # per-user facts, so they live beside the theme rather than in a
        # browser's localStorage that Telegram is free to clear.
        pref_cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(music_preferences)").fetchall()}
        for name, decl in (
                ("lang", "TEXT NOT NULL DEFAULT '%s'" % DEFAULT_LANG),
                ("resume_track", "INTEGER NOT NULL DEFAULT 0"),
                ("resume_at", "REAL NOT NULL DEFAULT 0"),
                ("resume_saved_at", "TEXT NOT NULL DEFAULT ''")):
            if name not in pref_cols:
                conn.execute("ALTER TABLE music_preferences ADD COLUMN %s %s"
                             % (name, decl))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Who is asking: Telegram's own signature, then one of ours
# ---------------------------------------------------------------------------
# A mini app is handed `initData` — the user's identity, signed by Telegram
# with a key derived from the bot token. Verifying it is the ONLY thing that
# says which user this is; a user_id sent by the page is just a number the page
# chose. Verified once, it is exchanged for a short-lived token of our own so
# every later request (including <audio src>, which cannot carry headers)
# proves itself without re-sending the whole payload.

INIT_DATA_MAX_AGE = 24 * 3600
TOKEN_TTL = 12 * 3600
# A copy of the app added to a phone's home screen is launched by the phone,
# not by Telegram, so there is no initData to verify — there is no Telegram in
# the picture at all. The identity therefore has to have been established
# INSIDE Telegram once, and then kept: this is that keepsake. It is a bearer
# token for one user's own music library, held in that user's own browser
# storage, and it is rotated on every launch, so an old copy stops working as
# soon as the real device has used a newer one.
DEVICE_TOKEN_TTL = 90 * 24 * 3600


def verify_init_data(init_data, bot_token, max_age=INIT_DATA_MAX_AGE, now=None):
    """Telegram Mini App initData -> the user dict, or None if it is not real."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = parse_qsl(str(init_data), keep_blank_values=True, strict_parsing=False)
    except ValueError:
        return None
    got = dict(pairs)
    supplied = got.pop("hash", "")
    if not supplied:
        return None
    check = "\n".join("%s=%s" % (k, got[k]) for k in sorted(got))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expect = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expect, supplied):
        return None
    # A valid signature is forever; the point of auth_date is that a captured
    # initData stops working.
    try:
        age = (now if now is not None else time.time()) - int(got.get("auth_date", 0))
    except (TypeError, ValueError):
        return None
    if age > max_age or age < -300:
        return None
    try:
        user = json.loads(got.get("user") or "{}")
    except ValueError:
        return None
    if not user.get("id"):
        return None
    return {"id": int(user["id"]),
            "first_name": str(user.get("first_name") or "")[:64],
            "last_name": str(user.get("last_name") or "")[:64],
            "username": str(user.get("username") or "")[:64],
            "photo_url": str(user.get("photo_url") or "")[:300]}


def mint_token(user_id, secret, ttl=TOKEN_TTL, now=None):
    exp = int((now if now is not None else time.time()) + ttl)
    body = "%d.%d" % (int(user_id), exp)
    sig = hmac.new(str(secret).encode("utf-8"), body.encode("utf-8"),
                   hashlib.sha256).hexdigest()[:32]
    return "%s.%s" % (body, sig)


# ── The Android app signs in through the bot ────────────────────────────────
# The native app «سیستم محسن» has no Telegram to hand it initData. So the
# PHONE makes a 128-bit secret, opens `t.me/<bot>?start=applink_<secret>`, and
# the bot — which knows exactly who pressed Start — asks that person to confirm
# with the four digits the phone is showing. Only a confirmed secret can be
# exchanged, once, within ten minutes, for the same long-lived device token a
# home-screen launch uses. The digits are what stop a stranger's link: someone
# tricked into pressing Start on another phone's secret is shown digits that
# are not on any screen in front of them.
APP_LINK_TTL = 10 * 60
_APP_CODE_RE = re.compile(r"^[a-f0-9]{32}$")


def app_link_code_ok(code):
    return bool(_APP_CODE_RE.match(str(code or "")))


def _app_code_hash(code):
    return hashlib.sha256(("applink:" + str(code)).encode("utf-8")).hexdigest()


def app_link_digits(code):
    """The four digits the phone shows and the bot repeats."""
    digest = hashlib.sha256(str(code).encode("utf-8")).hexdigest()
    return "%04d" % (int(digest[:8], 16) % 10000)


def app_link_decide(code, user_id, approve, now=None):
    """Record the person's answer. Returns False for a malformed secret."""
    if not app_link_code_ok(code):
        return False
    now = now if now is not None else time.time()
    conn = _db()
    try:
        conn.execute("DELETE FROM music_app_links WHERE created_at < ?",
                     (now - 24 * 3600,))
        conn.execute(
            "INSERT INTO music_app_links(code_hash, user_id, state, created_at) "
            "VALUES (?,?,?,?) ON CONFLICT(code_hash) DO UPDATE SET "
            "user_id=excluded.user_id, state=excluded.state, "
            "created_at=excluded.created_at "
            "WHERE music_app_links.claimed_at IS NULL",
            (_app_code_hash(code), int(user_id),
             "approved" if approve else "denied", now))
        conn.commit()
    finally:
        conn.close()
    return True


def app_link_claim(code, now=None):
    """(state, user_id) for the phone polling with its secret.

    state is 'waiting' (nobody answered yet), 'denied', 'expired', or
    'approved' — which is handed out exactly once; a second claim of the same
    secret reads 'expired'.
    """
    if not app_link_code_ok(code):
        return "expired", None
    now = now if now is not None else time.time()
    conn = _db()
    try:
        row = conn.execute(
            "SELECT user_id, state, created_at, claimed_at FROM music_app_links "
            "WHERE code_hash=?", (_app_code_hash(code),)).fetchone()
        if row is None:
            return "waiting", None
        if row["state"] == "denied":
            return "denied", None
        if row["claimed_at"] is not None or row["created_at"] < now - APP_LINK_TTL:
            return "expired", None
        cur = conn.execute(
            "UPDATE music_app_links SET claimed_at=? "
            "WHERE code_hash=? AND claimed_at IS NULL", (now, _app_code_hash(code)))
        conn.commit()
        if cur.rowcount != 1:
            return "expired", None
        return "approved", int(row["user_id"])
    finally:
        conn.close()


def read_token(token, secret, now=None):
    """The user id carried by a token of ours, or None. Never raises."""
    try:
        uid, exp, sig = str(token).split(".")
        body = "%s.%s" % (uid, exp)
        expect = hmac.new(str(secret).encode("utf-8"), body.encode("utf-8"),
                          hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(expect, sig):
            return None
        if int(exp) < (now if now is not None else time.time()):
            return None
        return int(uid)
    except (ValueError, AttributeError, TypeError):
        return None


# ---------------------------------------------------------------------------
# ID3: where the real metadata and the album art actually live
# ---------------------------------------------------------------------------
# Telegram's own audio attributes give a title and a performer and nothing
# else. Everything that makes a library look like a library — the album, the
# track number, the cover — is inside the file's own ID3 tag, in the first few
# hundred kilobytes. Reading that costs one ranged request per track.

_TEXT_FRAMES = {
    "TIT2": "title", "TPE1": "artist", "TALB": "album",
    "TPE2": "album_artist", "TRCK": "track_no", "TYER": "year", "TDRC": "year",
}


def _id3_text(payload):
    """Decode an ID3 text frame body (first byte is the encoding)."""
    if not payload:
        return ""
    enc, body = payload[0], payload[1:]
    try:
        if enc == 0:
            out = body.decode("latin-1", "replace")
        elif enc == 1:
            out = body.decode("utf-16", "replace")
        elif enc == 2:
            out = body.decode("utf-16-be", "replace")
        else:
            out = body.decode("utf-8", "replace")
    except (UnicodeDecodeError, LookupError):
        return ""
    return out.split("\x00")[0].strip()


def _synchsafe(b):
    n = 0
    for byte in b:
        n = (n << 7) | (byte & 0x7F)
    return n


def parse_id3(head):
    """Pull tags + embedded cover out of the head of an MP3. Never raises.

    Returns {"tags": {...}, "cover": bytes|None, "cover_mime": str,
             "complete": bool}. `complete` is False when the tag is longer than
    the bytes we were given, which is the signal to fetch more and re-parse
    rather than to record «this file has no cover».
    """
    out = {"tags": {}, "cover": None, "cover_mime": "", "complete": True}
    if len(head) < 10 or head[:3] != b"ID3":
        return out
    major = head[3]
    size = _synchsafe(head[6:10])
    end = 10 + size
    if end > len(head):
        out["complete"] = False
        end = len(head)
    pos = 10
    if head[5] & 0x40:                      # extended header — skip it
        if pos + 4 <= len(head):
            ext = (_synchsafe(head[pos:pos + 4]) if major >= 4
                   else int.from_bytes(head[pos:pos + 4], "big") + 4)
            pos += max(6, ext)
    while pos + 10 <= end:
        fid = head[pos:pos + 4]
        if not fid.strip(b"\x00"):
            break                            # padding — the tag is over
        raw = head[pos + 4:pos + 8]
        fsize = _synchsafe(raw) if major >= 4 else int.from_bytes(raw, "big")
        pos += 10
        if fsize <= 0 or pos + fsize > len(head):
            if pos + fsize > end:
                out["complete"] = False
            break
        payload = head[pos:pos + fsize]
        pos += fsize
        name = fid.decode("latin-1", "replace")
        if name in _TEXT_FRAMES:
            val = _id3_text(payload)
            if val:
                out["tags"][_TEXT_FRAMES[name]] = val
        elif name == "APIC" and out["cover"] is None:
            img, mime = _id3_picture(payload)
            if img:
                out["cover"] = img
                out["cover_mime"] = mime
    return out


def _id3_picture(payload):
    """APIC frame -> (image bytes, mime). Layout: encoding, mime\\0, type,
    description (encoding-terminated), then the image."""
    if len(payload) < 4:
        return None, ""
    enc = payload[0]
    cut = payload.find(b"\x00", 1)
    if cut < 0:
        return None, ""
    mime = payload[1:cut].decode("latin-1", "replace").strip().lower()
    pos = cut + 1 + 1                        # +1 for the picture-type byte
    if enc in (1, 2):                        # UTF-16 description: 2-byte NUL
        while pos + 1 < len(payload):
            if payload[pos] == 0 and payload[pos + 1] == 0:
                pos += 2
                break
            pos += 2
    else:
        nul = payload.find(b"\x00", pos)
        pos = (nul + 1) if nul >= 0 else pos
    img = payload[pos:]
    if not img:
        return None, ""
    if img[:3] == b"\xff\xd8\xff":
        return img, "image/jpeg"
    if img[:4] == b"\x89PNG":
        return img, "image/png"
    if mime in ("image/jpeg", "image/jpg", "image/png"):
        return img, ("image/jpeg" if "jp" in mime else "image/png")
    # Some taggers write the mime as "JPG"/"PNG" and a leading byte of slack.
    for magic, mt in ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png")):
        at = img.find(magic, 0, 64)
        if at >= 0:
            return img[at:], mt
    return None, ""


# ---------------------------------------------------------------------------
# Naming: what the user reads on the row
# ---------------------------------------------------------------------------
# Channel uploads are full of «~ UpMusic», «@RozMusic.com», « | موزیکدل» —
# the shop's name stapled onto the artist's. Apple Music shows an artist, so
# these are cleaned off for display while the original stays in the file name.
_NOISE = re.compile(
    r"\s*(?:[~|@\-–—]\s*)?(?:up ?musics?(?:\.com)?|roz ?music(?:\.com)?|"
    r"music[\-_ ]?fa(?:\.com)?|msb ?music(?:\.ir)?|bia2music|nex1music|"
    r"موزیکدل|رسانه[‌ ]?موزیک|تک[‌ ]?موزیک)\b\.?",
    re.IGNORECASE)
_BRACKETS = re.compile(r"[\[\(\{]\s*(?:www\.)?[\w\-. ]+\.(?:com|ir|net|org)\s*[\]\)\}]",
                       re.IGNORECASE)


def clean_name(text):
    if not text:
        return ""
    out = _BRACKETS.sub(" ", str(text))
    out = _NOISE.sub(" ", out)
    out = re.sub(r"\s*[~|@]\s*$", "", out)
    out = re.sub(r"[\s_]+", " ", out).strip(" -–—_|~@.")
    return out.strip()


def _from_filename(file_name):
    """«Amir Khoshnegar - Mahe Shabami (320).mp3» -> artist + title."""
    base = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", file_name or "")
    base = re.sub(r"\(\s*\d{3}\s*\)|\[\s*\d{3}\s*\]|\b\d{3}kbps\b", " ", base,
                  flags=re.IGNORECASE)
    base = base.replace("_", " ")
    parts = [p.strip() for p in re.split(r"\s+-\s+|\s-\s", base) if p.strip()]
    if len(parts) >= 2:
        return clean_name(parts[0]), clean_name(" - ".join(parts[1:]))
    return "", clean_name(base)


UNKNOWN_ARTIST = "هنرمند نامشخص"
UNKNOWN_ALBUM = "تک‌آهنگ‌ها"

# What the live channel actually carries in its album tags. Every one of these
# is a single wearing an album's clothes, and taken literally the Albums grid
# becomes a worse copy of the Songs list — one tile per track:
#     «Bad Adat Single»      the song's title with Single stapled on
#     «Yaghoot (Single)»     the same, parenthesised
#     «Bitab»                the song's title, alone
#     «MusicDel.ir»          the upload shop's domain, not a record at all
_SINGLE_TAG = re.compile(
    r"[\s\-–—_]*[\(\[]?\s*\bsingles?\b\s*[\)\]]?\.?$", re.IGNORECASE)
_BARE_DOMAIN = re.compile(r"^(?:www\.)?[\w\-]+\.(?:com|ir|net|org|info|co)$",
                          re.IGNORECASE)


def clean_album(text, title=None):
    """An album name worth grouping by, or "" when there is not one.

    The catch-all is comparing it with the track's own title: an "album" whose
    only member is the song named after it is a single however it was spelled.
    """
    out = clean_name(text)
    if not out or _BARE_DOMAIN.match(out):
        return ""
    stripped = _SINGLE_TAG.sub("", out).strip(" -–—_") or out
    if stripped != out:
        return ""                     # it said "Single" outright
    if title and stripped.casefold() == clean_name(title).casefold():
        return ""                     # …or said it by repeating the song
    return out


def normalize_albums():
    """Re-apply clean_album to rows enriched before it existed.

    Cheap, idempotent, and touches nothing that is already right — the album
    was read from the file once and re-reading every track from Telegram to
    fix a string we already hold would be absurd.
    """
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT id, title, album FROM music_tracks WHERE album <> ''"
        ).fetchall()
        fixed = 0
        for r in rows:
            wanted = clean_album(r["album"], r["title"])
            if wanted != r["album"]:
                conn.execute("UPDATE music_tracks SET album=? WHERE id=?",
                             (wanted, r["id"]))
                fixed += 1
        if fixed:
            conn.commit()
        return fixed
    finally:
        conn.close()


def display_fields(raw):
    """Everything the UI shows for a track, from the best source available."""
    title = clean_name(raw.get("title"))
    artist = clean_name(raw.get("performer") or raw.get("artist"))
    f_artist, f_title = _from_filename(raw.get("file_name") or "")
    if not title:
        title = f_title
    if not artist:
        artist = f_artist
    if not title:
        title = (raw.get("file_name") or "").strip() or "بدون نام"
    return {"title": title[:200], "artist": (artist or UNKNOWN_ARTIST)[:160]}


# ---------------------------------------------------------------------------
# Channels: linking one to a user, and proving it still belongs to them
# ---------------------------------------------------------------------------

def _require_mt():
    if _mt is None or not _mt.available():
        raise MusicError("اتصال به تلگرام در دسترس نیست؛ کمی بعد دوباره امتحان کن.")
    return _mt


def channel_ref(row):
    return (int(row["tg_id"]), int(row["access_hash"]))


def bot_chat_id(tg_id):
    """The MTProto channel id this table stores, as the Bot API wants it.

    Everything here speaks MTProto, where a channel is a bare positive id.
    The Bot API writes the same channel as -100 followed by that id and
    answers «chat not found» to anything else — which is exactly how a
    recognised song could be fetched, tagged and then never posted.
    """
    s = str(tg_id).strip()
    if s.startswith("-"):
        return int(s)                    # already a Bot-API id
    return int("-100" + s)


def link_channel(user_id, chat_ref, role=None):
    """Register a channel for a user. `chat_ref` is a Bot-API chat id, a
    username, or a t.me link. Membership is confirmed with Telegram before
    anything is written — a link this table holds is a link Telegram agreed to.

    `role` may only be passed by a caller that already has Telegram's word for
    it. There is exactly one: the my_chat_member update, where Telegram itself
    reports that this user just promoted the bot in this channel. Passing a
    role from anywhere else would skip the check that IS the privacy model.
    """
    mt = _require_mt()
    ref = _normalize_ref(chat_ref)
    try:
        info = mt.channel_info(ref)
    except Exception as exc:
        raise MusicError("کانال پیدا نشد یا ربات به آن دسترسی ندارد: %s"
                         % str(exc)[:120])
    if not info.get("broadcast"):
        raise MusicError("این یک کانال نیست. ربات را در یک کانال ادمین کن.")
    tgref = (info["id"], info["access_hash"])
    if role is None:
        try:
            role = mt.channel_role(tgref, user_id)
        except Exception as exc:
            # Asking failed. That is not an answer, and it must never be
            # recorded as one.
            raise MusicError("بررسی عضویت در کانال ممکن نشد: %s" % str(exc)[:120])
        if not role:
            raise MusicError("تو عضو این کانال نیستی، پس نمی‌تواند به "
                             "کتابخانه‌ات اضافه شود.")
    conn = _db()
    try:
        ts = now_iso()
        conn.execute(
            "INSERT INTO music_channels (tg_id, access_hash, title, username,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(tg_id) DO UPDATE SET access_hash=excluded.access_hash,"
            " title=excluded.title, username=excluded.username, updated_at=?",
            (info["id"], str(info["access_hash"]), info["title"],
             info["username"], ts, ts, ts))
        row = conn.execute("SELECT id FROM music_channels WHERE tg_id=?",
                           (info["id"],)).fetchone()
        cid = row["id"]
        conn.execute(
            "INSERT INTO music_channel_links (channel_id, user_id, role,"
            " verified_at, created_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(channel_id, user_id) DO UPDATE SET role=excluded.role,"
            " verified_at=excluded.verified_at",
            (cid, int(user_id), role, ts, ts))
        conn.commit()
    finally:
        conn.close()
    return {"channel_id": cid, "title": info["title"], "role": role,
            "username": info["username"]}


def _normalize_ref(chat_ref):
    if isinstance(chat_ref, (tuple, list)):
        return (int(chat_ref[0]), int(chat_ref[1]))
    s = str(chat_ref).strip()
    if re.fullmatch(r"-?\d+", s):
        return (int(s), 0)
    s = re.sub(r"^https?://(t\.me|telegram\.me)/", "", s, flags=re.IGNORECASE)
    return s.lstrip("@").split("/")[0]


def unlink_channel(user_id, channel_id):
    """Remove a channel from ONE user's library. The channel and its tracks
    stay for anybody else who linked it; only this user's view of it goes."""
    conn = _db()
    try:
        conn.execute("DELETE FROM music_channel_links WHERE channel_id=? AND user_id=?",
                     (int(channel_id), int(user_id)))
        conn.commit()
    finally:
        conn.close()


def user_channels(user_id):
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT c.*, l.role, l.verified_at,"
            " (SELECT COUNT(*) FROM music_tracks t WHERE t.channel_id=c.id) AS tracks"
            " FROM music_channels c JOIN music_channel_links l ON l.channel_id=c.id"
            " WHERE l.user_id=? ORDER BY c.title COLLATE NOCASE",
            (int(user_id),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _user_channel_ids(conn, user_id):
    return [r["channel_id"] for r in conn.execute(
        "SELECT channel_id FROM music_channel_links WHERE user_id=?",
        (int(user_id),)).fetchall()]


def user_owns_track(user_id, track_id):
    """The gate every read of actual audio goes through."""
    conn = _db()
    try:
        row = conn.execute(
            "SELECT t.* FROM music_tracks t"
            " JOIN music_channel_links l ON l.channel_id = t.channel_id"
            " WHERE t.id=? AND l.user_id=?",
            (int(track_id), int(user_id))).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def reverify_channel(user_id, channel_id):
    """Re-ask Telegram whether the user still belongs. Leaving a channel must
    take its music with it — but only on a clear NO, never on a failure to ask.
    Returns (still_linked, role_or_reason)."""
    mt = _require_mt()
    conn = _db()
    try:
        row = conn.execute(
            "SELECT c.* FROM music_channels c JOIN music_channel_links l"
            " ON l.channel_id=c.id WHERE c.id=? AND l.user_id=?",
            (int(channel_id), int(user_id))).fetchone()
    finally:
        conn.close()
    if not row:
        return False, "not linked"
    try:
        role = mt.channel_role(channel_ref(row), user_id)
    except Exception as exc:
        return True, "unverified: %s" % str(exc)[:80]
    if not role:
        unlink_channel(user_id, channel_id)
        return False, "left channel"
    conn = _db()
    try:
        conn.execute("UPDATE music_channel_links SET role=?, verified_at=?"
                     " WHERE channel_id=? AND user_id=?",
                     (role, now_iso(), int(channel_id), int(user_id)))
        conn.commit()
    finally:
        conn.close()
    return True, role


# ---------------------------------------------------------------------------
# Sync: walking a channel's message ids
# ---------------------------------------------------------------------------

def upsert_track(conn, channel_id, raw):
    """One Telegram audio message -> one track row. Idempotent."""
    disp = display_fields(raw)
    ts = now_iso()
    conn.execute(
        "INSERT INTO music_tracks (channel_id, message_id, title, artist,"
        " duration, file_name, mime, size_bytes, caption, posted_at, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(channel_id, message_id) DO UPDATE SET"
        " duration=excluded.duration, size_bytes=excluded.size_bytes,"
        " mime=excluded.mime",
        (int(channel_id), int(raw["message_id"]), disp["title"], disp["artist"],
         int(raw.get("duration") or 0), raw.get("file_name") or "",
         raw.get("mime") or "audio/mpeg", int(raw.get("size") or 0),
         raw.get("caption") or "", raw.get("date") or "", ts))
    row = conn.execute(
        "SELECT id FROM music_tracks WHERE channel_id=? AND message_id=?",
        (int(channel_id), int(raw["message_id"]))).fetchone()
    return row["id"] if row else None


def sync_channel(channel_id, full=False, on_progress=None):
    """Walk the channel's message ids and record every audio file found.

    Bots cannot page history, so this is a walk: batches of ids, stopping only
    after several consecutive batches that hold nothing at all. `full=True`
    restarts from id 1 — the way to pick up a song posted into a gap the last
    walk had already passed.
    """
    mt = _require_mt()
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM music_channels WHERE id=?",
                           (int(channel_id),)).fetchone()
        if not row:
            raise MusicError("کانال پیدا نشد.")
        ref = channel_ref(row)
        start = 1 if full else max(1, int(row["sync_cursor"]) + 1)
        conn.execute("UPDATE music_channels SET sync_state='running', sync_error=''"
                     " WHERE id=?", (int(channel_id),))
        conn.commit()
    finally:
        conn.close()

    added = updated = 0
    cursor = start - 1
    empty_streak = 0
    highest_seen = start - 1
    try:
        for _ in range(SYNC_MAX_BATCHES):
            ids = list(range(cursor + 1, cursor + 1 + SYNC_BATCH))
            got = mt.channel_messages(ref, ids)
            conn = _db()
            try:
                for raw in got["audio"]:
                    before = conn.execute(
                        "SELECT id FROM music_tracks WHERE channel_id=? AND message_id=?",
                        (int(channel_id), raw["message_id"])).fetchone()
                    upsert_track(conn, channel_id, raw)
                    if before:
                        updated += 1
                    else:
                        added += 1
                conn.commit()
            finally:
                conn.close()
            if got["present"]:
                empty_streak = 0
                highest_seen = max(highest_seen, max(got["present"]))
            else:
                empty_streak += 1
            cursor += SYNC_BATCH
            if on_progress:
                on_progress({"scanned": cursor, "added": added})
            if empty_streak >= SYNC_EMPTY_STREAK:
                break
    except Exception as exc:
        conn = _db()
        try:
            conn.execute("UPDATE music_channels SET sync_state='error', sync_error=?"
                         " WHERE id=?", (str(exc)[:300], int(channel_id)))
            conn.commit()
        finally:
            conn.close()
        raise

    conn = _db()
    try:
        # The cursor stops at the last id actually seen, not at the far end of
        # the empty run: resuming from the void would skip everything posted
        # while we were away.
        conn.execute(
            "UPDATE music_channels SET sync_cursor=?, sync_state='idle',"
            " last_sync_at=?, sync_error='' WHERE id=?",
            (max(highest_seen, 0), now_iso(), int(channel_id)))
        conn.commit()
    finally:
        conn.close()
    return {"added": added, "updated": updated, "cursor": highest_seen}


def ingest_post(tg_chat_id, message_id):
    """A single new channel post, from the bot's live update stream."""
    mt = _require_mt()
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM music_channels WHERE tg_id=?",
                           (mt._to_channel_id(tg_chat_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    got = mt.channel_messages(channel_ref(row), [int(message_id)])
    if not got["audio"]:
        return None
    conn = _db()
    try:
        tid = upsert_track(conn, row["id"], got["audio"][0])
        conn.execute("UPDATE music_channels SET sync_cursor=MAX(sync_cursor,?),"
                     " updated_at=? WHERE id=?",
                     (int(message_id), now_iso(), row["id"]))
        conn.commit()
    finally:
        conn.close()
    return tid


# ---------------------------------------------------------------------------
# Tags + cover art, filled in behind the library
# ---------------------------------------------------------------------------

_ENRICH_HEAD = 384 * 1024        # covers the tag in almost every file
_ENRICH_MAX = 2 * 1024 * 1024    # and this is as far as we will chase one


# Embedded artwork is full-resolution: the covers on the live channel are
# 1280x1280 progressive JPEGs of ~800KB each. A list row is 48px. Sending the
# original for every row would cost megabytes per screen on a phone, so each
# cover is also stored once at list size and the big one is kept for Now
# Playing, where it is the whole point.
COVER_THUMB_PX = 320
_COVER_SIZES = {"": "%d.img", "thumb": "%d.thumb"}


def cover_path(track_id, size=""):
    return os.path.join(_data_dir, COVER_DIR,
                        _COVER_SIZES.get(size, _COVER_SIZES[""]) % int(track_id))


def _write_cover(track_id, blob):
    """Store the artwork, plus a list-sized copy when we can make one."""
    with open(cover_path(track_id), "wb") as fh:
        fh.write(blob)
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(blob))
        img.draft("RGB", (COVER_THUMB_PX, COVER_THUMB_PX))   # cheap JPEG downscale
        img = img.convert("RGB")
        img.thumbnail((COVER_THUMB_PX, COVER_THUMB_PX), Image.LANCZOS)
        img.save(cover_path(track_id, "thumb"), "JPEG", quality=82, optimize=True)
    except Exception:
        # No thumbnail is not a failure — the route falls back to the original,
        # which is merely large, not broken.
        pass


def audio_path(track_id, mime="audio/mpeg"):
    ext = {"audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a",
           "audio/flac": "flac", "audio/ogg": "ogg"}.get(mime, "bin")
    return os.path.join(_data_dir, AUDIO_DIR, "%d.%s" % (int(track_id), ext))


def enrich_track(track_id):
    """Read one track's ID3 tag out of Telegram and fill in album + cover."""
    mt = _require_mt()
    conn = _db()
    try:
        row = conn.execute(
            "SELECT t.*, c.tg_id, c.access_hash FROM music_tracks t"
            " JOIN music_channels c ON c.id=t.channel_id WHERE t.id=?",
            (int(track_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    ref = (int(row["tg_id"]), int(row["access_hash"]))
    want = min(_ENRICH_HEAD, max(4096, int(row["size_bytes"] or 0)))
    head = mt.document_chunk(ref, row["message_id"], 0, want)
    parsed = parse_id3(head)
    if not parsed["complete"] and len(head) < _ENRICH_MAX:
        bigger = min(_ENRICH_MAX, max(4096, int(row["size_bytes"] or 0)))
        if bigger > len(head):
            head = mt.document_chunk(ref, row["message_id"], 0, bigger)
            parsed = parse_id3(head)

    tags = parsed["tags"]
    fields, params = [], []
    title = clean_name(tags.get("title"))
    artist = clean_name(tags.get("artist") or tags.get("album_artist"))
    # Compared against the title this track will actually carry, which is the
    # tag's when it has one and the stored one otherwise.
    album = clean_album(tags.get("album"), title or row["title"])
    if album:
        fields.append("album=?")
        params.append(album[:160])
    if artist and (not row["artist"] or row["artist"] == UNKNOWN_ARTIST):
        fields.append("artist=?")
        params.append(artist[:160])
    if title and not clean_name(row["title"]):
        fields.append("title=?")
        params.append(title[:200])
    if tags.get("year"):
        fields.append("year=?")
        params.append(str(tags["year"])[:10])
    m = re.match(r"\d+", str(tags.get("track_no") or ""))
    if m:
        fields.append("track_no=?")
        params.append(int(m.group()))

    cover_state = "none"
    if parsed["cover"]:
        try:
            _write_cover(track_id, parsed["cover"])
            cover_state = "ok"
        except OSError:
            cover_state = "error"
    elif not parsed["complete"]:
        cover_state = "pending"          # the tag outran us; try again later
    fields.append("cover_state=?")
    params.append(cover_state)
    fields.append("tags_state=?")
    params.append("ok" if parsed["complete"] else "partial")
    params.append(int(track_id))

    conn = _db()
    try:
        conn.execute("UPDATE music_tracks SET %s WHERE id=?" % ", ".join(fields),
                     params)
        conn.commit()
    finally:
        conn.close()
    return {"cover": cover_state, "tags": tags}


def pending_enrichment(limit=20):
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT id FROM music_tracks WHERE tags_state='pending'"
            " ORDER BY id LIMIT ?", (int(limit),)).fetchall()
        return [r["id"] for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Reading the library
# ---------------------------------------------------------------------------

_TRACK_COLS = ("t.id, t.channel_id, t.message_id, t.title, t.artist, t.album,"
               " t.track_no, t.year, t.duration, t.file_name, t.mime,"
               " t.size_bytes, t.posted_at, t.cover_state")


def _track_dict(row, favs, dls, pinned_tracks):
    d = dict(row)
    dl = dls.get(d["id"]) or {}
    d["favorite"] = d["id"] in favs
    d["pinned"] = d["id"] in pinned_tracks
    d["download_state"] = dl.get("state", "none")
    d["downloaded"] = d["download_state"] == "ready"
    d["downloading"] = d["download_state"] in ("queued", "running")
    d["download_bytes"] = int(dl.get("bytes_done") or 0)
    d["download_total"] = int(dl.get("total_bytes") or d.get("size_bytes") or 0)
    d["download_error"] = dl.get("error") or ""
    d["download_progress"] = (min(100, int(d["download_bytes"] * 100 /
                                 max(1, d["download_total"])))
                              if d["downloading"] else
                              (100 if d["downloaded"] else 0))
    d["has_cover"] = d.get("cover_state") == "ok"
    d["album"] = d.get("album") or UNKNOWN_ALBUM
    d["artist"] = d.get("artist") or UNKNOWN_ARTIST
    return d


def _user_sets(conn, user_id, device_id=None):
    favs = {r["track_id"] for r in conn.execute(
        "SELECT track_id FROM music_favorites WHERE user_id=?", (user_id,))}
    # Downloads are the one thing on this screen that is NOT a fact about the
    # person: a song is downloaded onto a device, so the Downloaded folder is
    # the answer for the device that is asking.
    dl_where, dl_args = "user_id=?", [user_id]
    if device_id is not None:
        dl_where += " AND device_id=?"
        dl_args.append(clean_device_id(device_id))
    dls = {r["track_id"]: dict(r) for r in conn.execute(
        "SELECT track_id, state, bytes_done, total_bytes, error"
        " FROM music_downloads WHERE %s" % dl_where, dl_args)}
    pins = [dict(r) for r in conn.execute(
        "SELECT kind, item_key FROM music_pins WHERE user_id=?"
        " ORDER BY created_at DESC", (user_id,))]
    pref = conn.execute(
        "SELECT theme, lang, resume_track, resume_at FROM music_preferences"
        " WHERE user_id=?", (user_id,)).fetchone()
    settings = {
        "theme": pref["theme"] if pref else "dark",
        "lang": (pref["lang"] if pref else "") or DEFAULT_LANG,
        "resume_track": int(pref["resume_track"]) if pref else 0,
        "resume_at": float(pref["resume_at"]) if pref else 0.0,
    }
    if settings["lang"] not in LANGS:
        settings["lang"] = DEFAULT_LANG
    return favs, dls, pins, settings


def library(user_id, limit=5000, device_id=None):
    """Everything the mini app needs to draw itself, in one round trip."""
    user_id = int(user_id)
    conn = _db()
    try:
        cids = _user_channel_ids(conn, user_id)
        favs, dls, pins, settings = _user_sets(conn, user_id, device_id)
        pin_payload = {
            "tracks": [int(p["item_key"]) for p in pins
                       if p["kind"] == "track" and p["item_key"].isdigit()],
            "albums": [p["item_key"] for p in pins if p["kind"] == "album"],
        }
        if not cids:
            return {"tracks": [], "channels": [], "playlists": [],
                    "recent": [], "favorites": [], "pins": pin_payload,
                    "settings": settings}
        marks = ",".join("?" * len(cids))
        rows = conn.execute(
            "SELECT %s FROM music_tracks t WHERE t.channel_id IN (%s)"
            " ORDER BY t.posted_at DESC, t.id DESC LIMIT ?"
            % (_TRACK_COLS, marks), cids + [int(limit)]).fetchall()
        pinned_tracks = set(pin_payload["tracks"])
        tracks = [_track_dict(r, favs, dls, pinned_tracks) for r in rows]
        playlists = [dict(r) for r in conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM music_playlist_tracks pt"
            " WHERE pt.playlist_id=p.id) AS tracks FROM music_playlists p"
            " WHERE p.user_id=? ORDER BY p.updated_at DESC", (user_id,))]
        for p in playlists:
            p["track_ids"] = [r["track_id"] for r in conn.execute(
                "SELECT track_id FROM music_playlist_tracks WHERE playlist_id=?"
                " ORDER BY position, added_at", (p["id"],))]
        recent = [r["track_id"] for r in conn.execute(
            "SELECT track_id, MAX(played_at) AS last FROM music_plays"
            " WHERE user_id=? GROUP BY track_id ORDER BY last DESC LIMIT 40",
            (user_id,))]
    finally:
        conn.close()
    return {
        "tracks": tracks,
        "channels": user_channels(user_id),
        "playlists": playlists,
        "recent": recent,
        "favorites": sorted(favs),
        "pins": pin_payload,
        "settings": settings,
    }


def album_pin_key(album, artist):
    return json.dumps([str(album or ""), str(artist or "")],
                      ensure_ascii=False, separators=(",", ":"))


def set_pin(user_id, kind, item_key, on):
    """Pin one owned track or one album visible in this user's library."""
    user_id = int(user_id)
    kind = str(kind or "")
    if kind == "track":
        item_key = str(int(item_key))
        if not user_owns_track(user_id, int(item_key)):
            raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    elif kind == "album":
        try:
            album, artist = json.loads(str(item_key))
        except (TypeError, ValueError):
            raise MusicError("آلبوم معتبر نیست.")
        item_key = album_pin_key(album, artist)
        if not any(t["album"] == album and t["artist"] == artist
                   for t in library(user_id)["tracks"]):
            raise MusicError("این آلبوم در کتابخانهٔ تو نیست.")
    else:
        raise MusicError("نوع پین معتبر نیست.")
    conn = _db()
    try:
        if on:
            conn.execute("INSERT OR IGNORE INTO music_pins"
                         " (user_id, kind, item_key, created_at) VALUES (?,?,?,?)",
                         (user_id, kind, item_key, now_iso()))
        else:
            conn.execute("DELETE FROM music_pins WHERE user_id=? AND kind=?"
                         " AND item_key=?", (user_id, kind, item_key))
        conn.commit()
    finally:
        conn.close()
    return bool(on)


def _current_preferences(conn, user_id):
    row = conn.execute(
        "SELECT theme, lang FROM music_preferences WHERE user_id=?",
        (int(user_id),)).fetchone()
    return {
        "theme": (row["theme"] if row else "") or "dark",
        "lang": (row["lang"] if row else "") or DEFAULT_LANG,
    }


def set_preferences(user_id, theme=None, lang=None):
    """Write only what was actually sent.

    Theme and language are two independent switches on the same settings
    screen, so a request that changes one must not silently reset the other
    back to its default.
    """
    conn = _db()
    try:
        current = _current_preferences(conn, user_id)
        if theme is not None:
            theme = str(theme)
            if theme not in ("dark", "light", "system"):
                raise MusicError("حالت نمایش معتبر نیست.")
            current["theme"] = theme
        if lang is not None:
            lang = str(lang)
            if lang not in LANGS:
                raise MusicError("زبان معتبر نیست.")
            current["lang"] = lang
        conn.execute(
            "INSERT INTO music_preferences (user_id, theme, lang, updated_at)"
            " VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET"
            " theme=excluded.theme, lang=excluded.lang,"
            " updated_at=excluded.updated_at",
            (int(user_id), current["theme"], current["lang"], now_iso()))
        conn.commit()
    finally:
        conn.close()
    return current


def set_resume_point(user_id, track_id, position):
    """Remember where a song was left, so «Continue» continues.

    Called on pause, on track change and while the page is being hidden, so
    the number that survives is the one the listener actually stopped at.
    """
    user_id = int(user_id)
    try:
        track_id = int(track_id or 0)
        position = max(0.0, float(position or 0.0))
    except (TypeError, ValueError):
        raise MusicError("موقعیت پخش معتبر نیست.")
    if track_id and not user_owns_track(user_id, track_id):
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    conn = _db()
    try:
        current = _current_preferences(conn, user_id)
        conn.execute(
            "INSERT INTO music_preferences"
            " (user_id, theme, lang, resume_track, resume_at, resume_saved_at,"
            "  updated_at) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(user_id) DO UPDATE SET"
            " resume_track=excluded.resume_track,"
            " resume_at=excluded.resume_at,"
            " resume_saved_at=excluded.resume_saved_at",
            (user_id, current["theme"], current["lang"], track_id, position,
             now_iso(), now_iso()))
        conn.commit()
    finally:
        conn.close()
    return {"track_id": track_id, "position": position}


# The play WINDOW. Big enough that a month of listening is still a real time
# series for the admin screen, small enough that it is never a table anybody
# has to think about: at these volumes it is a few hundred kilobytes.
PLAYS_WINDOW_PER_USER = 5000


def record_play(user_id, track_id):
    if not user_owns_track(user_id, track_id):
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    conn = _db()
    try:
        stamp = now_iso()
        conn.execute("INSERT INTO music_plays (user_id, track_id, played_at)"
                     " VALUES (?,?,?)", (int(user_id), int(track_id), stamp))
        # …and the tally that outlives the trim.
        conn.execute(
            "INSERT INTO music_play_totals (user_id, track_id, plays,"
            " first_at, last_at) VALUES (?,?,1,?,?)"
            " ON CONFLICT(user_id, track_id) DO UPDATE SET"
            "   plays = plays + 1, last_at = excluded.last_at",
            (int(user_id), int(track_id), stamp, stamp))
        # A play history is for «recently played», not for keeping forever.
        conn.execute(
            "DELETE FROM music_plays WHERE user_id=? AND id NOT IN ("
            " SELECT id FROM music_plays WHERE user_id=? ORDER BY id DESC LIMIT ?)",
            (int(user_id), int(user_id), PLAYS_WINDOW_PER_USER))
        conn.commit()
    finally:
        conn.close()


def set_favorite(user_id, track_id, on):
    if not user_owns_track(user_id, track_id):
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    conn = _db()
    try:
        if on:
            conn.execute("INSERT OR IGNORE INTO music_favorites (user_id,"
                         " track_id, created_at) VALUES (?,?,?)",
                         (int(user_id), int(track_id), now_iso()))
        else:
            conn.execute("DELETE FROM music_favorites WHERE user_id=? AND track_id=?",
                         (int(user_id), int(track_id)))
        conn.commit()
    finally:
        conn.close()
    return bool(on)


# ---------------------------------------------------------------------------
# Many songs at once
# ---------------------------------------------------------------------------
# Selecting forty songs and favouriting them must not be forty HTTP requests
# and forty SQLite connections. Every bulk route below opens ONE connection,
# checks ownership of the whole set in ONE query, and commits once — which
# also means the write lock this box shares with everything else is taken for
# a few milliseconds rather than held open forty times in a row.
# Note the ownership rule: a bulk call is never a way to touch a track the
# caller could not touch one at a time. Ids that are not theirs are dropped,
# silently and individually, exactly as if they had never been sent.

BULK_MAX = 500


def clean_track_ids(track_ids, cap=BULK_MAX):
    """Whatever the app sent, reduced to a sane list of distinct ids."""
    out, seen = [], set()
    if isinstance(track_ids, (str, bytes)) or not isinstance(track_ids, (list, tuple)):
        return out
    for raw in track_ids:
        try:
            tid = int(raw)
        except (TypeError, ValueError):
            continue
        if tid in seen:
            continue
        seen.add(tid)
        out.append(tid)
        if len(out) >= cap:
            break
    return out


def _owned_ids(conn, user_id, ids):
    """The subset of `ids` this user really has, in the order they were sent."""
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT t.id AS id FROM music_tracks t"
        " JOIN music_channel_links l ON l.channel_id = t.channel_id"
        " WHERE l.user_id=? AND t.id IN (%s)" % marks,
        [int(user_id)] + [int(i) for i in ids]).fetchall()
    have = {int(r["id"]) for r in rows}
    return [i for i in ids if i in have]


def set_favorites(user_id, track_ids, on):
    """Favourite (or un-favourite) a whole selection. Returns what was applied."""
    ids = clean_track_ids(track_ids)
    conn = _db()
    try:
        ids = _owned_ids(conn, user_id, ids)
        if ids:
            ts = now_iso()
            if on:
                conn.executemany(
                    "INSERT OR IGNORE INTO music_favorites (user_id, track_id,"
                    " created_at) VALUES (?,?,?)",
                    [(int(user_id), i, ts) for i in ids])
            else:
                conn.executemany(
                    "DELETE FROM music_favorites WHERE user_id=? AND track_id=?",
                    [(int(user_id), i) for i in ids])
            conn.commit()
    finally:
        conn.close()
    return ids


def set_track_pins(user_id, track_ids, on):
    """Pin (or unpin) a whole selection of songs. Returns what was applied."""
    ids = clean_track_ids(track_ids)
    conn = _db()
    try:
        ids = _owned_ids(conn, user_id, ids)
        if ids:
            ts = now_iso()
            if on:
                conn.executemany(
                    "INSERT OR IGNORE INTO music_pins (user_id, kind, item_key,"
                    " created_at) VALUES (?,'track',?,?)",
                    [(int(user_id), str(i), ts) for i in ids])
            else:
                conn.executemany(
                    "DELETE FROM music_pins WHERE user_id=? AND kind='track'"
                    " AND item_key=?", [(int(user_id), str(i)) for i in ids])
            conn.commit()
    finally:
        conn.close()
    return ids


def playlist_add_many(user_id, playlist_id, track_ids):
    """Append a selection to a playlist, keeping the order it was sent in.

    Songs already in the playlist are left exactly where they are — an add is
    never allowed to reshuffle a list somebody arranged.
    """
    ids = clean_track_ids(track_ids)
    conn = _db()
    try:
        _own_playlist(conn, user_id, playlist_id)
        ids = _owned_ids(conn, user_id, ids)
        if not ids:
            return []
        present = {int(r["track_id"]) for r in conn.execute(
            "SELECT track_id FROM music_playlist_tracks WHERE playlist_id=?",
            (int(playlist_id),))}
        fresh = [i for i in ids if i not in present]
        if fresh:
            nxt = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS n FROM"
                " music_playlist_tracks WHERE playlist_id=?",
                (int(playlist_id),)).fetchone()["n"]
            ts = now_iso()
            conn.executemany(
                "INSERT OR IGNORE INTO music_playlist_tracks (playlist_id,"
                " track_id, position, added_at) VALUES (?,?,?,?)",
                [(int(playlist_id), tid, nxt + n, ts)
                 for n, tid in enumerate(fresh)])
        conn.execute("UPDATE music_playlists SET updated_at=? WHERE id=?",
                     (now_iso(), int(playlist_id)))
        conn.commit()
        return fresh
    finally:
        conn.close()


def playlist_remove_many(user_id, playlist_id, track_ids):
    """Take a selection out of a playlist. Returns what was asked for."""
    ids = clean_track_ids(track_ids)
    conn = _db()
    try:
        _own_playlist(conn, user_id, playlist_id)
        if ids:
            conn.executemany(
                "DELETE FROM music_playlist_tracks WHERE playlist_id=?"
                " AND track_id=?", [(int(playlist_id), i) for i in ids])
            conn.execute("UPDATE music_playlists SET updated_at=? WHERE id=?",
                         (now_iso(), int(playlist_id)))
            conn.commit()
        return ids
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------

def create_playlist(user_id, name):
    name = (name or "").strip()[:80]
    if not name:
        raise MusicError("برای پلی‌لیست یک نام بنویس.")
    conn = _db()
    try:
        ts = now_iso()
        cur = conn.execute("INSERT INTO music_playlists (user_id, name,"
                           " created_at, updated_at) VALUES (?,?,?,?)",
                           (int(user_id), name, ts, ts))
        conn.commit()
        return {"id": cur.lastrowid, "name": name, "tracks": 0, "track_ids": []}
    finally:
        conn.close()


def _own_playlist(conn, user_id, playlist_id):
    row = conn.execute("SELECT * FROM music_playlists WHERE id=? AND user_id=?",
                       (int(playlist_id), int(user_id))).fetchone()
    if not row:
        raise MusicError("پلی‌لیست پیدا نشد.")
    return row


def rename_playlist(user_id, playlist_id, name):
    name = (name or "").strip()[:80]
    if not name:
        raise MusicError("برای پلی‌لیست یک نام بنویس.")
    conn = _db()
    try:
        _own_playlist(conn, user_id, playlist_id)
        conn.execute("UPDATE music_playlists SET name=?, updated_at=? WHERE id=?",
                     (name, now_iso(), int(playlist_id)))
        conn.commit()
    finally:
        conn.close()
    return name


def delete_playlist(user_id, playlist_id):
    conn = _db()
    try:
        _own_playlist(conn, user_id, playlist_id)
        conn.execute("DELETE FROM music_playlist_tracks WHERE playlist_id=?",
                     (int(playlist_id),))
        conn.execute("DELETE FROM music_playlists WHERE id=?", (int(playlist_id),))
        conn.commit()
    finally:
        conn.close()


def playlist_add(user_id, playlist_id, track_id):
    if not user_owns_track(user_id, track_id):
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    conn = _db()
    try:
        _own_playlist(conn, user_id, playlist_id)
        nxt = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 AS n FROM"
                           " music_playlist_tracks WHERE playlist_id=?",
                           (int(playlist_id),)).fetchone()["n"]
        conn.execute("INSERT OR IGNORE INTO music_playlist_tracks (playlist_id,"
                     " track_id, position, added_at) VALUES (?,?,?,?)",
                     (int(playlist_id), int(track_id), nxt, now_iso()))
        conn.execute("UPDATE music_playlists SET updated_at=? WHERE id=?",
                     (now_iso(), int(playlist_id)))
        conn.commit()
    finally:
        conn.close()


def playlist_remove(user_id, playlist_id, track_id):
    conn = _db()
    try:
        _own_playlist(conn, user_id, playlist_id)
        conn.execute("DELETE FROM music_playlist_tracks WHERE playlist_id=?"
                     " AND track_id=?", (int(playlist_id), int(track_id)))
        conn.execute("UPDATE music_playlists SET updated_at=? WHERE id=?",
                     (now_iso(), int(playlist_id)))
        conn.commit()
    finally:
        conn.close()


def playlist_reorder(user_id, playlist_id, track_ids):
    conn = _db()
    try:
        _own_playlist(conn, user_id, playlist_id)
        for pos, tid in enumerate(track_ids):
            conn.execute("UPDATE music_playlist_tracks SET position=? WHERE"
                         " playlist_id=? AND track_id=?",
                         (pos, int(playlist_id), int(tid)))
        conn.execute("UPDATE music_playlists SET updated_at=? WHERE id=?",
                     (now_iso(), int(playlist_id)))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Permanent track deletion
# ---------------------------------------------------------------------------

def delete_track(user_id, track_id):
    """Delete one song from Telegram first, then remove all of its metadata.

    Seeing a channel is intentionally a weaker permission than destroying one
    of its posts.  The stored role is only a hint; Telegram is asked again at
    deletion time and only a current creator/admin may proceed.  Most
    importantly, the local transaction happens *after* Telegram confirms the
    post deletion, so a network or permission failure never leaves a phantom
    success in the app.
    """
    try:
        user_id, track_id = int(user_id), int(track_id)
    except (TypeError, ValueError):
        raise MusicError("شناسهٔ آهنگ معتبر نیست.")

    conn = _db()
    try:
        row = conn.execute(
            "SELECT t.*, c.tg_id, c.access_hash, l.role FROM music_tracks t"
            " JOIN music_channels c ON c.id=t.channel_id"
            " JOIN music_channel_links l ON l.channel_id=t.channel_id"
            " WHERE t.id=? AND l.user_id=?", (track_id, user_id)).fetchone()
    finally:
        conn.close()
    if not row:
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")

    mt = _require_mt()
    ref = (int(row["tg_id"]), int(row["access_hash"]))
    try:
        role = mt.channel_role(ref, user_id)
    except Exception as exc:
        raise MusicError("بررسی دسترسی حذف در تلگرام ممکن نشد: %s"
                         % str(exc)[:120])
    if role not in ("creator", "admin"):
        raise MusicError("فقط سازنده یا ادمین کانال می‌تواند این آهنگ را حذف کند.")

    try:
        deleted = mt.delete_channel_message(ref, row["message_id"])
    except Exception as exc:
        raise MusicError("حذف آهنگ از کانال انجام نشد: %s" % str(exc)[:120])
    if not deleted:
        raise MusicError("تلگرام حذف آهنگ از کانال را تأیید نکرد.")

    display_album = row["album"] or UNKNOWN_ALBUM
    display_artist = row["artist"] or UNKNOWN_ARTIST
    album_key = album_pin_key(display_album, display_artist)
    conn = _db()
    try:
        playlist_ids = [r["playlist_id"] for r in conn.execute(
            "SELECT DISTINCT playlist_id FROM music_playlist_tracks WHERE track_id=?",
            (track_id,)).fetchall()]
        conn.execute("DELETE FROM music_playlist_tracks WHERE track_id=?", (track_id,))
        for playlist_id in playlist_ids:
            conn.execute("UPDATE music_playlists SET updated_at=? WHERE id=?",
                         (now_iso(), playlist_id))
        conn.execute("DELETE FROM music_favorites WHERE track_id=?", (track_id,))
        conn.execute("DELETE FROM music_pins WHERE kind='track' AND item_key=?",
                     (str(track_id),))
        # Keep an album pin only for people who can still see another track
        # from that album.  The same album may exist in somebody else's
        # channel; that must not leave an invisible pin in this user's data.
        conn.execute(
            "DELETE FROM music_pins WHERE kind='album' AND item_key=?"
            " AND NOT EXISTS (SELECT 1 FROM music_tracks t2"
            " JOIN music_channel_links l2 ON l2.channel_id=t2.channel_id"
            " WHERE t2.id<>? AND l2.user_id=music_pins.user_id"
            " AND COALESCE(NULLIF(t2.album,''),?)=?"
            " AND COALESCE(NULLIF(t2.artist,''),?)=?)",
            (album_key, track_id, UNKNOWN_ALBUM, display_album,
             UNKNOWN_ARTIST, display_artist))
        conn.execute("DELETE FROM music_plays WHERE track_id=?", (track_id,))
        conn.execute("DELETE FROM music_downloads WHERE track_id=?", (track_id,))
        conn.execute("UPDATE music_preferences SET resume_track=0, resume_at=0,"
                     " resume_saved_at=? WHERE resume_track=?", (now_iso(), track_id))
        conn.execute("DELETE FROM music_tracks WHERE id=?", (track_id,))
        conn.commit()
    finally:
        conn.close()

    # Cached server-side copies are derivatives of the Telegram post and must
    # disappear with it.  Each candidate is scoped to this numeric track id.
    for path in (cover_path(track_id), cover_path(track_id, "thumb")):
        try:
            os.unlink(path)
        except OSError:
            pass
    audio_dir = os.path.join(_data_dir, AUDIO_DIR)
    prefix = "%d." % track_id
    try:
        for name in os.listdir(audio_dir):
            if name.startswith(prefix):
                try:
                    os.unlink(os.path.join(audio_dir, name))
                except OSError:
                    pass
    except OSError:
        pass
    return {"id": track_id, "channel_id": int(row["channel_id"]),
            "message_id": int(row["message_id"])}


# ---------------------------------------------------------------------------
# Playback bytes
# ---------------------------------------------------------------------------

class TrackReader(object):
    """One song, opened once, read as many times as the response needs.

    A playing browser asks for a range, then another, then re-asks from the
    top every time it is paused and resumed. Each of those used to re-run the
    permission check and the channel lookup for EVERY 512KB — two fresh SQLite
    connections per chunk, measured at ~10ms each when the database is idle
    and unbounded when any other part of the system happens to be writing.
    That is the audio path; it must not queue behind a work-tracker save.
    """

    def __init__(self, user_id, track_id):
        row = user_owns_track(user_id, track_id)
        if not row:
            raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
        self.user_id = int(user_id)
        self.track_id = int(track_id)
        self.mime = row["mime"] or "audio/mpeg"
        self.size = int(row["size_bytes"] or 0)
        self.message_id = row["message_id"]
        self.local = audio_path(track_id, self.mime)
        self.channel = None
        if not os.path.exists(self.local):
            conn = _db()
            try:
                ch = conn.execute(
                    "SELECT tg_id, access_hash FROM music_channels WHERE id=?",
                    (row["channel_id"],)).fetchone()
            finally:
                conn.close()
            if not ch:
                raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
            self.channel = (int(ch["tg_id"]), int(ch["access_hash"]))

    def read(self, start, length):
        if os.path.exists(self.local):
            with open(self.local, "rb") as fh:
                fh.seek(int(start))
                return fh.read(int(length))
        if self.channel is None:
            raise MusicError("این آهنگ در دسترس نیست.")
        return _require_mt().document_chunk(self.channel, self.message_id,
                                            start, length)

    def stream(self, start, length, block=DISK_BLOCK):
        """The same bytes as `read`, handed over as they arrive.

        This is the shape a whole song wants. `read` answers one range and
        stops, so a caller writing each range to a socket spends the Telegram
        round trip and the write to the listener one after the other; here the
        two overlap, because the next megabytes are already being fetched
        while the current one is going out.

        Measured on this box, same song (7.06MB, not on our disk), same route:
        a steady 3.4s before, a median of 1.5s after. And with the drain
        deliberately slowed to 1.5MB/s — a phone, which is the case that
        matters — the old shape used 74% of that link and this one uses 93%,
        because the Telegram round trips no longer sit in the gaps.
        """
        start, length = int(start), int(length)
        if length <= 0:
            return
        if os.path.exists(self.local):
            with open(self.local, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    data = fh.read(min(block, left))
                    if not data:
                        return
                    left -= len(data)
                    yield data
            return
        if self.channel is None:
            raise MusicError("این آهنگ در دسترس نیست.")
        for data in _require_mt().document_stream(self.channel, self.message_id,
                                                  start, length):
            yield data


def open_track(user_id, track_id):
    return TrackReader(user_id, track_id)


def read_range(user_id, track_id, start, length):
    """Bytes [start, start+length) of a track the user is allowed to hear.

    Served from this server's disk when the track was downloaded, and read
    straight out of Telegram when it was not — which is what lets a library of
    any size be playable without being stored.
    """
    row = user_owns_track(user_id, track_id)
    if not row:
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    local = audio_path(track_id, row["mime"])
    if os.path.exists(local):
        with open(local, "rb") as fh:
            fh.seek(int(start))
            return fh.read(int(length))
    mt = _require_mt()
    conn = _db()
    try:
        ch = conn.execute("SELECT tg_id, access_hash FROM music_channels WHERE id=?",
                          (row["channel_id"],)).fetchone()
    finally:
        conn.close()
    return mt.document_chunk((int(ch["tg_id"]), int(ch["access_hash"])),
                             row["message_id"], start, length)


def download_usage():
    total = 0
    d = os.path.join(_data_dir, AUDIO_DIR)
    try:
        for name in os.listdir(d):
            try:
                total += os.path.getsize(os.path.join(d, name))
            except OSError:
                pass
    except OSError:
        pass
    return total


# ── Which device is asking ────────────────────────────────────────────────
# A download belongs to (person, device). The device id is minted by the app
# itself and kept in that browser's own storage: it names a phone, so it is
# never allowed to name a PERSON — every query below is still gated on the
# verified user id, and the device id only narrows what that user sees to the
# copy of the app in their hand.

DEVICE_ID_MAX = 64


def clean_device_id(device_id):
    """Whatever the app sent, reduced to something safe to key rows by."""
    text = re.sub(r"[^A-Za-z0-9_.-]", "", str(device_id or ""))
    return text[:DEVICE_ID_MAX]


def claim_orphan_downloads(user_id, device_id):
    """Hand the pre-device downloads to the first device that comes back.

    Rows written before downloads knew about devices carry no device id. They
    are real — somebody did ask for those songs — so they are not thrown away;
    they are given, once, to the first device this user opens the app on after
    the upgrade. Every device that arrives later starts with an honest, empty
    Downloaded folder instead of inheriting another phone's.
    """
    device_id = clean_device_id(device_id)
    if not device_id:
        return 0
    conn = _db()
    try:
        cur = conn.execute(
            "UPDATE OR REPLACE music_downloads SET device_id=?"
            " WHERE user_id=? AND device_id=''",
            (device_id, int(user_id)))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def start_download(user_id, track_id, device_id=""):
    row = user_owns_track(user_id, track_id)
    if not row:
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    if os.path.exists(audio_path(track_id, row["mime"])):
        size = int(row["size_bytes"] or 0)
        _set_download(user_id, track_id, "ready", size, size,
                      device_id=device_id)
        return "ready"
    if download_usage() + int(row["size_bytes"] or 0) > DOWNLOAD_CAP_BYTES:
        raise MusicError("فضای دانلود پر است. چند آهنگ را از حالت دانلود خارج کن.")
    _set_download(user_id, track_id, "queued", 0,
                  int(row["size_bytes"] or 0), device_id=device_id)
    return "queued"


def _set_download(user_id, track_id, state, bytes_done=None,
                  total_bytes=None, error="", device_id=""):
    device_id = clean_device_id(device_id)
    conn = _db()
    try:
        old = conn.execute(
            "SELECT bytes_done, total_bytes FROM music_downloads"
            " WHERE user_id=? AND device_id=? AND track_id=?",
            (int(user_id), device_id, int(track_id))).fetchone()
        done = int(bytes_done if bytes_done is not None
                   else (old["bytes_done"] if old else 0))
        total = int(total_bytes if total_bytes is not None
                    else (old["total_bytes"] if old else 0))
        ts = now_iso()
        conn.execute(
            "INSERT INTO music_downloads (user_id, device_id, track_id, state,"
            " bytes_done, total_bytes, error, updated_at, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(user_id, device_id, track_id) DO UPDATE SET"
            " state=excluded.state, bytes_done=excluded.bytes_done,"
            " total_bytes=excluded.total_bytes,"
            " error=excluded.error, updated_at=excluded.updated_at",
            (int(user_id), device_id, int(track_id), state, done, total,
             str(error or "")[:300], ts, ts))
        conn.commit()
    finally:
        conn.close()


def _update_download(user_id, track_id, state, bytes_done, total_bytes,
                     error="", device_id=""):
    """Update an existing request without resurrecting a cancelled one."""
    conn = _db()
    try:
        cur = conn.execute(
            "UPDATE music_downloads SET state=?, bytes_done=?, total_bytes=?,"
            " error=?, updated_at=? WHERE user_id=? AND device_id=? AND track_id=?",
            (state, int(bytes_done or 0), int(total_bytes or 0),
             str(error or "")[:300], now_iso(), int(user_id),
             clean_device_id(device_id), int(track_id)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def remove_download(user_id, track_id, device_id=""):
    if not user_owns_track(user_id, track_id):
        raise MusicError("این آهنگ در کتابخانهٔ تو نیست.")
    conn = _db()
    try:
        conn.execute("DELETE FROM music_downloads WHERE user_id=?"
                     " AND device_id=? AND track_id=?",
                     (int(user_id), clean_device_id(device_id), int(track_id)))
        others = conn.execute("SELECT COUNT(*) AS n FROM music_downloads"
                              " WHERE track_id=?", (int(track_id),)).fetchone()["n"]
        row = conn.execute("SELECT mime FROM music_tracks WHERE id=?",
                           (int(track_id),)).fetchone()
        conn.commit()
    finally:
        conn.close()
    # The file leaves the disk only when the LAST device that wanted it offline
    # changes its mind.
    if not others and row:
        try:
            os.unlink(audio_path(track_id, row["mime"]))
        except OSError:
            pass


def run_download(user_id, track_id, device_id=""):
    """Fetch a whole track to disk. Called from a worker thread."""
    row = user_owns_track(user_id, track_id)
    if not row:
        return False
    dest = audio_path(track_id, row["mime"])
    # One part file per requester: the same person on two phones can ask for
    # the same song at the same time, and two writers into one .part is a
    # corrupt track.
    tmp = dest + ".%d.%s.part" % (int(user_id), clean_device_id(device_id) or "0")
    size = int(row["size_bytes"] or 0)
    if os.path.exists(dest):
        return _update_download(user_id, track_id, "ready", size, size,
                                device_id=device_id)
    if not _update_download(user_id, track_id, "running", 0, size,
                            device_id=device_id):
        return False
    cancelled = False
    try:
        reader = open_track(user_id, track_id)
        with open(tmp, "wb") as fh:
            got = 0
            # Read ahead over several connections rather than one range at a
            # time: the disk write and the next fetch overlap instead of
            # queueing behind each other.
            blocks = reader.stream(0, size)
            try:
                for data in blocks:
                    fh.write(data)
                    got += len(data)
                    if not _update_download(user_id, track_id, "running", got,
                                            size, device_id=device_id):
                        cancelled = True
                        break
            finally:
                blocks.close()
        if cancelled:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
        if got < size:
            raise MusicError("دانلود ناقص ماند (%d از %d بایت)." % (got, size))
        os.replace(tmp, dest)
    except Exception as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        _update_download(user_id, track_id, "error", 0, size, str(exc),
                         device_id=device_id)
        return False
    ready = _update_download(user_id, track_id, "ready", size, size,
                             device_id=device_id)
    if not ready:
        conn = _db()
        try:
            refs = conn.execute("SELECT COUNT(*) AS n FROM music_downloads"
                                " WHERE track_id=?", (int(track_id),)).fetchone()["n"]
        finally:
            conn.close()
        if not refs:
            try:
                os.unlink(dest)
            except OSError:
                pass
    return ready


def download_statuses(user_id, track_id=None, device_id=None):
    """Visible progress for downloads belonging to one verified user.

    `device_id` narrows that to the one device asking, which is what the app
    always does. It is optional so that a client too old to know its own name
    still sees its downloads rather than an empty folder.
    """
    conn = _db()
    try:
        args = [int(user_id)]
        where = "d.user_id=?"
        if device_id is not None:
            where += " AND d.device_id=?"
            args.append(clean_device_id(device_id))
        if track_id is not None:
            where += " AND d.track_id=?"
            args.append(int(track_id))
        rows = conn.execute(
            "SELECT d.track_id, d.state, d.bytes_done, d.total_bytes, d.error"
            " FROM music_downloads d JOIN music_tracks t ON t.id=d.track_id"
            " JOIN music_channel_links l ON l.channel_id=t.channel_id"
            " WHERE %s AND l.user_id=? ORDER BY d.updated_at DESC" % where,
            args + [int(user_id)]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def pending_downloads(limit=5):
    conn = _db()
    try:
        rows = conn.execute("SELECT user_id, device_id, track_id"
                            " FROM music_downloads"
                            " WHERE state='queued' ORDER BY created_at LIMIT ?",
                            (int(limit),)).fetchall()
        return [(r["user_id"], r["device_id"], r["track_id"]) for r in rows]
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════════════════════
# «مدیریت» — the admin's view of the whole thing
# ═══════════════════════════════════════════════════════════════════════════
# One person runs this. Everyone else has a library; he has the SYSTEM, and
# until now he could not see it at all: not who listens, not what they listen
# to, not whether anybody came back after the first day.
#
# Two rules hold this together:
#
#   * Only the admin. `is_music_admin()` is asked once, at the route, and the
#     answer comes from TELEGRAM_ADMIN_ID — never from a role written in the
#     database, because `music_channel_links.role` says 'admin' for EVERY
#     person on their OWN channel and would hand the whole dashboard to all
#     of them.
#
#   * Covers stay owned. The admin sees the titles of other people's tracks
#     because that is what a dashboard is, but a cover is served by a route
#     that checks ownership, so a track he does not own is marked `mine:false`
#     and the app draws its gradient instead of firing a request it knows will
#     be refused.

def is_music_admin(user_id):
    """The one account allowed to see everybody else's numbers."""
    try:
        admin = int(os.environ.get("TELEGRAM_ADMIN_ID", "0") or "0")
    except (TypeError, ValueError):
        return False
    return bool(admin) and int(user_id or 0) == admin


def _display_names(conn):
    """user_id → a name a person would recognise, from the bot's own table."""
    out = {}
    try:
        rows = conn.execute(
            "SELECT user_id, username, first_name, last_seen FROM tg_users")
    except sqlite3.OperationalError:
        return out                      # a database without the bot's tables
    for r in rows:
        name = (r["first_name"] or "").strip()
        user = (r["username"] or "").strip()
        out[int(r["user_id"])] = {
            "name": name or (("@" + user) if user else ""),
            "username": user,
            "last_seen": r["last_seen"] or "",
        }
    return out


# Everything is stored in UTC and read in Tehran. Iran has had no DST since
# 2022, so this is a constant rather than a lookup — and a listening chart
# drawn on UTC days would put a midnight session on the wrong bar.
TEHRAN_SQL_SHIFT = "'+3 hours', '+30 minutes'"


def _day_list(days):
    now = datetime.now(timezone.utc) + timedelta(hours=3, minutes=30)
    today = now.date()
    return [(today - timedelta(days=n)).isoformat()
            for n in range(days - 1, -1, -1)]


def admin_stats(user_id, days=30, top=12, feed=25):
    """Everything the «مدیریت» tab draws, in one round trip."""
    if not is_music_admin(user_id):
        raise MusicError("این بخش فقط برای مدیر است.")
    me = int(user_id)
    conn = _db()
    try:
        names = _display_names(conn)
        my_cids = set(_user_channel_ids(conn, me))

        def who(uid):
            info = names.get(int(uid)) or {}
            return {
                "id": int(uid),
                "name": info.get("name") or ("کاربر " + str(uid)),
                "username": info.get("username") or "",
                "is_me": int(uid) == me,
            }

        def track_of(row):
            d = dict(row)
            mine = d.get("channel_id") in my_cids
            return {
                "id": d["id"],
                "title": d.get("title") or "",
                "artist": d.get("artist") or UNKNOWN_ARTIST,
                "album": d.get("album") or UNKNOWN_ALBUM,
                "duration": int(d.get("duration") or 0),
                "plays": int(d.get("plays") or 0),
                "listeners": int(d.get("listeners") or 0),
                "mine": mine,
                "has_cover": bool(mine and d.get("cover_state") == "ok"),
            }

        # ── The shape of the whole thing ────────────────────────────────
        totals = dict(conn.execute(
            "SELECT (SELECT COUNT(*) FROM music_tracks) AS tracks,"
            " (SELECT COUNT(*) FROM music_channels) AS channels,"
            " (SELECT COUNT(DISTINCT user_id) FROM music_channel_links) AS people,"
            " (SELECT COALESCE(SUM(plays),0) FROM music_play_totals) AS plays,"
            " (SELECT COUNT(DISTINCT user_id) FROM music_play_totals) AS listeners,"
            " (SELECT COALESCE(SUM(duration),0) FROM music_tracks) AS seconds,"
            " (SELECT COALESCE(SUM(size_bytes),0) FROM music_tracks) AS bytes"
        ).fetchone())
        # Time actually listened is a track's length once per play — an
        # estimate, and named as one on the screen rather than dressed up.
        totals["listened_seconds"] = int(conn.execute(
            "SELECT COALESCE(SUM(pt.plays * t.duration), 0) FROM music_play_totals pt"
            " JOIN music_tracks t ON t.id = pt.track_id").fetchone()[0] or 0)

        # ── Everyone, ranked by how much they actually listen ───────────
        people = []
        for r in conn.execute(
                "SELECT l.user_id AS uid,"
                " (SELECT COUNT(*) FROM music_tracks t WHERE t.channel_id"
                "    IN (SELECT channel_id FROM music_channel_links"
                "        WHERE user_id=l.user_id)) AS library,"
                " (SELECT COALESCE(SUM(plays),0) FROM music_play_totals"
                "    WHERE user_id=l.user_id) AS plays,"
                " (SELECT COUNT(*) FROM music_play_totals"
                "    WHERE user_id=l.user_id) AS songs,"
                " (SELECT COUNT(*) FROM music_favorites"
                "    WHERE user_id=l.user_id) AS favorites,"
                " (SELECT COUNT(*) FROM music_downloads"
                "    WHERE user_id=l.user_id AND state='ready') AS downloads,"
                " (SELECT COUNT(*) FROM music_playlists"
                "    WHERE user_id=l.user_id) AS playlists,"
                " (SELECT MIN(first_at) FROM music_play_totals"
                "    WHERE user_id=l.user_id) AS first_at,"
                " (SELECT MAX(last_at) FROM music_play_totals"
                "    WHERE user_id=l.user_id) AS last_at,"
                " (SELECT COUNT(DISTINCT substr(played_at,1,10)) FROM music_plays"
                "    WHERE user_id=l.user_id) AS active_days"
                " FROM (SELECT DISTINCT user_id FROM music_channel_links) l"):
            row = dict(r)
            entry = who(row["uid"])
            entry.update({
                "library": int(row["library"] or 0),
                "plays": int(row["plays"] or 0),
                "songs": int(row["songs"] or 0),
                "favorites": int(row["favorites"] or 0),
                "downloads": int(row["downloads"] or 0),
                "playlists": int(row["playlists"] or 0),
                "first_at": row["first_at"] or "",
                "last_at": row["last_at"] or "",
                "active_days": int(row["active_days"] or 0),
            })
            fav = conn.execute(
                "SELECT t.id, t.channel_id, t.title, t.artist, t.album,"
                " t.duration, t.cover_state, pt.plays AS plays, 1 AS listeners"
                " FROM music_play_totals pt JOIN music_tracks t ON t.id=pt.track_id"
                " WHERE pt.user_id=? ORDER BY pt.plays DESC, pt.last_at DESC"
                " LIMIT 1", (row["uid"],)).fetchone()
            entry["top_track"] = track_of(fav) if fav else None
            entry["listened_seconds"] = int(conn.execute(
                "SELECT COALESCE(SUM(pt.plays * t.duration),0)"
                " FROM music_play_totals pt JOIN music_tracks t ON t.id=pt.track_id"
                " WHERE pt.user_id=?", (row["uid"],)).fetchone()[0] or 0)
            people.append(entry)
        people.sort(key=lambda p: (-p["plays"], p["name"]))

        # ── What the whole system is listening to ───────────────────────
        top_tracks = [track_of(r) for r in conn.execute(
            "SELECT t.id, t.channel_id, t.title, t.artist, t.album, t.duration,"
            " t.cover_state, SUM(pt.plays) AS plays,"
            " COUNT(DISTINCT pt.user_id) AS listeners"
            " FROM music_play_totals pt JOIN music_tracks t ON t.id=pt.track_id"
            " GROUP BY t.id ORDER BY plays DESC, t.title LIMIT ?", (int(top),))]
        my_tracks = [track_of(r) for r in conn.execute(
            "SELECT t.id, t.channel_id, t.title, t.artist, t.album, t.duration,"
            " t.cover_state, pt.plays AS plays, 1 AS listeners"
            " FROM music_play_totals pt JOIN music_tracks t ON t.id=pt.track_id"
            " WHERE pt.user_id=? ORDER BY pt.plays DESC, pt.last_at DESC"
            " LIMIT ?", (me, int(top)))]
        top_artists = [{"name": r["artist"] or UNKNOWN_ARTIST,
                        "plays": int(r["plays"] or 0),
                        "songs": int(r["songs"] or 0),
                        "listeners": int(r["listeners"] or 0)}
                       for r in conn.execute(
            "SELECT t.artist AS artist, SUM(pt.plays) AS plays,"
            " COUNT(DISTINCT t.id) AS songs,"
            " COUNT(DISTINCT pt.user_id) AS listeners"
            " FROM music_play_totals pt JOIN music_tracks t ON t.id=pt.track_id"
            " GROUP BY t.artist ORDER BY plays DESC LIMIT ?", (int(top),))]
        top_albums = [{"name": r["album"] or UNKNOWN_ALBUM,
                       "artist": r["artist"] or UNKNOWN_ARTIST,
                       "plays": int(r["plays"] or 0),
                       "songs": int(r["songs"] or 0)}
                      for r in conn.execute(
            "SELECT t.album AS album, MIN(t.artist) AS artist,"
            " SUM(pt.plays) AS plays, COUNT(DISTINCT t.id) AS songs"
            " FROM music_play_totals pt JOIN music_tracks t ON t.id=pt.track_id"
            " GROUP BY t.album ORDER BY plays DESC LIMIT ?", (int(top),))]

        # Songs nobody has ever pressed play on. The most useful number on a
        # library screen is usually the one about what is NOT being used.
        untouched = int(conn.execute(
            "SELECT COUNT(*) FROM music_tracks t WHERE NOT EXISTS ("
            " SELECT 1 FROM music_play_totals pt WHERE pt.track_id=t.id)"
        ).fetchone()[0] or 0)

        # ── When the listening happens ──────────────────────────────────
        # From the play WINDOW, which is what carries timestamps. Days with
        # nothing on them are filled in, so a gap reads as a quiet day rather
        # than as a missing bar.
        by_day = {r["d"]: int(r["n"] or 0) for r in conn.execute(
            "SELECT date(played_at, %s) AS d, COUNT(*) AS n"
            " FROM music_plays GROUP BY d" % TEHRAN_SQL_SHIFT)}
        daily = [{"day": d, "plays": by_day.get(d, 0)} for d in _day_list(int(days))]
        by_hour = {int(r["h"]): int(r["n"] or 0) for r in conn.execute(
            "SELECT CAST(strftime('%%H', played_at, %s) AS INTEGER) AS h,"
            " COUNT(*) AS n FROM music_plays GROUP BY h" % TEHRAN_SQL_SHIFT)}
        hourly = [{"hour": h, "plays": by_hour.get(h, 0)} for h in range(24)]

        # ── The live feed: who played what, just now ────────────────────
        recent = []
        for r in conn.execute(
                "SELECT p.user_id AS uid, p.played_at AS at, t.id, t.channel_id,"
                " t.title, t.artist, t.album, t.duration, t.cover_state,"
                " 0 AS plays, 0 AS listeners"
                " FROM music_plays p JOIN music_tracks t ON t.id=p.track_id"
                " ORDER BY p.played_at DESC LIMIT ?", (int(feed),)):
            recent.append({"at": r["at"], "user": who(r["uid"]),
                           "track": track_of(r)})

        # ── The channels the whole library is made of ───────────────────
        channels = [{"id": r["id"], "title": r["title"] or "",
                     "username": r["username"] or "",
                     "tracks": int(r["tracks"] or 0),
                     "people": int(r["people"] or 0),
                     "plays": int(r["plays"] or 0),
                     "sync_state": r["sync_state"] or "idle",
                     "last_sync_at": r["last_sync_at"] or "",
                     "mine": r["id"] in my_cids}
                    for r in conn.execute(
            "SELECT c.id, c.title, c.username, c.sync_state, c.last_sync_at,"
            " (SELECT COUNT(*) FROM music_tracks t WHERE t.channel_id=c.id) AS tracks,"
            " (SELECT COUNT(*) FROM music_channel_links l WHERE l.channel_id=c.id) AS people,"
            " (SELECT COALESCE(SUM(pt.plays),0) FROM music_play_totals pt"
            "    JOIN music_tracks t ON t.id=pt.track_id WHERE t.channel_id=c.id) AS plays"
            " FROM music_channels c ORDER BY tracks DESC")]
    finally:
        conn.close()

    mine = next((p for p in people if p["is_me"]), None)
    return {
        "generated_at": now_iso(),
        "window_days": int(days),
        "totals": totals,
        "untouched_tracks": untouched,
        "me": mine,
        "people": people,
        "top_tracks": top_tracks,
        "my_top_tracks": my_tracks,
        "top_artists": top_artists,
        "top_albums": top_albums,
        "daily": daily,
        "hourly": hourly,
        "recent": recent,
        "channels": channels,
    }
