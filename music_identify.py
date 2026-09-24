"""music_identify.py — «تشخیص آهنگ»: what song is this?

Two ways in, because a person only ever has one of them:

  * the song is playing NEAR them — eight seconds of microphone;
  * a line of it is stuck in their HEAD — whatever they can type.

Both come out the same door: a short, ranked list of real records, each with
real artwork, and each with enough identity to go and FETCH.

──────────────────────────────────────────────────────────────────────────────
How the audio path works
──────────────────────────────────────────────────────────────────────────────
The recording is matched by an acoustic fingerprint, not guessed from words.
An official AudD account is used first when its token is configured; otherwise
the image's isolated Shazam client compares the clip with Shazam's catalogue.
Only when neither fingerprint provider has a match is a multimodal model asked
to listen. A model answer is never shown on its own: title AND artist must be
confirmed by a music catalogue before the UI calls it a recognised record.

This ordering matters. It handles instrumental passages and unfamiliar
languages far better than lyric inference, while noisy or unknown clips become
an honest empty result instead of a confident but unrelated song.

The text path skips the listening and starts at the same place: a lyric, a
half-remembered title, a "the one that goes…".

──────────────────────────────────────────────────────────────────────────────
Adding one to the library
──────────────────────────────────────────────────────────────────────────────
A recognised song is a NAME, not a file. To become a track it has to arrive
the way every other track arrives — as an audio post in the user's own
channel, which the existing channel ingest picks up on its own. So the audio
is fetched, tagged with the title and artist that were confirmed, and posted
by the bot to that channel. Nothing about the library's model changes; this is
just another way for a song to land in it.
"""

import json
import difflib
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request

# Injected at boot by app.py, so this module owns no keys, no bot token and no
# opinion about which model answers.
_generate = None          # (body_bytes, **kw) -> (response_dict, model_name)
_send_audio = None        # (chat_id, path, title, artist, duration) -> bool
_cookies_for = None       # (platform) -> path to a cookie jar, or None
_log = None


class IdentifyError(Exception):
    """Something the user should be told, in their own words."""


def init(generate=None, send_audio=None, cookies_for=None, log=None):
    global _generate, _send_audio, _cookies_for, _log
    _generate = generate
    _send_audio = send_audio
    _cookies_for = cookies_for
    _log = log


def _note(kind, detail):
    if callable(_log):
        try:
            _log(kind, detail[:300])
        except Exception:
            pass


# A clip is capped in three places on the way in, because base64 of a
# microphone recording is the one request on this server whose size a page
# gets to choose.
MAX_CLIP_BYTES = 2 * 1024 * 1024
MAX_CLIP_SECONDS = 14
MAX_TEXT_CHARS = 400

# yt-dlp will not be allowed to hand back a "song" bigger than this. A single
# track is a few megabytes; anything far past that is a mix, a full album rip
# or a video, and none of those belong in a library as one track.
MAX_FETCH_BYTES = 40 * 1024 * 1024
FETCH_TIMEOUT = 210

# Provider order: an official fingerprint service when the owner supplies its
# token, then the isolated Shazam fingerprint runtime that ships in the image.
# The multimodal model is only a last-resort, catalogue-verified path; it is no
# longer allowed to present an unchecked guess as a recognised record.
AUDD_ENDPOINT = "https://api.audd.io/"
SHAZAM_PYTHON = os.environ.get("SHAZAM_PYTHON", "/opt/shazam-env/bin/python")
SHAZAM_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "shazam_provider.py")
# The helper spends its own budget retrying past a throttle; this only has to
# be longer than that budget so a real answer is never cut off on our side.
SHAZAM_TIMEOUT = 75


def _audd_recognize(raw, mime):
    """(rows, answered). `answered` is False when the service never replied —
    no token, or a request that failed — which is a different fact from «this
    song is not in the catalogue»."""
    token = str(os.environ.get("AUDD_API_TOKEN") or "").strip()
    if not token or not raw:
        return [], False
    boundary = "----mohsenmusic" + os.urandom(8).hex()
    fields = [("api_token", token),
              ("return", "apple_music,spotify")]
    parts = []
    for name, value in fields:
        parts.extend([
            ("--%s\r\n" % boundary).encode(),
            ('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode(),
            str(value).encode(), b"\r\n",
        ])
    parts.extend([
        ("--%s\r\n" % boundary).encode(),
        b'Content-Disposition: form-data; name="file"; filename="clip"\r\n',
        ("Content-Type: %s\r\n\r\n" % (mime or "application/octet-stream")).encode(),
        raw, b"\r\n", ("--%s--\r\n" % boundary).encode(),
    ])
    req = urllib.request.Request(
        AUDD_ENDPOINT, data=b"".join(parts), method="POST",
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary,
                 "User-Agent": "mohsen-music/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=18) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        _note("warn", "audd fingerprint failed: %s" % type(exc).__name__)
        return [], False
    hit = (doc or {}).get("result") or {}
    if not isinstance(hit, dict) or not hit.get("title"):
        return [], True
    apple = hit.get("apple_music") or {}
    artwork = (apple.get("artwork") or {}).get("url") or ""
    artwork = str(artwork).replace("{w}", "600").replace("{h}", "600")
    artist = str(hit.get("artist") or "").strip()
    title = str(hit.get("title") or "").strip()
    return [{
        "title": title, "artist": artist,
        "album": str(hit.get("album") or "").strip(),
        "cover": artwork,
        "year": str(hit.get("release_date") or "")[:4],
        "confidence": "high", "query": (artist + " " + title).strip(),
        "verified": True, "provider": "audd",
        "source_url": str(hit.get("song_link") or ""),
        "provider_id": str((hit.get("external_ids") or {}).get("isrc") or ""),
    }], True


def _shazam_call(mode, value, timeout):
    """(rows, answered).

    `answered` False means the fingerprint service never gave a verdict —
    the helper could not run, or the endpoint refused to answer at all. That
    is NOT «unknown song», and treating it as one is what let a language
    model's confident guess stand in for a recognition.
    """
    if not (os.path.exists(SHAZAM_PYTHON) and os.path.exists(SHAZAM_HELPER)):
        return [], False
    try:
        proc = subprocess.run([SHAZAM_PYTHON, SHAZAM_HELPER, mode, value],
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _note("warn", "shazam %s failed: %s" % (mode, type(exc).__name__))
        return [], False
    try:
        doc = json.loads(proc.stdout.decode("utf-8", "replace"))
    except (ValueError, UnicodeError):
        doc = {}
    if proc.returncode or not doc.get("ok"):
        _note("warn", "shazam %s returned %s" %
              (mode, str(doc.get("error") or proc.returncode)[:80]))
        return [], False
    rows = [row for row in (doc.get("matches") or [])
            if isinstance(row, dict) and row.get("title")][:8]
    if not rows and doc.get("throttled"):
        _note("warn", "shazam %s was throttled" % mode)
        return [], False
    return rows, True


def _shazam_recognize(raw, mime):
    suffix = ".webm"
    low = str(mime or "").lower()
    if "mp4" in low or "m4a" in low:
        suffix = ".m4a"
    elif "ogg" in low:
        suffix = ".ogg"
    with tempfile.TemporaryDirectory(prefix="ident-fingerprint-") as tmp:
        path = os.path.join(tmp, "clip" + suffix)
        with open(path, "wb") as fh:
            fh.write(raw)
        return _shazam_call("recognize", path, SHAZAM_TIMEOUT)


# ---------------------------------------------------------------------------
# Audio in
# ---------------------------------------------------------------------------

def _ffmpeg():
    path = shutil.which("ffmpeg")
    if not path:
        raise IdentifyError("تبدیل صدا روی این سرور در دسترس نیست.")
    return path


def to_model_audio(raw, mime="audio/webm", seconds=MAX_CLIP_SECONDS):
    """Whatever the browser recorded -> 16 kHz mono FLAC.

    MediaRecorder gives WebM/Opus on Android and Chrome and MP4/AAC on iOS;
    neither is a format to bet a request on. 16 kHz mono is all a recogniser
    can use — speech and melody live far below 8 kHz — and FLAC keeps it
    lossless at roughly a tenth of the size of the WAV, which matters because
    this whole payload travels twice.
    """
    if not raw:
        raise IdentifyError("چیزی ضبط نشد.")
    if len(raw) > MAX_CLIP_BYTES:
        raise IdentifyError("این ضبط برای فرستادن خیلی بزرگ است.")
    with tempfile.TemporaryDirectory(prefix="ident-") as tmp:
        src = os.path.join(tmp, "in.bin")
        dst = os.path.join(tmp, "out.flac")
        with open(src, "wb") as fh:
            fh.write(raw)
        cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
               "-i", src, "-t", str(int(seconds)),
               "-ac", "1", "-ar", "16000", "-vn",
               # Loudness normalisation, because the whole point is a phone
               # held across a room: a quiet clip and a clipped one are both
               # harder to recognise than an even one.
               "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
               "-f", "flac", dst]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise IdentifyError("تبدیل صدا خیلی طول کشید.")
        if proc.returncode != 0 or not os.path.exists(dst):
            _note("warn", "identify ffmpeg failed: %s"
                  % proc.stderr.decode("utf-8", "replace")[:200])
            raise IdentifyError("این ضبط خوانده نشد.")
        with open(dst, "rb") as fh:
            return fh.read()


# ---------------------------------------------------------------------------
# Asking the model
# ---------------------------------------------------------------------------

_PROMPT = """You identify songs. Answer with JSON only — no prose, no code fence.

{lead}

Return this exact shape:
{{"heard": "<any lyrics you actually made out, verbatim, or \\"\\">",
  "language": "<the language being sung, e.g. Persian, English>",
  "candidates": [
    {{"title": "<song title in its own script>",
      "title_latin": "<the same title transliterated to Latin, or \\"\\">",
      "artist": "<performer name>",
      "artist_latin": "<the same name in Latin, or \\"\\">",
      "confidence": "high|medium|low"}}
  ]}}

Rules that matter:
- Up to 5 candidates, best first. An empty list is a valid, honest answer.
- Persian, Afghan and Tajik songs are the most likely case here, then English,
  then anything else. Give Persian titles in Persian script AND in Latin.
- Never invent an artist to make a guess look complete. If you heard the words
  but do not know the song, return the words in "heard" and no candidates.
- "high" means you are sure of the recording, not that the lyrics are common.
"""

_LEAD_AUDIO = ("Listen to this recording. It was captured by a phone held near "
               "a speaker, so expect room noise. Identify the song being "
               "played.")


def _lead_text(text):
    return ("Somebody is trying to find a song from what they remember of it. "
            "This is all they could give you — it may be a line of the lyrics, "
            "a mangled title, a performer's name, or a description:\n\n"
            "\"\"\"%s\"\"\"" % text)


def _ask_model(parts, has_audio):
    if not callable(_generate):
        raise IdentifyError("تشخیص آهنگ روی این سرور پیکربندی نشده است.")
    body = json.dumps({
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            # Identification is recall, not invention.
            "temperature": 0.1,
            "responseMimeType": "application/json",
            # Five candidates in two scripts is a few hundred tokens; the
            # ceiling is here so the answer cannot be cut off mid-object,
            # which is exactly how a whole search once came back empty.
            "maxOutputTokens": 2048,
        },
    }).encode()
    try:
        data, _model = _generate(
            body,
            timeout=45 if has_audio else 20,
            purpose="music_identify",
            task_kind="audio" if has_audio else "text",
        )
    except Exception as exc:
        _note("warn", "identify model failed: %s" % exc)
        raise IdentifyError("تشخیص انجام نشد؛ کمی بعد دوباره امتحان کن.")
    return _parse_answer(data)


def _salvage(text):
    """What a truncated answer still tells us.

    Every candidate the model finished writing is a complete `{...}` object,
    so they survive the cut even though the document around them does not.
    """
    rows = []
    for chunk in re.finditer(r"\{[^{}]*\}", text):
        try:
            obj = json.loads(chunk.group(0))
        except ValueError:
            continue
        if isinstance(obj, dict) and str(obj.get("title") or "").strip():
            rows.append(obj)
    if not rows:
        return None
    heard = re.search(r'"heard"\s*:\s*"([^"]*)"', text)
    return {"heard": heard.group(1) if heard else "",
            "language": "", "candidates": rows}


def _parse_answer(data):
    text = ""
    for cand in (data or {}).get("candidates") or []:
        for part in ((cand.get("content") or {}).get("parts") or []):
            if part.get("text"):
                text += part["text"]
    text = text.strip()
    if not text:
        return {"heard": "", "language": "", "candidates": []}
    # responseMimeType asks for JSON and usually gets it; a model that wraps it
    # in a fence anyway should not cost the user their recording.
    fence = re.search(r"\{.*\}", text, re.S)
    if fence:
        text = fence.group(0)
    try:
        doc = json.loads(text)
    except ValueError:
        # An answer cut off mid-object is not an answer with nothing in it.
        # Seen on this server: three complete candidates and then the stream
        # ended inside the fourth, and the whole search returned empty.
        doc = _salvage(text)
        if not doc:
            _note("warn", "identify answer was not JSON: %s" % text[:160])
            return {"heard": "", "language": "", "candidates": []}
        _note("warn", "identify answer was cut short; kept %d candidate(s)"
              % len(doc.get("candidates") or []))
    if not isinstance(doc, dict):
        return {"heard": "", "language": "", "candidates": []}
    out = []
    for c in (doc.get("candidates") or [])[:5]:
        if not isinstance(c, dict):
            continue
        title = str(c.get("title") or "").strip()
        artist = str(c.get("artist") or "").strip()
        if not title:
            continue
        conf = str(c.get("confidence") or "low").lower()
        out.append({
            "title": title[:120],
            "title_latin": str(c.get("title_latin") or "").strip()[:120],
            "artist": artist[:120],
            "artist_latin": str(c.get("artist_latin") or "").strip()[:120],
            "confidence": conf if conf in ("high", "medium", "low") else "low",
        })
    return {
        "heard": str(doc.get("heard") or "")[:600],
        "language": str(doc.get("language") or "")[:40],
        "candidates": out,
    }


# ---------------------------------------------------------------------------
# Checking the guess against a real catalogue
# ---------------------------------------------------------------------------
# The model supplies the guess; this supplies the fact. Apple's search endpoint
# is public, needs no key, and — the reason it is the right one here — carries
# Persian releases and their artwork, which is what makes a result look like a
# record instead of like a sentence.

ITUNES_SEARCH = "https://itunes.apple.com/search"


def _catalogue_lookup(term, limit=5, timeout=8):
    if not term.strip():
        return []
    url = ITUNES_SEARCH + "?" + urllib.parse.urlencode({
        "term": term, "entity": "song", "limit": limit, "media": "music",
    })
    req = urllib.request.Request(url, headers={"User-Agent": "mohsen-music/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        _note("warn", "itunes lookup failed: %s" % exc)
        return []
    out = []
    for r in (doc.get("results") or []):
        art = str(r.get("artworkUrl100") or "")
        if art:
            # The 100px URL is a template; the same path serves any size.
            art = art.replace("100x100bb", "500x500bb")
        out.append({
            "title": str(r.get("trackName") or "").strip(),
            "artist": str(r.get("artistName") or "").strip(),
            "album": str(r.get("collectionName") or "").strip(),
            "cover": art,
            "year": str(r.get("releaseDate") or "")[:4],
            "duration_ms": int(r.get("trackTimeMillis") or 0),
            "source_url": str(r.get("trackViewUrl") or ""),
        })
    return out


def _norm(s):
    """A loose key for «is this the same song», tolerant of the punctuation
    and the shop names that infest this metadata."""
    s = str(s or "").lower()
    s = re.sub(r"[\(\[].*?[\)\]]", " ", s)          # (Original Mix), [HQ]
    s = re.sub(r"[^0-9a-z؀-ۿ]+", " ", s)
    return " ".join(s.split())


def _flat_norm(s):
    """Like _norm, but keep words inside brackets for version checks."""
    s = str(s or "").lower()
    s = re.sub(r"[^0-9a-z؀-ۿ]+", " ", s)
    return " ".join(s.split())


def _same_name(want, got, floor=.58):
    want, got = _norm(want), _norm(got)
    if not want or not got:
        return False
    if want in got or got in want:
        return True
    wa, ga = set(want.split()), set(got.split())
    overlap = len(wa & ga) / float(max(1, min(len(wa), len(ga))))
    return overlap >= .66 or difflib.SequenceMatcher(None, want, got).ratio() >= floor


def _strong_title(want, got):
    """A title match tight enough to stand WITHOUT an artist to back it up."""
    want, got = _norm(want), _norm(got)
    if not want or not got or len(want) < 3:
        return False
    if want == got:
        return True
    # «Kam Avordam» vs «Kam Avordam (Remix)» is the same title; «Kam» is not.
    if (want in got or got in want) and \
            min(len(want), len(got)) / float(max(len(want), len(got))) >= .6:
        return True
    return difflib.SequenceMatcher(None, want, got).ratio() >= .86


def _confirm_by_title(candidate, limit=2):
    """Records that carry this TITLE, whoever actually performs them.

    The model is good at the words and bad at the name behind them: asked
    about «دیگه کم آوردم…» it answered «کم آوردم» by «مسین», a performer who
    does not exist. Verification demanded the title AND that artist, found no
    such record, and returned nothing at all — so a lyric search answered
    every single time with an empty screen.

    The title is the part worth trusting. Searched on its own it finds the real
    records («Kam Avordam» — Mehdi Ahmadvand, Ehsan Vaziri), and the artist
    then comes from the catalogue instead of from the guess. Several are
    returned on purpose: two different songs really can share a title, and a
    short honest list is what the user picks from.
    """
    out = []
    seen = set()
    for want_title in (candidate.get("title"), candidate.get("title_latin")):
        want_title = str(want_title or "").strip()
        if not want_title or len(out) >= limit:
            continue
        for hit in _catalogue_lookup(want_title, limit=6):
            if not hit["title"] or not hit["artist"]:
                continue
            if not _strong_title(want_title, hit["title"]):
                continue
            version = _flat_norm(hit["title"])
            if any(bad in version and bad not in _flat_norm(want_title)
                   for bad in _BAD_VARIANTS):
                continue                       # a remix is not the record
            key = (_norm(hit["title"]), _norm(hit["artist"]))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "title": hit["title"],
                # The catalogue's performer is a fact; the model's was a guess.
                "artist": hit["artist"],
                "album": hit["album"],
                "cover": hit["cover"],
                "year": hit["year"],
                # Never «high»: the words were matched, the performer was not
                # something anybody confirmed.
                "confidence": "low",
                "query": ("%s %s" % (hit["artist"], hit["title"])).strip(),
                "verified": True,
                "provider": "apple_catalogue",
                "source_url": hit.get("source_url") or "",
                "duration_ms": hit.get("duration_ms") or 0,
            })
            if len(out) >= limit:
                break
    return out


def _confirm(candidate):
    """Turn one model guess into a presentable record.

    A catalogue hit must agree about the title and, when supplied, the artist.
    The internal unverified row lets callers distinguish a miss, but audio and
    text entry points filter it out before anything is called recognised.
    """
    # Each attempt carries the title it was SEARCHED with, and the comparison
    # uses that one. Comparing a Persian title against a Latin catalogue hit
    # can never match — which is exactly how «بهت قول میدم» came back with no
    # artwork even though a search for "Behet Ghol Midam" finds it.
    tries = []
    title, artist = candidate["title"], candidate["artist"]
    if title and artist:
        tries.append((title, artist, (title + " " + artist).strip()))
    latin_title = candidate.get("title_latin")
    latin_artist = candidate.get("artist_latin")
    if latin_title and latin_artist:
        tries.append((latin_title, latin_artist,
                      (latin_title + " " + latin_artist).strip()))
    for want_title, want_artist, term in tries:
        for hit in _catalogue_lookup(term):
            # A common title alone is not confirmation. The old code accepted
            # the first same-titled record even when the performer was wholly
            # different — the main source of confidently wrong answers.
            if _same_name(want_title, hit["title"]) and \
                    (not want_artist or _same_name(want_artist, hit["artist"], .54)):
                # A catalogue can prove the song identity with a Live/Remix
                # edition even when the user asked for the studio recording.
                # Keep its verified artist/artwork, but never silently change
                # the requested edition or feed that variant into downloading.
                wanted_version = _flat_norm(want_title)
                hit_version = _flat_norm(hit["title"])
                variant_mismatch = any(
                    bad in hit_version and bad not in wanted_version
                    for bad in _BAD_VARIANTS)
                return {
                    "title": candidate["title"] if variant_mismatch else
                             (hit["title"] or candidate["title"]),
                    "artist": candidate["artist"] if variant_mismatch else
                              (hit["artist"] or candidate["artist"]),
                    "album": hit["album"],
                    "cover": hit["cover"],
                    "year": hit["year"],
                    "confidence": candidate["confidence"],
                    "query": term if variant_mismatch else
                             ("%s %s" % (hit["artist"], hit["title"])).strip(),
                    "verified": True,
                    "provider": "apple_catalogue",
                    "source_url": "" if variant_mismatch else
                                  (hit.get("source_url") or ""),
                    "duration_ms": 0 if variant_mismatch else
                                   (hit.get("duration_ms") or 0),
                }
    return {
        "title": candidate["title"],
        "artist": candidate["artist"],
        "album": "",
        "cover": "",
        "year": "",
        "confidence": candidate["confidence"],
        "query": ("%s %s" % (candidate.get("artist_latin") or candidate["artist"],
                             candidate.get("title_latin") or candidate["title"])).strip(),
        "verified": False,
        "provider": "model_guess", "source_url": "", "duration_ms": 0,
    }


# ---------------------------------------------------------------------------
# The two entry points
# ---------------------------------------------------------------------------

def _mark(rows, sure):
    """Say, on every row, whether a FINGERPRINT stands behind it.

    The screen shows one song large with its artwork, and that is a promise.
    It is only honest when the spectral shape of the recording was matched;
    a language model that heard some words and knew a song with those words
    is a suggestion, and the app has to be able to tell the two apart.
    """
    for row in rows:
        row["sure"] = bool(sure)
    return rows


_RECORD_LINK = re.compile(r"music\.apple\.com/[^?]*/(?:album|song)/", re.I)


def _catalogue_backs(row):
    """Is there a real RELEASE behind this fingerprint match?

    A fingerprint matches a recording, not a name — and Persian music reaches
    these catalogues through re-uploads, so the title and performer that come
    back are sometimes the uploader's shop instead of the song's. Measured on
    a track whose own ID3 tag says «Bi Hessi — Mehdi Ahmadvand»: the
    fingerprint answered «Skynights — Taraneh Music», with high confidence,
    from three different windows of the recording.

    Two things separate that from a real answer, and both are cheap:
      * a genuine match links to the record («…/album/ta-abad-to/186…»); this
        one linked to Apple's subscribe page, which is what Shazam offers when
        Apple does not publish the thing it matched;
      * a genuine title and performer are findable in a catalogue. This pair
        is not.
    """
    if _RECORD_LINK.search(str(row.get("source_url") or "")):
        return True
    title = str(row.get("title") or "").strip()
    artist = str(row.get("artist") or "").strip()
    if not title or not artist:
        return False
    for hit in _catalogue_lookup("%s %s" % (artist, title)):
        if _same_name(title, hit["title"]) and _same_name(artist, hit["artist"], .54):
            return True
    return False


def _model_candidates(raw, mime, seconds, title_fallback):
    """What the model makes of the recording, as records that actually exist."""
    clip = to_model_audio(raw, mime, seconds)
    answer = _ask_model([
        {"text": _PROMPT.format(lead=_LEAD_AUDIO)},
        {"inline_data": {"mime_type": "audio/flac",
                         "data": _b64(clip)}},
    ], has_audio=True)
    return _present(answer, verified_only=True, title_fallback=title_fallback)


def identify_audio(raw, mime="audio/webm", seconds=MAX_CLIP_SECONDS):
    if not raw:
        raise IdentifyError("چیزی ضبط نشد.")
    if len(raw) > MAX_CLIP_BYTES:
        raise IdentifyError("این ضبط برای فرستادن خیلی بزرگ است.")
    # Fingerprint first. It compares the spectral shape against a catalogue;
    # unlike a language model, it cannot hallucinate a familiar singer from a
    # noisy room recording.
    exact, audd_answered = _audd_recognize(raw, mime)
    shazam_answered = False
    if not exact:
        exact, shazam_answered = _shazam_recognize(raw, mime)
    if exact:
        if _catalogue_backs(exact[0]):
            return _mark(exact, True)
        # The recording was matched; the NAME on it was not. Keep it — it is
        # still the best single answer — but stop calling it certain, and put
        # the model's reading of the same seconds underneath it, because
        # «unsure between a few» is a far better answer than one wrong one
        # presented with artwork.
        try:
            extra = _model_candidates(raw, mime, seconds, title_fallback=True)
        except IdentifyError:
            extra = []
        return _mark(_merge_matches(exact + extra, limit=8), False)
    # Did anything actually LISTEN? A provider that was throttled, timed out or
    # is not installed did not tell us this song is unknown — it told us
    # nothing. With no fingerprint standing in front of it, the model's guess
    # is allowed to look wider (the title on its own, the way the text path
    # does), because the reason audio was held to the stricter rule was that
    # two fingerprints had already had their say.
    heard_by_fingerprint = audd_answered or shazam_answered
    return _mark(_model_candidates(raw, mime, seconds,
                                   title_fallback=not heard_by_fingerprint),
                 False)


def identify_text(text):
    text = str(text or "").strip()[:MAX_TEXT_CHARS]
    if not text:
        raise IdentifyError("چیزی برای جستجو نوشته نشده.")
    try:
        answer = _ask_model([{"text": _PROMPT.format(lead=_lead_text(text))}],
                            has_audio=False)
        recalled = _present(answer, verified_only=True, title_fallback=True)
    except IdentifyError:
        # Direct catalogue search is still useful if the model ladder is down.
        recalled = []
    catalogue = [{
        "title": hit["title"], "artist": hit["artist"], "album": hit["album"],
        "cover": hit["cover"], "year": hit["year"], "confidence": "low",
        "query": ("%s %s" % (hit["artist"], hit["title"])).strip(),
        "verified": True, "provider": "apple_catalogue",
        "source_url": hit.get("source_url") or "",
        "duration_ms": hit.get("duration_ms") or 0,
    } for hit in _catalogue_lookup(text, limit=6)
        if hit["title"] and _text_result_score(text, hit) >= .64
        and _query_mentions_artist(text, hit)]
    # Words are never a fingerprint. Everything down this path is a suggestion,
    # and the screen has to say so.
    return _mark(_merge_matches(recalled + catalogue, limit=8), False)


def _text_result_score(query, row):
    q = _norm(query)
    record = _norm("%s %s" % (row.get("artist") or "", row.get("title") or ""))
    if not q or not record:
        return 0.0
    qt, rt = set(q.split()), set(record.split())
    coverage = len(qt & rt) / float(max(1, min(len(qt), len(rt))))
    sequence = difflib.SequenceMatcher(None, q, record).ratio()
    return max(coverage, sequence)


def _query_mentions_artist(query, row):
    """Direct catalogue results need an artist anchor.

    A title-only lookup is ambiguous by construction (covers and unrelated
    same-title songs are common). Lyric/title-only input goes through recall +
    title-and-artist verification; direct lookup is reserved for explicit
    inputs such as ``Queen Bohemian Rhapsody``.
    """
    query_tokens = set(_norm(query).split())
    artist_tokens = {token for token in _norm(row.get("artist") or "").split()
                     if len(token) > 1}
    return bool(query_tokens & artist_tokens)


def _merge_matches(rows, limit=8):
    out, seen = [], set()
    for row in rows:
        key = (_norm(row.get("title")), _norm(row.get("artist")))
        if not key[0] or key in seen:
            continue
        seen.add(key)
        out.append(row)
        if len(out) >= limit:
            break
    return out


def _present(answer, verified_only=False, title_fallback=False):
    """Every model candidate, as records the catalogue actually holds.

    Title-and-artist agreement first, because that is proof.

    `title_fallback` then allows the TEXT path — and only it — to search the
    title on its own when the guessed performer proves to be nobody. Audio
    keeps the strict rule: it has two fingerprint providers ahead of the
    model, so a model guess that cannot be fully confirmed is a miss, not an
    invitation to widen the net.
    """
    out = []
    seen = set()

    def add(row):
        key = (_norm(row["title"]), _norm(row["artist"]))
        if not key[0] or key in seen:
            return
        seen.add(key)
        out.append(row)

    for c in answer.get("candidates") or []:
        row = _confirm(c)
        if row.get("verified"):
            add(row)
            continue
        by_title = _confirm_by_title(c) if title_fallback else []
        if by_title:
            for hit in by_title:
                add(hit)
        elif not verified_only:
            add(row)
    return out


def _b64(blob):
    import base64
    return base64.b64encode(blob).decode("ascii")


# ---------------------------------------------------------------------------
# Fetching the song itself
# ---------------------------------------------------------------------------

def _ytdlp():
    path = shutil.which("yt-dlp")
    if not path:
        raise IdentifyError("دانلود آهنگ روی این سرور در دسترس نیست.")
    return path


def _progress(callback, percent, stage):
    if callable(callback):
        try:
            callback(max(0, min(100, int(percent))), str(stage))
        except Exception:
            pass


_BAD_VARIANTS = ("cover", "karaoke", "instrumental", "slowed", "reverb",
                 "nightcore", "sped up", "speed up", "8d", "live", "remix",
                 "acoustic")


def _video_score(entry, query, title, artist):
    shown = str((entry or {}).get("title") or "")
    channel = str((entry or {}).get("channel") or
                  (entry or {}).get("uploader") or "")
    want_title = _norm(title or query)
    want_artist = _norm(artist)
    got = _norm(shown)
    full_title = _flat_norm(shown)
    description = _flat_norm(str((entry or {}).get("description") or "")[:600])
    if not got:
        return -100.0
    seq = difflib.SequenceMatcher(None, _norm((artist + " " + title).strip() or query),
                                    got).ratio()
    title_tokens, got_tokens = set(want_title.split()), set(got.split())
    title_cover = len(title_tokens & got_tokens) / float(max(1, len(title_tokens)))
    artist_cover = 0.0
    if want_artist:
        artist_tokens = set(want_artist.split())
        artist_cover = len(artist_tokens & set(_norm(shown + " " + channel).split())) / \
            float(max(1, len(artist_tokens)))
    score = seq * 45 + title_cover * 40 + artist_cover * 25
    wanted = _flat_norm(query + " " + title)
    for bad in _BAD_VARIANTS:
        if bad in full_title and bad not in wanted:
            score -= 38
        elif bad in description and bad not in wanted:
            score -= 16
    if description.startswith("provided to youtube"):
        score += 14
    if (entry or {}).get("channel_is_verified"):
        score += 6
    duration = float((entry or {}).get("duration") or 0)
    if duration and not 70 <= duration <= 720:
        score -= 30
    return score


def _title_matches(entry, title, query):
    """Does this upload actually carry the WANTED title?

    The gate that was missing. Scoring rewarded a matching artist so heavily
    that any other song from the right artist's channel cleared the floor:
    asked for «Hamenei» by Fedi, the pick was «Talkdown Ft. Fedi - Dokhtare
    Haji» — right artist, wrong song, 227s against the record's real 149s. A
    performer is not a song.

    The title is looked for as a RUN of words, because that survives
    everything real uploads do to it — a channel prefix, «(Official Audio)», a
    second copy of the name in Persian script — while a bag of words does not:
    «A Song» is "covered" by «A Completely Different Song».
    """
    want = _norm(title or "")
    shown = _norm("%s %s" % ((entry or {}).get("title") or "",
                             (entry or {}).get("alt_title") or ""))
    if not shown:
        return False
    for candidate in (want, _norm(query)):
        if candidate and candidate in shown:
            return True
    if not want:
        return False
    # A reordered title still counts, but then EVERY word has to be there.
    want_tokens = set(want.split())
    return len(want_tokens) >= 2 and want_tokens <= set(shown.split())


def _search_youtube(term, limit=8):
    cmd = [_ytdlp(), "--flat-playlist", "--dump-single-json", "--no-warnings",
           "--playlist-end", str(int(limit))]
    jar = _cookie_jar()
    if jar:
        cmd += ["--cookies", jar]
    cmd.append("ytsearch%d:%s" % (int(limit), term))
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=55)
        doc = json.loads(proc.stdout.decode("utf-8", "replace")) \
            if proc.stdout else {}
    except Exception as exc:
        _note("warn", "identify source search failed: %s" % type(exc).__name__)
        return []
    entries = [e for e in (doc.get("entries") or []) if isinstance(e, dict)]
    if proc.returncode and not entries:
        _note("warn", "identify source search returned %s: %s" %
              (proc.returncode, proc.stderr.decode("utf-8", "replace")[:120]))
    return entries


def _entry_url(row):
    url = str((row or {}).get("webpage_url") or (row or {}).get("original_url") or "")
    if not url:
        vid = str((row or {}).get("id") or (row or {}).get("url") or "")
        if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
            url = "https://www.youtube.com/watch?v=" + vid
    return url if url.startswith("https://") else ""


# How far a candidate's length may sit from the length the catalogue gives for
# this exact recording before it stops being that recording.
DURATION_SLACK = 0.14
DURATION_FLOOR = 12          # seconds, for short songs where 14% is too tight


def _duration_ok(seconds, expected):
    if not expected or not seconds:
        return True
    return abs(float(seconds) - float(expected)) <= \
        max(DURATION_FLOOR, float(expected) * DURATION_SLACK)


def _select_youtube_result(query, title, artist, expected_seconds=0):
    """Find the ONE upload that is this record, or nothing at all.

    Two searches, because the phrasing decides what YouTube will even show:
    the plain «artist title» is what surfaces a song's own upload, while the
    old «… official audio» buried it — measured on this server, the real
    «Fedi – Hamenei» is result #1 for the plain query and absent from the
    other one entirely.

    A candidate then has to survive gates, not just outrank its neighbours: it
    must carry the title, it must be about as long as the catalogue says the
    record is, and it must not be a variant nobody asked for. Refusing is a
    valid answer here — a Google link is a far better outcome than the wrong
    song arriving in somebody's library under the right name.
    """
    terms = []
    plain = (" ".join(x for x in (artist, title) if x)).strip() or query
    terms.append(plain)
    if query and _norm(query) != _norm(plain):
        terms.append(query)
    terms.append("%s official audio" % (query or plain))
    seen, best, best_score = set(), None, 0.0
    for term in terms:
        for row in _search_youtube(term):
            url = _entry_url(row)
            if not url or url in seen:
                continue
            seen.add(url)
            if not _title_matches(row, title, query):
                continue
            if not _duration_ok(row.get("duration"), expected_seconds):
                continue
            score = _video_score(row, query, title, artist)
            if score > best_score:
                best, best_score = row, score
        if best is not None and best_score >= 42:
            break
    if best is None or best_score < 42:
        _note("warn", "identify found no confident source for %r (best %.0f)"
              % (plain[:80], best_score))
        return ""
    _note("info", "identify source: %r (%ss, %s) for %r"
          % (str(best.get("title"))[:70], best.get("duration"),
             str(best.get("channel") or best.get("uploader"))[:30], plain[:60]))
    return _entry_url(best)


def _catalogue_seconds(title, artist):
    """How long this record actually is, according to the catalogue.

    The one number that can tell a downloaded file apart from a different song
    with the same name, and it costs one search.
    """
    term = (" ".join(x for x in (str(artist or "").strip(),
                                 str(title or "").strip()) if x)).strip()
    if not term:
        return 0
    wanted = _flat_norm(title)
    for hit in _catalogue_lookup(term, limit=5):
        if not (_same_name(title, hit["title"]) and
                (not artist or _same_name(artist, hit["artist"], .54))):
            continue
        # A catalogue can answer a studio request with the Live edition — and
        # a live cut is minutes longer. Measuring the wanted recording against
        # THAT length would reject the right file, so an edition nobody asked
        # for gives no number at all rather than a wrong one.
        if any(bad in _flat_norm(hit["title"]) and bad not in wanted
               for bad in _BAD_VARIANTS):
            continue
        return int((hit.get("duration_ms") or 0) / 1000)
    return 0


def _file_seconds(path):
    probe = shutil.which("ffprobe")
    if not probe:
        return 0
    try:
        proc = subprocess.run(
            [probe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, timeout=30)
        return int(float(proc.stdout.decode("utf-8", "replace").strip() or 0))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def fetch_audio(query, title="", artist="", workdir=None, cover="", progress=None):
    """Find one audio track for a confirmed name, as an MP3 on disk.

    Deliberately a SEARCH, not a URL: the caller has a title and an artist,
    never a link, and letting a caller pass a URL through to yt-dlp would turn
    this into an open downloader for anything on the internet.
    """
    query = str(query or "").strip()
    if not query:
        raise IdentifyError("برای این آهنگ چیزی برای جستجو نیست.")
    # Strip everything a search term has no business carrying.
    query = re.sub(r"[\r\n\"']+", " ", query)[:160].strip()
    own_dir = workdir is None
    workdir = workdir or tempfile.mkdtemp(prefix="ident-fetch-")
    out_tpl = os.path.join(workdir, "song.%(ext)s")
    _progress(progress, 8, "searching")
    expected = _catalogue_seconds(title, artist)
    selected = _select_youtube_result(query, title, artist, expected)
    if not selected:
        # Nothing that is provably this record. The old code fell through to
        # «download whatever ytsearch1 ranks first», which is precisely how a
        # different song arrived wearing the right title and artist tag.
        _cleanup(workdir if own_dir else None)
        raise IdentifyError("فایل مطمئنی از این آهنگ پیدا نشد.")
    _progress(progress, 20, "downloading")
    cmd = [
        _ytdlp(), "--no-playlist", "--no-warnings", "--quiet",
        "--no-progress",
        # Retries, because the first answer from a search is often a video
        # that turns out to be region-locked or age-gated.
        "--retries", "3", "--fragment-retries", "3",
        # Measured on this server: for a lot of YouTube videos no audio-only
        # format is offered at all and the only rendition is the muxed one, so
        # a selector that stops at `bestaudio` fails with «Requested format is
        # not available». --extract-audio strips the video off afterwards
        # either way, so falling through to `best` costs bandwidth, not
        # correctness — and --max-filesize still bounds it.
        "-f", "bestaudio[filesize<40M]/bestaudio/best",
        "--extract-audio", "--audio-format", "mp3", "--audio-quality", "0",
        "--max-filesize", str(MAX_FETCH_BYTES),
        # One result, and only a track-shaped one: an hour-long upload is a
        # mix or a full album, not the song that was recognised.
        "--match-filter", "duration < 900",
        "-o", out_tpl,
    ]
    # YouTube answers an anonymous request with «Sign in to confirm you're not
    # a bot» — measured on this server, not assumed. The downloader already
    # keeps a managed jar for exactly this; recognition uses the SAME one
    # rather than growing a second, differently-stale copy.
    jar = _cookie_jar()
    if jar:
        cmd += ["--cookies", jar]
    # Always the one upload that survived the gates above. Never a URL the
    # Mini App supplied, and never «whatever came first».
    cmd.append(selected)
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        _cleanup(workdir if own_dir else None)
        raise IdentifyError("پیدا کردن این آهنگ خیلی طول کشید.")
    found = None
    for name in sorted(os.listdir(workdir)):
        if name.startswith("song.") and name.endswith(".mp3"):
            found = os.path.join(workdir, name)
            break
    if not found:
        _note("warn", "identify fetch found nothing: %s"
              % proc.stderr.decode("utf-8", "replace")[:200])
        _cleanup(workdir if own_dir else None)
        raise IdentifyError("فایل این آهنگ پیدا نشد.")
    size = os.path.getsize(found)
    if size > MAX_FETCH_BYTES:
        _cleanup(workdir if own_dir else None)
        raise IdentifyError("فایل این آهنگ خیلی بزرگ بود.")
    # The last gate, on the bytes themselves rather than on a search result's
    # promise. A file that is not the right LENGTH is not the right song, and
    # it is about to be tagged with somebody's name and posted to a channel.
    got_seconds = _file_seconds(found)
    if not _duration_ok(got_seconds, expected):
        _note("warn", "identify rejected %ss file for a %ss record (%r)"
              % (got_seconds, expected, (title or query)[:60]))
        _cleanup(workdir if own_dir else None)
        raise IdentifyError("فایلی که پیدا شد با خودِ این آهنگ جور نبود.")
    _progress(progress, 72, "preparing")
    tagged = _retag(found, title, artist, cover)
    _progress(progress, 82, "prepared")
    return tagged, workdir


def _cookie_jar():
    if not callable(_cookies_for):
        return None
    try:
        path = _cookies_for("youtube")
    except Exception as exc:
        _note("warn", "identify cookies unavailable: %s" % exc)
        return None
    return path if path and os.path.exists(path) else None


def _safe_cover(cover, workdir):
    try:
        parsed = urllib.parse.urlparse(str(cover or ""))
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not (host == "mzstatic.com" or
                host.endswith(".mzstatic.com") or host.endswith(".shazam.com")):
            return ""
        req = urllib.request.Request(cover, headers={"User-Agent": "mohsen-music/2.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = resp.read(2 * 1024 * 1024 + 1)
        if not data or len(data) > 2 * 1024 * 1024:
            return ""
        dst = os.path.join(workdir, "cover.jpg")
        with open(dst, "wb") as fh:
            fh.write(data)
        return dst
    except Exception:
        return ""


def _retag(path, title, artist, cover=""):
    """Write the CONFIRMED title and artist into the file.

    Whatever this came from is named after an upload channel, and that name is
    what the library would otherwise show forever — the exact problem the
    library's own `clean_name` exists to undo. Better to never create it.
    """
    if not title and not artist:
        return path
    out = os.path.join(os.path.dirname(path), "tagged.mp3")
    artwork = _safe_cover(cover, os.path.dirname(path))
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
           "-i", path]
    if artwork:
        cmd += ["-i", artwork, "-map", "0:a", "-map", "1:v",
                "-c:a", "copy", "-c:v", "mjpeg",
                "-metadata:s:v", "title=Album cover",
                "-metadata:s:v", "comment=Cover (front)"]
    else:
        cmd += ["-c", "copy"]
    cmd += [
           "-metadata", "title=%s" % (title or ""),
           "-metadata", "artist=%s" % (artist or ""),
           "-metadata", "album=%s" % (artist or ""),
           "-id3v2_version", "3", out]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return path
    if proc.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    return path


def _cleanup(workdir):
    if workdir:
        shutil.rmtree(workdir, ignore_errors=True)


def fallback_link(title, artist=""):
    label = " ".join(x for x in (str(artist or "").strip(),
                                  str(title or "").strip(), "دانلود") if x)
    return "https://www.google.com/search?" + urllib.parse.urlencode({"q": label})


def add_to_channel(chat_id, query, title="", artist="", cover="", progress=None):
    """Fetch the recognised song and post it to the user's own channel.

    Returns the id of the message that was posted, so the caller can turn it
    into a track at once instead of waiting for an update about a message the
    bot sent itself. Zero means «posted, but Telegram did not say where».
    """
    if not callable(_send_audio):
        raise IdentifyError("ارسال به کانال در دسترس نیست.")
    _progress(progress, 3, "queued")
    path, workdir = fetch_audio(query, title, artist, cover=cover,
                                progress=progress)
    try:
        _progress(progress, 88, "sending")
        sent = _send_audio(chat_id, path, title, artist)
        if not sent:
            raise IdentifyError("فرستادن آهنگ به کانال انجام نشد.")
    finally:
        _cleanup(workdir)
    _progress(progress, 100, "done")
    if isinstance(sent, bool):
        return 0                     # a sender that only says «yes»
    try:
        return int(sent)
    except (TypeError, ValueError):
        return 0
