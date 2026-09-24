"""The test site's outbox: everything it would have sent, caught in a box.

WHY
---
Before this existed, every release container carried the *real* customer
credentials — `GOLD_BOT_TOKEN` and `RESEND_API_KEY` were copied in wholesale by
a `GOLD_*` prefix rule — and `gold_shop` reads that key at request time. So a
half-finished build on the test site could email a real customer or message
them on the real bot, and nothing in the release machinery could have stopped
it, because the send never crossed the publish boundary at all.

Now the test lane gets placeholder credentials and this module. Each of the
three ways عیار talks to a human — Resend for email, Web Push for
notifications, Telegram for the shop bot — funnels through exactly one
transport function, and each one asks here first.

A capture returns the *shape* of a success, so the calling code follows its
normal path and the test site behaves like the real one. The message lands as
a JSON file that the release centre renders. That is strictly more useful than
really sending: the whole text is in one place instead of scattered across an
inbox, a phone and a browser.

Placeholder credentials rather than absent ones is deliberate. With the key
removed, `send_otp_email` refuses early and the interesting code — the body
builder, the templating, the retry policy — never runs, so the test site would
be testing a path customers never take.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

# Set only on the test lane, by ayar_lanes. Its absence is what makes this
# module inert everywhere else — there is no flag to get wrong, and the
# customer lane simply never has the variable.
ENV = "AYAR_OUTBOX"

# The placeholder that stands in for a real credential on the test lane. It is
# not a secret and is not valid anywhere; if it ever reaches a real provider
# the request fails, which is the correct outcome for a mistake.
PLACEHOLDER = "outbox-not-a-real-credential"

KEEP = 500          # newest messages retained; a test site must not fill a disk
MAX_BODY = 200_000  # per message, so one runaway payload cannot either


def directory():
    raw = (os.environ.get(ENV) or "").strip()
    return Path(raw) if raw else None


def active():
    return directory() is not None


def _trim(box):
    try:
        files = sorted(box.glob("*.json"))
    except OSError:
        return
    for stale in files[:-KEEP]:
        try:
            stale.unlink()
        except OSError:
            pass


def capture(kind, to="", subject="", body="", meta=None):
    """Record one outbound message. Returns True when it was captured.

    Never raises: a failure to write the outbox must not turn into a failure of
    the feature being tested. A dropped copy of a message that was never going
    to be sent is not worth a 500.
    """
    box = directory()
    if box is None:
        return False
    try:
        box.mkdir(parents=True, exist_ok=True)
        text = body if isinstance(body, str) else json.dumps(
            body, ensure_ascii=False, default=str)
        record = {
            "at": time.time(),
            "kind": kind,
            "to": str(to or "")[:400],
            "subject": str(subject or "")[:400],
            "body": text[:MAX_BODY],
            "meta": meta or {},
        }
        name = "%014.3f-%s.json" % (record["at"], kind)
        tmp = box / (name + ".part")
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, box / name)
        _trim(box)
    except Exception:
        pass
    return True


def read(limit=100):
    """Newest first, for the release centre."""
    box = directory()
    if box is None:
        return []
    try:
        files = sorted(box.glob("*.json"), reverse=True)[: int(limit)]
    except OSError:
        return []
    out = []
    for path in files:
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def clear():
    box = directory()
    if box is None:
        return 0
    n = 0
    for path in list(box.glob("*.json")) + list(box.glob("*.part")):
        try:
            path.unlink()
            n += 1
        except OSError:
            pass
    return n
