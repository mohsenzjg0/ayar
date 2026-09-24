"""Telegram for the release system: the seven things Mohsen must hear about.

Deliberately self-contained rather than importing `ops`. The gateway runs as a
host service outside every container, and `ops` expects the application's data
directory to exist beneath it; coupling the one component that reports failures
to the layout of the component that fails is how a failure goes unreported.

The destination is the same as the deploy notice — Mohsen's own bot, his own
chat. @AyarDevelopBot has no part in any of this and never sends a word: it
belongs to customers and he may switch it off whenever he likes without the
release system noticing.

The approval code goes out through here too. Telegram never hands a bot the
messages it sent, so a code that leaves this function cannot be read back by
anything on this machine — not by the agent, not by anything holding the token.
That one-way property is the whole reason approval works this way.
"""

import atexit
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("AYAR_STATE", "/var/lib/ayar-release"))
SEEN = STATE / "notify-state.json"
API = "https://api.telegram.org/bot%s/sendMessage"

_lock = threading.Lock()
_threads: list[threading.Thread] = []

# Synchronous send, for tests and for the CLI where the process exits straight
# after and a daemon thread would be killed mid-flight.
SYNC = os.environ.get("AYAR_NOTIFY_SYNC") == "1"
TRANSPORT = None          # swapped by tests; production leaves it alone


def flush(timeout: float = 5.0):
    """Wait for all in-flight notification threads to complete."""
    start = time.time()
    for t in list(_threads):
        rem = max(0.1, timeout - (time.time() - start))
        t.join(timeout=rem)
    _threads.clear()


atexit.register(flush)


def creds():
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_ADMIN_ID") or "").strip()
    return (token, chat) if token and chat else ("", "")


def _decorate(text):
    try:
        import bot_emoji
        return bot_emoji.decorate(text)
    except Exception:
        return text


def _send(token, chat, text):
    if TRANSPORT:
        return TRANSPORT(token, chat, text)
    body = urllib.parse.urlencode({
        "chat_id": chat,
        "text": _decorate(text[:4000]),
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(
        API % token, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read()


def _read_seen():
    try:
        return json.loads(SEEN.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_seen(data):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = SEEN.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, SEEN)
    except Exception:
        pass


def send(text, key=None, min_interval=0):
    """Never raises, never blocks. Returns True if a send was dispatched.

    `key` + `min_interval` throttle repeats across restarts. The alarms —
    someone trying to publish without approval, someone touching the release
    files — are deliberately given a *short* interval: the reason to throttle a
    notice is noise, and an alarm that is being repeated is not noise.
    """
    token, chat = creds()
    if not token:
        return False
    if key and min_interval > 0:
        with _lock:
            seen = _read_seen()
            last = float(seen.get(key) or 0)
            if time.time() - last < min_interval:
                return False
            seen[key] = time.time()
            _write_seen(seen)
    if SYNC:
        try:
            _send(token, chat, text)
        except Exception:
            return False
        return True
    t = threading.Thread(target=lambda: _quiet(token, chat, text))
    t.start()
    _threads.append(t)
    return True


def _quiet(token, chat, text):
    try:
        _send(token, chat, text)
    except Exception:
        pass


def _esc(value):
    return (str(value).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def _lines(*parts):
    return "\n".join(p for p in parts if p)


def _bullets(items, budget=1500):
    """«• item» lines that stop before `budget` characters and say how many
    were left out.

    `_send` cuts the whole message at 4000 characters, and a cut inside the
    closing <i>…</i> makes Telegram refuse the message outright — which for
    the approval message means the code never arrives. Twenty long release
    notes plus twenty update titles would do exactly that, so every list that
    can grow is fitted here instead.
    """
    out, used = [], 0
    items = [str(i) for i in (items or [])]
    for n, item in enumerate(items):
        line = "• %s" % _esc(item)
        if used + len(line) > budget:
            out.append("• … و %d مورد دیگر" % (len(items) - n))
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


# ------------------------------------------------------------- the seven events

def test_updated(commit, subject, updates=()):
    names = "، ".join(updates) if updates else "—"
    return send(_lines(
        "✅ <b>سایت تست به‌روز شد</b>",
        "کامیت: <code>%s</code>" % _esc(commit[:10]),
        _esc(subject[:120]),
        "آپدیت: %s" % _esc(names)))


def test_failed(commit, subject, why, kept):
    return send(_lines(
        "❌ <b>سایت تست بالا نیامد</b>",
        "کامیت: <code>%s</code> — %s" % (_esc(commit[:10]), _esc(subject[:100])),
        "علت: %s" % _esc(str(why)[:300]),
        "نسخهٔ قبلی سر جایش ماند: <code>%s</code>" % _esc((kept or "—")[:10]),
    ), key="test-failed:%s" % commit, min_interval=60)


def _named(version, commit):
    """«1.8.0 (5b135c1bf3)», or the bare commit when it has no number."""
    sha = "<code>%s</code>" % _esc((commit or "—")[:10])
    return "<b>%s</b> (%s)" % (_esc(version), sha) if version else sha


def published(commit, previous, updates, titles=(), version="",
              previous_version="", notes=()):
    return send(_lines(
        "🚀 <b>برای مشتری‌ها منتشر شد%s</b>"
        % (" — نسخهٔ %s" % _esc(version) if version else ""),
        "حالا: %s — قبلی: %s" % (_named(version, commit),
                                  _named(previous_version, previous)),
        "یادداشتی که مشتری‌ها یک بار می‌بینند:" if notes else "",
        _bullets(notes, 1600),
        "%d آپدیت:" % len(updates) if updates else "",
        _bullets(titles, 1400)))


def rolled_back(commit, previous, why="", version="", from_version=""):
    return send(_lines(
        "↩️ <b>مشتری‌ها به نسخهٔ قبل برگشتند</b>",
        "حالا: %s (بود %s)" % (_named(version, commit),
                               _named(from_version, previous)),
        _esc(why[:200]) if why else ""))


def update_removed(uid, title, commits):
    return send(_lines(
        "🗑 <b>یک آپدیت حذف شد</b>",
        "«%s» (<code>%s</code>)" % (_esc(title or uid), _esc(uid)),
        "%d کامیت برگردانده شد؛ از سایت تست هم رفت." % commits))


def health_rollback(failed, restored, why=""):
    return send(_lines(
        "⚠️ <b>سلامت خودکار مشتری‌ها را برگرداند</b>",
        "خراب: <code>%s</code> → برگشت به <code>%s</code>"
        % (_esc((failed or "—")[:10]), _esc((restored or "—")[:10])),
        _esc(why[:300]) if why else ""),
        key="health-rollback:%s" % failed, min_interval=300)


def alarm(what, detail=""):
    """The loud ones. Short throttle on purpose — see `send`."""
    return send(_lines(
        "🚨 <b>%s</b>" % _esc(what),
        _esc(str(detail)[:600])),
        key="alarm:%s" % what, min_interval=30)


def approval_code(code, what, lines=(), notes=()):
    # The notes come first: they are what this code approves customers will
    # read, and the one part worth checking on the phone before typing it.
    return send(_lines(
        "🔐 <b>کد تأیید انتشار</b>",
        "<code>%s</code>" % _esc(code),
        "",
        _esc(what),
        _bullets(lines, 1200),
        "" if not notes else "\n<b>مشتری‌ها بعد از به‌روزرسانی این را می‌بینند:</b>",
        _bullets(notes, 1800),
        "",
        "<i>تا وقتی چیزی عوض نشود — از جمله همین یادداشت — این کد معتبر است. "
        "اگر این کار را تو شروع نکرده‌ای، هیچ‌جا واردش نکن و خبر بده.</i>"))
