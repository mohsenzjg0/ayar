"""Optional MTProto side-car (Telethon) for the Telegram bot.

Lifts two hard Bot API limits, opt-in via TG_API_ID + TG_API_HASH in .env:
  - getFile refuses files > 20MB   -> download_bot_file() streams up to ~2GB
  - upload ceiling ~50MB           -> send_big_file() uploads up to ~2GB

Zero cost while unconfigured: telethon is imported lazily on first use, so
without the env vars (or without the package) every entry point just reports
unavailable and the bot behaves exactly as before.

One client lives on a dedicated asyncio thread and stays connected after the
first use. Staying connected matters beyond speed: a bot MTProto session can
only *send* to peers it has "seen", and Telethon learns peers from incoming
updates (the user's own tap on the send button arrives here too and caches
their entity just in time). The session file lives in /app/data so the bot
authorization survives container rebuilds — Telegram rate-limits repeated
bot-token logins.
"""

import asyncio
import collections
import importlib.util
import os
import threading
import time

_API_ID = int(os.environ.get("TG_API_ID", "0") or "0")
_API_HASH = os.environ.get("TG_API_HASH", "")

# ~2GB is the real MTProto bot cap; stay comfortably under it
MAX_BYTES = 1900 * 1024 * 1024

_session_path = ""
_bot_token = ""
_lock = threading.Lock()
_loop = None
_client = None
_start_lock = None            # asyncio.Lock, created on the loop
_has_lib = None
last_error = ""


def configure(session_path, bot_token):
    """Called once from start_bot(). Session path must be on /app/data."""
    global _session_path, _bot_token
    _session_path = str(session_path)
    _bot_token = bot_token


def _lib_ok():
    global _has_lib
    if _has_lib is None:
        _has_lib = importlib.util.find_spec("telethon") is not None
    return _has_lib


def available():
    return bool(_API_ID and _API_HASH and _bot_token and _lib_ok())


def _native_crypto():
    """Route telethon's AES-IGE through tgcrypto (C extension, ~88MB/s here).
    Without it telethon falls back to pure-python pyaes on Alpine — ctypes
    can't find libssl (no ldconfig on musl) — capping EVERY transfer at
    ~0.15MB/s of CPU no matter how many connections run in parallel. This was
    the real cause of the 160KB/s downloads, not Telegram throttling."""
    try:
        import tgcrypto
        from telethon.crypto import aes as _taes

        class _Shim:                       # telethon calls cryptg.*_ige
            encrypt_ige = staticmethod(tgcrypto.ige256_encrypt)
            decrypt_ige = staticmethod(tgcrypto.ige256_decrypt)

        _taes.cryptg = _Shim
        return "tgcrypto"
    except ImportError:
        pass
    # second-best: make ctypes find the system libssl (still ~15x pyaes)
    try:
        import ctypes.util
        if not ctypes.util.find_library("ssl"):
            for cand in ("/usr/lib/libssl.so.3", "/usr/lib/libssl.so",
                         "/lib/libssl.so.3"):
                if os.path.exists(cand):
                    orig = ctypes.util.find_library
                    ctypes.util.find_library = (
                        lambda n, _c=cand, _o=orig: _c if n == "ssl" else _o(n))
                    break
    except Exception:
        pass
    return "libssl/pyaes"


async def _start_client():
    global _client, _start_lock
    if _start_lock is None:
        _start_lock = asyncio.Lock()
    async with _start_lock:
        if _client is None:
            _native_crypto()
            from telethon import TelegramClient
            _client = TelegramClient(_session_path, _API_ID, _API_HASH,
                                     flood_sleep_threshold=60)
        if not _client.is_connected():
            await _client.start(bot_token=_bot_token)
        return _client


def _ensure():
    """Start (once) the dedicated asyncio thread and return a connected client."""
    global _loop
    with _lock:
        if _loop is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, daemon=True,
                             name="mtproto-loop").start()
            _loop = loop
    return asyncio.run_coroutine_threadsafe(_start_client(), _loop).result(90)


def warm_up():
    """Connect at boot so incoming updates start filling the entity cache
    immediately — by the time a send is requested the peer is already known."""
    global last_error
    if not available():
        return False
    try:
        _ensure()
        last_error = ""
        return True
    except Exception as e:
        last_error = str(e)
        return False


def _progress_cb(progress):
    def cb(done, total):
        if progress:
            try:
                progress(int(done), int(total or 0))
            except Exception:
                pass
    return cb


def _async_progress(progress, loop):
    """Progress callbacks do blocking Telegram edits (StatusMsg.tick); calling
    them inline from the event loop would stall EVERY parallel connection for
    the duration of the HTTP request. Dispatch to a worker thread instead."""
    cb = _progress_cb(progress)

    def dispatch(done, total):
        if progress:
            loop.run_in_executor(None, cb, done, total)
    return dispatch


# ---- parallel transfer engine (FastTelethon pattern) -----------------------
# Telegram throttles each single media connection to a crawl (~160KB/s seen in
# prod); the fix every fast bot uses is N simultaneous connections, each
# fetching/pushing a different slice of the file. Same-DC connections reuse
# the session's auth key directly; other DCs get a freshly exported auth.

_PART_DL = 1024 * 1024        # upload.getFile hard max per request
_PART_UP = 512 * 1024         # upload.saveBigFilePart hard max
_POOL = 8                     # parallel media connections
_FAST_MIN = 2 * 1024 * 1024   # below this, sequential is fine


async def _media_senders(client, dc_id, n):
    from telethon.network import MTProtoSender
    from telethon.tl import functions
    from telethon.tl.alltlobjects import LAYER
    same_dc = client.session.dc_id == dc_id
    dc = await client._get_dc(dc_id)
    senders = []
    try:
        for _ in range(n):
            sender = MTProtoSender(client.session.auth_key if same_dc else None,
                                   loggers=client._log)
            await sender.connect(client._connection(
                dc.ip_address, dc.port, dc.id,
                loggers=client._log, proxy=client._proxy,
                local_addr=client._local_addr))
            if not same_dc:
                auth = await client(functions.auth.ExportAuthorizationRequest(dc_id))
                client._init_request.query = functions.auth.ImportAuthorizationRequest(
                    id=auth.id, bytes=auth.bytes)
                await sender.send(functions.InvokeWithLayerRequest(
                    LAYER, client._init_request))
            senders.append(sender)
    except Exception:
        for s in senders:
            try:
                await s.disconnect()
            except Exception:
                pass
        raise
    return senders


async def _drop_senders(senders):
    for s in senders:
        try:
            await s.disconnect()
        except Exception:
            pass


async def _retrying(sender, request, tries=3):
    from telethon.errors import FloodWaitError
    for attempt in range(tries):
        try:
            return await asyncio.wait_for(sender.send(request), 90)
        except FloodWaitError as e:
            if attempt == tries - 1:
                raise
            await asyncio.sleep(min(e.seconds, 30))
        except Exception:
            if attempt == tries - 1:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))


async def _fast_download(client, doc, dest, progress):
    """Striped download of a document across _POOL connections."""
    from telethon.tl.functions.upload import GetFileRequest
    from telethon.tl.types import InputDocumentFileLocation
    size = doc.size
    loc = InputDocumentFileLocation(id=doc.id, access_hash=doc.access_hash,
                                    file_reference=doc.file_reference,
                                    thumb_size="")
    n = max(1, min(_POOL, (size + _PART_DL - 1) // _PART_DL))
    senders = await _media_senders(client, doc.dc_id, n)
    prog = _async_progress(progress, asyncio.get_running_loop())
    state = {"next": 0, "done": 0}
    lock = asyncio.Lock()
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)

    async def worker(s):
        while True:
            async with lock:
                off = state["next"]
                if off >= size:
                    return
                state["next"] = off + _PART_DL
            r = await _retrying(s, GetFileRequest(loc, offset=off, limit=_PART_DL))
            data = r.bytes   # CDN redirects have no .bytes -> raises -> fallback
            os.pwrite(fd, data, off)
            state["done"] += len(data)
            prog(state["done"], size)

    try:
        await asyncio.gather(*[worker(s) for s in senders])
    finally:
        os.close(fd)
        await _drop_senders(senders)
    if os.path.getsize(dest) < size:
        raise RuntimeError("short download: %d < %d" % (os.path.getsize(dest), size))


async def _fast_upload(client, path, size, progress):
    """Striped upload across _POOL connections -> InputFileBig, ready for
    send_file. Parts share one random file_id and may arrive in any order."""
    import random
    from telethon.tl.functions.upload import SaveBigFilePartRequest
    from telethon.tl.types import InputFileBig
    file_id = random.getrandbits(63)
    total = (size + _PART_UP - 1) // _PART_UP
    n = max(1, min(_POOL, total))
    senders = await _media_senders(client, client.session.dc_id, n)
    prog = _async_progress(progress, asyncio.get_running_loop())
    state = {"next": 0, "done": 0}
    lock = asyncio.Lock()

    async def worker(s):
        with open(path, "rb") as fh:
            while True:
                async with lock:
                    i = state["next"]
                    if i >= total:
                        return
                    state["next"] = i + 1
                fh.seek(i * _PART_UP)
                data = fh.read(_PART_UP)
                ok = await _retrying(s, SaveBigFilePartRequest(file_id, i, total, data))
                if not ok:
                    raise RuntimeError("saveBigFilePart part %d rejected" % i)
                state["done"] += len(data)
                prog(state["done"], size)

    try:
        await asyncio.gather(*[worker(s) for s in senders])
    finally:
        await _drop_senders(senders)
    return InputFileBig(id=file_id, parts=total, name=os.path.basename(str(path)))


# ---- channels: read a music channel the bot administers ---------------------
# A bot may not call messages.getHistory or messages.search — Telegram answers
# BOT_METHOD_INVALID to both, verified live. channels.getMessages by id is
# allowed, so a channel is read by walking its message ids instead of paging
# its history, and channels.getParticipant is what proves a given user actually
# belongs to the channel they are asking to see.

_CHANNEL_ID_MIN = 10 ** 12          # Bot-API channel ids are -100<id>
_DOC_CACHE_TTL = 15 * 60            # a file_reference does not live much longer
_doc_cache = {}                     # (channel_id, msg_id) -> (expires, doc dict)


def _to_channel_id(chat_id):
    """Bot-API -1004412524087 -> MTProto 4412524087. Idempotent.

    The Bot API writes a channel as -100 followed by the real id, so that
    prefix — not the length of the number — is what identifies the format.
    """
    s = str(chat_id).strip()
    if s.startswith("-100"):
        return int(s[4:] or 0)
    return abs(int(s))


def _input_channel(ref):
    """ref: username str, or (channel_id, access_hash). Returns InputChannel."""
    from telethon.tl.types import InputChannel
    if isinstance(ref, str):
        return ref                       # telethon resolves usernames itself
    cid, ahash = ref
    return InputChannel(channel_id=_to_channel_id(cid), access_hash=int(ahash))


async def _resolve(client, ref):
    """An InputChannel that requests will actually accept.

    A channel id arrives from the Bot API with no access_hash, and Telegram
    answers CHANNEL_INVALID to any request built from a zero one — verified
    live. get_entity() *can* resolve a bare id (and hands back the real hash),
    so that is the path taken whenever the hash is missing. Callers store the
    hash from channel_info() and never come through here twice.
    """
    if isinstance(ref, str) or not int(ref[1] or 0):
        target = ref if isinstance(ref, str) else _to_channel_id(ref[0])
        return await client.get_input_entity(target)
    return _input_channel(ref)


def _run(coro, timeout=120):
    _ensure()
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout)


def channel_info(ref):
    """Identity + access_hash of a channel. The access_hash is what lets every
    later call build an InputChannel directly instead of depending on whatever
    the session happens to still have cached."""
    async def _go():
        client = await _start_client()
        from telethon.tl import functions
        ent = await client.get_entity(await _resolve(client, ref))
        info = {
            "id": int(ent.id),
            "access_hash": int(getattr(ent, "access_hash", 0) or 0),
            "title": getattr(ent, "title", "") or "",
            "username": getattr(ent, "username", "") or "",
            "broadcast": bool(getattr(ent, "broadcast", False)),
        }
        try:
            full = await client(functions.channels.GetFullChannelRequest(ent))
            info["participants"] = int(
                getattr(full.full_chat, "participants_count", 0) or 0)
            # pts advances with every channel update, so it is an upper bound on
            # the highest message id — the starting point for a backfill walk.
            info["pts"] = int(getattr(full.full_chat, "pts", 0) or 0)
        except Exception:
            info["participants"] = 0
            info["pts"] = 0
        return info
    return _run(_go())


# What channels.getParticipant answers with, mapped to what we care about.
_ROLE_BY_TYPE = {
    "ChannelParticipantCreator": "creator",
    "ChannelParticipantAdmin": "admin",
    "ChannelParticipantSelf": "member",
    "ChannelParticipant": "member",
    "ChannelParticipantBanned": None,
    "ChannelParticipantLeft": None,
}


def channel_role(ref, user_id):
    """The user's role in the channel, or None if they are not in it.

    This is the whole privacy model: a channel's music is shown to a user only
    when Telegram itself confirms they belong to that channel. Raises on a
    network/API failure so a caller can never read "could not ask" as "no".
    """
    async def _go():
        client = await _start_client()
        from telethon.tl import functions
        from telethon.errors import UserNotParticipantError
        try:
            res = await client(functions.channels.GetParticipantRequest(
                channel=await _resolve(client, ref), participant=int(user_id)))
        except UserNotParticipantError:
            return None
        return _ROLE_BY_TYPE.get(type(res.participant).__name__, "member")
    return _run(_go())


def _audio_from_message(msg):
    """The one place a Telegram message becomes a track, or nothing at all."""
    doc = getattr(getattr(msg, "media", None), "document", None)
    if doc is None:
        return None
    mime = (getattr(doc, "mime_type", "") or "").lower()
    attrs = {type(a).__name__: a for a in (doc.attributes or [])}
    audio = attrs.get("DocumentAttributeAudio")
    fname = getattr(attrs.get("DocumentAttributeFilename"), "file_name", "") or ""
    # A voice message is not a song, and neither is a .pdf someone posted.
    if audio is not None and getattr(audio, "voice", False):
        return None
    if audio is None and not (mime.startswith("audio/")
                              or fname.lower().endswith(
                                  (".mp3", ".m4a", ".flac", ".ogg", ".opus",
                                   ".wav", ".aac", ".wma"))):
        return None
    date = getattr(msg, "date", None)
    return {
        "message_id": int(msg.id),
        "date": date.isoformat() if date else "",
        "title": (getattr(audio, "title", "") or "") if audio else "",
        "performer": (getattr(audio, "performer", "") or "") if audio else "",
        "duration": int(getattr(audio, "duration", 0) or 0) if audio else 0,
        "file_name": fname,
        "mime": mime or "audio/mpeg",
        "size": int(getattr(doc, "size", 0) or 0),
        "caption": (getattr(msg, "message", "") or "")[:400],
        "doc": {"id": int(doc.id), "access_hash": int(doc.access_hash),
                "file_reference": bytes(doc.file_reference or b""),
                "dc_id": int(getattr(doc, "dc_id", 0) or 0)},
    }


def channel_messages(ref, ids):
    """Fetch specific message ids (max 100 per call). Returns
    {"audio": [...], "present": [ids that exist], "empty": [ids that do not]}.

    Ids that were never used, or whose message was deleted, come back as
    MessageEmpty — that is how a walk knows where the channel ends.
    """
    ids = [int(i) for i in ids][:100]

    async def _go():
        client = await _start_client()
        from telethon.tl import functions, types
        res = await client(functions.channels.GetMessagesRequest(
            channel=await _resolve(client, ref),
            id=[types.InputMessageID(i) for i in ids]))
        audio, present, empty = [], [], []
        for m in (res.messages or []):
            if type(m).__name__ == "MessageEmpty":
                empty.append(int(getattr(m, "id", 0) or 0))
                continue
            present.append(int(m.id))
            track = _audio_from_message(m)
            if track:
                audio.append(track)
        return {"audio": audio, "present": present, "empty": empty}
    return _run(_go())


def delete_channel_message(ref, message_id):
    """Permanently delete one post from a channel the bot administers.

    The library deliberately calls this before removing any local metadata: a
    failed Telegram request must leave the song visible and retryable instead
    of pretending it was deleted while the channel post still exists.
    """
    message_id = int(message_id)
    if message_id <= 0:
        raise ValueError("invalid channel message id")

    async def _go():
        client = await _start_client()
        from telethon.tl import functions
        await client(functions.channels.DeleteMessagesRequest(
            channel=await _resolve(client, ref), id=[message_id]))
        return True

    deleted = _run(_go())
    # A deleted post's file_reference must not remain readable from our cache.
    key = (ref if isinstance(ref, str) else _to_channel_id(ref[0]), message_id)
    _doc_cache.pop(key, None)
    return bool(deleted)


def _cached_doc(ref, message_id, refresh=False):
    key = (ref if isinstance(ref, str) else _to_channel_id(ref[0]), int(message_id))
    hit = _doc_cache.get(key)
    now = time.time()
    if hit and not refresh and hit[0] > now:
        return hit[1]
    got = channel_messages(ref, [message_id])
    for track in got["audio"]:
        if track["message_id"] == int(message_id):
            _doc_cache[key] = (now + _DOC_CACHE_TTL, track["doc"])
            if len(_doc_cache) > 512:                # bounded; it is only a cache
                for k in list(_doc_cache)[:128]:
                    _doc_cache.pop(k, None)
            return track["doc"]
    raise RuntimeError("message %s carries no audio" % message_id)


# upload.getFile is strict, and not in the way you would guess: the offset must
# be a multiple of 4KB, one request may not straddle a 1MB boundary, and the
# limit may not merely be a multiple of 4KB — 1MB must divide evenly BY it. A
# 300KB read is a multiple of 4096 and still answers LIMIT_INVALID.
_ALIGN = 4096
_PART_MAX = 1024 * 1024
_VALID_LIMITS = (4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288,
                 1048576)


def _pick_limit(want, room):
    """Smallest limit Telegram accepts that covers `want` and fits in `room`."""
    best = _VALID_LIMITS[0]
    for lim in _VALID_LIMITS:
        if lim > room:
            break
        best = lim
        if lim >= want:
            break
    return best
# One media connection is slow, and it is slow in a way that a listener feels.
# Measured on this box against a real song: 512KB per request over ONE warm
# connection delivers ~2.1MB/s end to end, while the same file read 1MB at a
# time over four connections comes off Telegram at ~8.8MB/s. A phone that has
# to wait for that difference is a phone that spends the first seconds of every
# song buffering — and a «download» that takes four times as long as it should.
_STREAM_POOL = 4              # connections a song is read over
_STREAM_WINDOW = 4            # 1MB parts fetched ahead of whoever is draining
# The first read is small on purpose. A player is waiting for its first
# frame, and a megabyte it does not need yet is a tenth of a second of
# silence in front of the song; the reads grow to full size behind it.
_STREAM_RAMP = (128 * 1024, 262144, 524288)

_stream_senders = {}          # dc_id -> [MTProtoSender], kept warm between reads
_stream_pool_lock = None      # created on the mtproto loop, never in a caller


async def _grow_stream_pool(client, dc_id, want):
    """Finish building a pool behind the music that is already playing."""
    async with _stream_pool_lock:
        pool = _stream_senders.get(dc_id)
        if pool is None or len(pool) >= want:
            return
        try:
            more = await _media_senders(client, dc_id, want - len(pool))
        except Exception:
            return                        # one connection is still a stream
        if _stream_senders.get(dc_id) is pool:
            pool.extend(more)             # in place: readers hold this list
        else:
            await _drop_senders(more)


async def _stream_sender_pool(client, dc_id, want=_STREAM_POOL):
    """A small set of long-lived media connections per DC.

    Kept warm between reads: a song is read as a long series of range
    requests, and paying a fresh connect+auth handshake for each one would put
    a stall between every chunk of playback. Dead senders are replaced rather
    than reused — a corpse in this list fails every later read against it.

    A cold pool connects ONE sender and returns. The first byte is what a
    listener is waiting for, and three more handshakes in front of it are
    three more tenths of a second of silence; the rest of the pool is built
    behind the music and joins the read already in progress.
    """
    global _stream_pool_lock
    if _stream_pool_lock is None:
        _stream_pool_lock = asyncio.Lock()
    async with _stream_pool_lock:
        pool = _stream_senders.get(dc_id)
        alive = [s for s in (pool or []) if getattr(s, "_user_connected", True)]
        if pool is None or len(alive) != len(pool):
            pool = alive
            _stream_senders[dc_id] = pool
        if not pool:
            pool.extend(await _media_senders(client, dc_id, 1))
    if len(pool) < want:
        asyncio.ensure_future(_grow_stream_pool(client, dc_id, want))
    return pool


def _drop_stream_pool(dc_id):
    """Forget a pool whose connections just failed, so the next read rebuilds
    it instead of retrying against the same dead sockets — and close them,
    because forgetting four sockets on every hiccup is how a long-running
    process runs out of them. Called only from the mtproto loop."""
    pool = _stream_senders.pop(dc_id, None)
    if pool:
        asyncio.ensure_future(_drop_senders(pool))


async def _stream_sender(client, dc_id):
    return (await _stream_sender_pool(client, dc_id, 1))[0]


def document_chunk(ref, message_id, offset, length):
    """Exactly `length` bytes of a channel document starting at `offset`.

    This is what makes HTTP Range work: a browser seeking to the middle of a
    song asks for a byte range, and this reads that range straight out of
    Telegram instead of downloading the file to find it. A file_reference goes
    stale after a while, so an expired one is refreshed and the read retried
    once rather than surfacing as a broken player.
    """
    offset = max(0, int(offset))
    length = max(0, int(length))
    if length == 0:
        return b""

    async def _go(doc):
        client = await _start_client()
        from telethon.tl import types
        from telethon.tl.functions.upload import GetFileRequest
        loc = types.InputDocumentFileLocation(
            id=doc["id"], access_hash=doc["access_hash"],
            file_reference=doc["file_reference"], thumb_size="")
        sender = await _stream_sender(client, doc.get("dc_id") or
                                      client.session.dc_id)
        out = bytearray()
        pos = (offset // _ALIGN) * _ALIGN
        skip = offset - pos
        want = length + skip
        while want > 0:
            room = _PART_MAX - (pos % _PART_MAX)          # never cross 1MB
            take = _pick_limit(want, room)
            try:
                r = await _retrying(sender, GetFileRequest(loc, offset=pos,
                                                          limit=take))
            except Exception:
                # A dead cached connection must not outlive the read that found
                # it, or every later chunk fails against the same corpse.
                _drop_stream_pool(doc.get("dc_id") or client.session.dc_id)
                raise
            data = getattr(r, "bytes", b"")
            if not data:
                break                                     # end of file
            out += data
            pos += len(data)
            want -= len(data)
            if len(data) < take:
                break
        return bytes(out[skip:skip + length])

    doc = _cached_doc(ref, message_id)
    try:
        return _run(_go(doc), timeout=180)
    except Exception as e:
        if "FILE_REFERENCE" not in str(e).upper():
            raise
        doc = _cached_doc(ref, message_id, refresh=True)
        return _run(_go(doc), timeout=180)


# ---- reading a song while somebody is listening to it ----------------------
# `document_chunk` above answers one range and returns. That is the right shape
# for a probe (an ID3 header, a cover) and the wrong shape for a whole song:
# the caller writes each block to a socket, and while it is doing that nothing
# is being fetched from Telegram. On a slow phone link those two costs ADD
# instead of overlapping, and the listener pays the Telegram round trip once
# per block for the length of the song.
#
# `document_stream` keeps a few megabytes fetched ahead over several
# connections, so the bytes are already in hand by the time the socket is ready
# for them and the response goes out as fast as the listener can take it.


async def _new_stream_queue(maxsize):
    """An asyncio.Queue has to be born on the loop that will await it."""
    return asyncio.Queue(maxsize=maxsize)


def _stream_parts(offset, length):
    """The reads that cover [offset, offset+length), as Telegram accepts them.

    Every part starts on a 4KB boundary, none crosses a 1MB boundary, and each
    limit is one of the values 1MB divides evenly by — the same three rules
    `document_chunk` obeys, decided up front so the parts can be fetched in
    any order and reassembled by index.
    """
    start = (offset // _ALIGN) * _ALIGN
    skip = offset - start
    want = length + skip
    parts, pos, i = [], start, 0
    while want > 0:
        room = _PART_MAX - (pos % _PART_MAX)
        cap = _STREAM_RAMP[i] if i < len(_STREAM_RAMP) else _PART_MAX
        take = _pick_limit(want, min(room, cap))
        parts.append((pos, take))
        pos += take
        want -= take
        i += 1
    return parts, skip


async def _stream_pump(doc, offset, length, q, conns, window):
    from telethon.tl import types
    from telethon.tl.functions.upload import GetFileRequest
    parts, skip = _stream_parts(offset, length)
    tasks = []
    dc = doc.get("dc_id")
    try:
        client = await _start_client()
        loc = types.InputDocumentFileLocation(
            id=doc["id"], access_hash=doc["access_hash"],
            file_reference=doc["file_reference"], thumb_size="")
        dc = dc or client.session.dc_id
        senders = await _stream_sender_pool(client, dc, conns)

        async def fetch(sender, pos, take):
            r = await _retrying(sender, GetFileRequest(loc, offset=pos, limit=take))
            return getattr(r, "bytes", b"")

        inflight = collections.deque()
        nxt = 0
        left = length
        while left > 0:
            while len(inflight) < window and nxt < len(parts):
                pos, take = parts[nxt]
                # `senders` grows in place while this runs, so a read started
                # a second from now uses the connections that have since
                # finished connecting.
                t = asyncio.ensure_future(
                    fetch(senders[nxt % len(senders)], pos, take))
                tasks.append(t)
                inflight.append((t, take))
                nxt += 1
            if not inflight:
                break
            task, take = inflight.popleft()
            data = await task
            tasks.remove(task)
            if not data:
                break                                  # end of file
            short = len(data) < take                   # Telegram hit the end
            if skip:
                data = data[skip:]
                skip = 0
            if len(data) > left:
                data = data[:left]
            if data:
                left -= len(data)
                await q.put(data)
            if short:
                break
        await q.put(None)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _drop_stream_pool(dc)
        try:
            await q.put(exc)
        except Exception:
            pass
    finally:
        for t in tasks:
            t.cancel()


def document_stream(ref, message_id, offset, length,
                    conns=_STREAM_POOL, window=_STREAM_WINDOW):
    """Yield, in order, the bytes [offset, offset+length) of a channel document.

    Read over several connections at once and kept `window` megabytes ahead of
    whatever is consuming it, so time spent talking to Telegram overlaps time
    spent writing to a listener instead of being added to it. Closing the
    generator early (a player that seeked away) cancels the reads behind it.
    """
    offset = max(0, int(offset))
    length = max(0, int(length))
    if length == 0:
        return
    doc = _cached_doc(ref, message_id)
    started = False
    for attempt in (0, 1):
        try:
            for block in _stream_blocks(doc, offset, length, conns, window):
                started = True
                yield block
            return
        except Exception as e:
            # A file_reference goes stale after a while. Refreshing it and
            # starting again is only honest before any byte has been handed
            # out; after that the caller is mid-response and a restart would
            # duplicate what it already wrote.
            if started or attempt or "FILE_REFERENCE" not in str(e).upper():
                raise
            doc = _cached_doc(ref, message_id, refresh=True)


def _stream_blocks(doc, offset, length, conns, window):
    _ensure()
    loop = _loop
    q = asyncio.run_coroutine_threadsafe(
        _new_stream_queue(2), loop).result(30)
    pump = asyncio.run_coroutine_threadsafe(
        _stream_pump(doc, offset, length, q, conns, window), loop)
    try:
        while True:
            item = asyncio.run_coroutine_threadsafe(q.get(), loop).result(180)
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        # A consumer that walked away (a seek, a closed connection) must not
        # leave four connections fetching a song nobody is listening to.
        pump.cancel()


def download_bot_file(file_id, dest_path, progress=None, msg_id=None):
    """Download a user-sent file via MTProto (no 20MB cap). Returns (ok, err).

    Primary path is fetching the original MESSAGE by its Bot-API message_id
    (messages.getMessages needs no peer for private chats, and bot message ids
    are the same on both APIs — verified live 2026-07-18) and downloading its
    media. Decoding the bot file_id directly is only the fallback: Telethon
    1.44's resolve_bot_file_id returns None for current-format file_ids."""
    global last_error
    dest = str(dest_path)
    try:
        client = _ensure()
    except Exception as e:
        last_error = str(e)
        return False, "MTProto connect failed: %s" % e

    async def _dl():
        media = None
        if msg_id:
            try:
                from telethon import functions, types
                r = await client(functions.messages.GetMessagesRequest(
                    id=[types.InputMessageID(int(msg_id))]))
                for m in (r.messages or []):
                    if getattr(m, "media", None):
                        media = m
                        break
            except Exception:
                media = None
        # documents (any real >20MB file) take the striped parallel path;
        # photos and oddballs fall back to telethon's sequential download
        doc = getattr(getattr(media, "media", None), "document", None)
        if doc is not None and getattr(doc, "size", 0) >= _FAST_MIN:
            try:
                await _fast_download(client, doc, dest, progress)
                return dest
            except Exception:
                pass
        target = media if media is not None else file_id
        return await client.download_media(
            target, file=dest,
            progress_callback=_async_progress(progress, asyncio.get_running_loop()))

    try:
        out = asyncio.run_coroutine_threadsafe(_dl(), _loop).result(3600)
        # telethon may pick its own filename in edge cases — normalize to dest
        if out and str(out) != dest and os.path.exists(str(out)):
            os.replace(str(out), dest)
        if not os.path.exists(dest) or os.path.getsize(dest) == 0:
            return False, "empty download"
        return True, ""
    except Exception as e:
        last_error = str(e)
        return False, str(e)


def send_big_file(chat_id, path, caption, kind="video", progress=None,
                  title=None, duration=None, width=None, height=None,
                  thumb=None):
    """Upload a local file (>50MB fine, up to MAX_BYTES) to a chat. (ok, err).

    For a video, `duration`/`width`/`height`/`thumb` are what the post is made
    of. Telethon can only work them out for itself with hachoir installed, and
    it is not — so without them every big video arrived as «0:00» with a grey
    square where the preview should be. The caller measures the file (it has
    ffprobe) and passes the answer down.
    """
    global last_error
    try:
        client = _ensure()
    except Exception as e:
        last_error = str(e)
        return False, "MTProto connect failed: %s" % e

    async def _send():
        peer = None
        for attempt in range(6):
            try:
                peer = await client.get_input_entity(int(chat_id))
                break
            except (ValueError, KeyError):
                # peer not cached yet — the update that carries it (the user's
                # button tap) may still be in flight; give it a moment
                await asyncio.sleep(1.5)
        if peer is None and int(chat_id) > 0:
            from telethon.tl.types import InputPeerUser
            peer = InputPeerUser(int(chat_id), 0)
        if peer is None:
            raise RuntimeError("peer %s unknown to MTProto session" % chat_id)
        kwargs = {}
        if kind == "video":
            kwargs["supports_streaming"] = True
            if thumb and os.path.exists(str(thumb)):
                kwargs["thumb"] = str(thumb)
            if duration or width or height:
                from telethon.tl.types import DocumentAttributeVideo
                kwargs["attributes"] = [DocumentAttributeVideo(
                    duration=int(duration or 0), w=int(width or 0),
                    h=int(height or 0), supports_streaming=True)]
        elif kind == "audio":
            from telethon.tl.types import DocumentAttributeAudio
            kwargs["attributes"] = [DocumentAttributeAudio(
                duration=int(duration or 0), title=(title or None))]
        else:
            kwargs["force_document"] = True
        size = os.path.getsize(str(path))
        upload = str(path)
        if size >= 10 * 1024 * 1024:
            # saveBigFilePart territory — stripe it over parallel connections
            # (progress is reported by the upload; send_file then only wraps
            # the already-uploaded handle in the actual message)
            try:
                upload = await _fast_upload(client, str(path), size, progress)
            except Exception:
                upload = str(path)
        await client.send_file(peer, upload, caption=caption[:1000],
                               parse_mode="html",
                               progress_callback=(
                                   None if not isinstance(upload, str)
                                   else _async_progress(progress,
                                                        asyncio.get_running_loop())),
                               **kwargs)

    try:
        asyncio.run_coroutine_threadsafe(_send(), _loop).result(7200)
        return True, ""
    except Exception as e:
        last_error = str(e)
        return False, str(e)
