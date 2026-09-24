#!/usr/bin/env python3
"""Tiny process boundary around the isolated Shazam fingerprint runtime.

The main app carries modern Pydantic/AnyIO versions for the wallet stack.
The last pure-Python Shazam fingerprint client requires their older versions,
so Docker installs it in /opt/shazam-env and this helper is the only code that
runs there.  One JSON record goes in/out; no token or application state crosses
the boundary.

Two things this does that the library's own one-liner does not, both measured
against songs already in the library on 2026-09-05:

  * it treats a THROTTLE as a throttle. Asked several times in a row the
    endpoint stops answering JSON at all (`FailedDecodeJson`), and the old
    code reported that as «this song is unknown» — which is how a wrong,
    confident guess from the language model ended up in front of a user.
    Measured: nine known Persian songs asked back to back scored 5/9, and the
    same nine spaced twenty seconds apart scored 8/9 — the four extra misses
    were the endpoint refusing, not the catalogue. Each window is now retried
    after a pause, and when the provider never answered at all the caller is
    told THAT instead of being told the song is unknown.

  * it tries SEVERAL windows of the recording when the recording is long
    enough to have more than one. `recognize_song()` builds a single signature
    and stops, so a window that lands on an intro or a shouted DJ tag is the
    whole answer.
"""
import asyncio
import json
import sys

from pydub import AudioSegment
from shazamio import Shazam

# How many windows of one recording may be tried, and how long to wait after
# the endpoint refuses to answer. Two attempts per window: the pause is what
# gets past a throttle, and a second window is what gets past a bad few
# seconds of audio.
MAX_WINDOWS = 4
RETRY_PAUSES = (1.5, 4.0)
# A throttled endpoint does not always refuse quickly — it can simply hold the
# connection open. Somebody is standing there with a phone in the air, so both
# a single request and the whole attempt are on a clock.
REQUEST_TIMEOUT = 10.0
TOTAL_BUDGET = 32.0


def _metadata(track):
    out = {}
    for section in track.get("sections") or []:
        if str(section.get("type") or "").upper() != "SONG":
            continue
        for row in section.get("metadata") or []:
            key = str(row.get("title") or "").strip().lower()
            if key:
                out[key] = str(row.get("text") or "").strip()
    return out


def _apple_url(track):
    """A link to the RECORD, or "".

    Not every «Apple Music» action is a record: for a fingerprint that matched
    something Apple does not actually publish, Shazam offers a bare
    music.apple.com/subscribe page. That distinction is the most reliable
    signal there is that the title and performer on this match came from
    whoever uploaded it rather than from a release — so a subscribe link is
    reported as no link at all.
    """
    for option in (track.get("hub") or {}).get("options") or []:
        for action in option.get("actions") or []:
            uri = str(action.get("uri") or "")
            if not uri.startswith("https://music.apple.com/"):
                continue
            path = uri[len("https://music.apple.com/"):].split("?")[0]
            if path.startswith("subscribe") or not path.strip("/"):
                continue
            return uri
    return ""


def _record(track, confidence):
    if not isinstance(track, dict) or not track.get("title"):
        return None
    meta = _metadata(track)
    images = track.get("images") or {}
    share = track.get("share") or {}
    title = str(track.get("title") or "").strip()
    artist = str(track.get("subtitle") or "").strip()
    return {
        "title": title,
        "artist": artist,
        "album": meta.get("album", ""),
        "year": (meta.get("released", "") or meta.get("release date", ""))[-4:],
        "cover": str(images.get("coverarthq") or images.get("coverart") or
                     share.get("image") or ""),
        "confidence": confidence,
        "query": (artist + " " + title).strip(),
        "verified": True,
        "provider": "shazam",
        "source_url": _apple_url(track) or str(share.get("href") or ""),
        "provider_id": str(track.get("key") or ""),
    }


def _signatures(shazam, path, limit):
    """Successive fingerprints of one recording, earliest first.

    The generator stops when fewer than 128 samples are left UNPROCESSED —
    `len(input_pending_processing) - samples_processed`, not the length of the
    buffer, which never shrinks. Looping on the length instead spins forever
    the moment the recording runs out; that is the library's own published
    loop, and it is why the first version of this helper hung for ninety
    seconds on every clip.
    """
    audio = shazam.normalize_audio_data(AudioSegment.from_file(path))
    gen = shazam.create_signature_generator(audio)
    out = []
    while len(out) < limit:
        if len(gen.input_pending_processing) - gen.samples_processed < 128:
            break
        sig = gen.get_next_signature()
        if not sig:
            break
        out.append(sig)
    return out


async def _recognize(path):
    shazam = Shazam()
    sigs = _signatures(shazam, path, MAX_WINDOWS)
    if not sigs:
        return [], False
    deadline = asyncio.get_running_loop().time() + TOTAL_BUDGET
    refused = 0
    for sig in sigs:
        for pause in (0.0,) + RETRY_PAUSES:
            if asyncio.get_running_loop().time() >= deadline:
                return [], True
            if pause:
                await asyncio.sleep(pause)
            try:
                doc = await asyncio.wait_for(
                    shazam.send_recognize_request(sig), REQUEST_TIMEOUT)
            except Exception:
                refused += 1
                continue           # not an answer: the endpoint said nothing
            row = _record((doc or {}).get("track") or {}, "high")
            if row:
                return [row], False
            break                  # a real «no match» for this window
    # Nothing matched. Whether that means «unknown song» or «we were never
    # allowed to ask» is the difference between an honest miss and a guess
    # dressed up as a result.
    return [], refused >= len(sigs)


async def _main(mode, value):
    if mode == "recognize":
        return await _recognize(value)
    raise ValueError("unknown mode")


if __name__ == "__main__":
    try:
        mode = sys.argv[1]
        value = sys.argv[2]
        matches, throttled = asyncio.run(_main(mode, value))
        print(json.dumps({"ok": True, "matches": matches,
                          "throttled": bool(throttled)},
                         ensure_ascii=False, separators=(",", ":")))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__},
                         separators=(",", ":")))
        raise SystemExit(1)
