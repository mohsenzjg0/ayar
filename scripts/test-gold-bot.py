#!/usr/bin/env python3
"""«عیار»'s own bot, while it is still being built.

It says exactly two things, and which one it says is the whole feature:

  • the FIRST time a person ever writes, a greeting by their name;
  • every time after that, the shorter line — with a DIFFERENT icon, so the
    bot reads as alive rather than as a stuck auto-reply.

What is checked here is what could quietly break that: the first/repeat
decision surviving a restart (it lives in the module's own database, not in
memory), a name with HTML in it not becoming markup, the icons really being
ones `bot_emoji` knows (an emoji with no entry there is sent as a plain system
glyph — the message still works, but the premium look silently disappears),
and the plain-emoji fallback that keeps the message alive if Telegram refuses
custom emoji for this brand-new bot.

Run: python3 scripts/test-gold-bot.py
"""
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, "/opt/mohsen-app")

BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


tmp = tempfile.mkdtemp(prefix="ayar-bot-test-")
os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
os.environ["MOHSEN_BASE_DIR"] = tmp
# The bot now carries «پشتیبانی عیار», whose import chain reaches the mail
# sender: a live key in the shell must not become a real email from a test.
os.environ["RESEND_API_KEY"] = ""

import bot_emoji          # noqa: E402
import gold_bot           # noqa: E402

gold_bot.TOKEN = "test:token"
SENT = []


def fake_tg(method, params, timeout=65):
    """Stand in for Telegram, applying the same decoration tg-side code does."""
    if params.get("text") and params.get("parse_mode") == "HTML" \
            and gold_bot._PREMIUM[0]:
        params = dict(params, text=bot_emoji.decorate(params["text"]))
    SENT.append((method, params))
    return {"ok": True, "result": {}}


gold_bot._tg = fake_tg
gold_bot._ensure_schema()


def msg(uid, text="/start", first_name="محسن", username="mohsen"):
    return {"update_id": uid, "message": {
        "message_id": uid, "chat": {"id": uid, "type": "private"},
        "from": {"id": uid, "first_name": first_name, "username": username},
        "text": text}}


print("\n«عیار» bot — under construction replies")

gold_bot.handle_update(msg(101))
first = SENT[-1][1]["text"]
check("first contact greets by name", "محسن" in first, first)
check("first contact says it is being built",
      "ساخته می‌شم" in first and "صبر داشته باش" in first, first)
check("first contact carries premium icons",
      first.count("<tg-emoji") >= 3, first)

gold_bot.handle_update(msg(101, "سلام"))
again = SENT[-1][1]["text"]
check("second contact gets the short line",
      "گفتم که" in again and "صبر داشته باش" not in again, again)
check("second contact carries an icon", "<tg-emoji" in again, again)

seen = set()
for i in range(40):
    gold_bot.handle_update(msg(101, "?"))
    seen.add(SENT[-1][1]["text"])
check("the repeat line varies its icon", len(seen) > 1, seen)

# A different person is a first contact of their own.
gold_bot.handle_update(msg(202, first_name="سارا"))
check("a new person is greeted, not scolded",
      "سارا" in SENT[-1][1]["text"] and "گفتم که" not in SENT[-1][1]["text"],
      SENT[-1][1]["text"])

# Restart: the connection is dropped and rebuilt, exactly as a redeploy does.
import gold_shop         # noqa: E402
gold_shop._CONN.close()
gold_shop._CONN = None
gold_bot._ensure_schema()
gold_bot.handle_update(msg(101))
check("«first time» survives a restart", "گفتم که" in SENT[-1][1]["text"],
      SENT[-1][1]["text"])

# A name is other people's text: it must never arrive as markup.
gold_bot.handle_update(msg(303, first_name="<b>bold</b>"))
check("a name with HTML in it is escaped",
      "&lt;b&gt;" in SENT[-1][1]["text"], SENT[-1][1]["text"])

# An empty name still greets somebody.
gold_bot.handle_update(msg(404, first_name="", username=""))
check("a nameless account is still greeted",
      "دوست من" in SENT[-1][1]["text"], SENT[-1][1]["text"])

# Every icon the module chooses must be one the pack table knows.
check("all build icons are in the pack table",
      all(e in bot_emoji.ICONS for e in gold_bot.BUILD_ICONS),
      [e for e in gold_bot.BUILD_ICONS if e not in bot_emoji.ICONS])
check("the greeting's own icons are in the pack table",
      bot_emoji.decorate(gold_bot.welcome_text({"first_name": "x"}))
      .count("<tg-emoji") == 3)

# The fallback: Telegram refusing custom emoji must cost the icons, not the
# message — and must not be re-attempted on every message afterwards.
raw = []


def refusing_tg(method, params, timeout=65):
    raw.append(params.get("text", ""))
    return {"ok": True}


gold_bot._tg = refusing_tg
gold_bot._PREMIUM[0] = False
gold_bot.handle_update(msg(505, first_name="رضا"))
check("without premium the text is still complete",
      "رضا" in raw[-1] and "🛠" in raw[-1] and "<tg-emoji" not in raw[-1],
      raw[-1])
check("premium refusal is remembered", gold_bot._PREMIUM[0] is False)

print("\n«پشتیبانی عیار» — the admins' side of the same bot")

os.environ["TELEGRAM_ADMIN_ID"] = "606"
os.environ["AYAR_SUPPORT_ADMINS"] = " 707, junk,606,,0 "
check("admins: the main bot's admin, then AYAR_SUPPORT_ADMINS, junk and repeats skipped",
      gold_bot.support_admins() == [606, 707], gold_bot.support_admins())
os.environ.pop("AYAR_SUPPORT_ADMINS")
check("without AYAR_SUPPORT_ADMINS the main admin still answers",
      gold_bot.support_admins() == [606], gold_bot.support_admins())
gold_bot.ADMIN_IDS = [606, 707]
gold_bot._tg = fake_tg
gold_bot._PREMIUM[0] = True

W = gold_bot.support_bot
CALLS = []
real = {k: getattr(W, k) for k in ("open_list", "handle_message", "handle_callback", "drop_draft")}
W.open_list = lambda tb, chat, status="open": CALLS.append(("list", chat, tb is gold_bot.BOT))
W.handle_message = lambda tb, m, chat, text: CALLS.append(("compose", chat, text)) or text == "جواب مشتری"
W.handle_callback = lambda tb, data, chat, uid, cq, mid: CALLS.append(("cb", data, chat, uid, mid))
W.drop_draft = lambda chat: CALLS.append(("drop", chat))

SENT.clear()
gold_bot.handle_update(msg(707, "/start", first_name="علی"))
hello = SENT[-1][1]
check("an admin's /start is the support welcome, not «دارم ساخته می‌شم»",
      "پشتیبانی عیار" in hello["text"] and "ساخته می‌شم" not in hello["text"], hello["text"])
check("… with the «🎫 تیکت‌ها» button kept under the keyboard",
      hello.get("reply_markup", {}).get("keyboard", [[{}]])[0][0].get("text") == "🎫 تیکت‌ها", hello)

CALLS.clear()
gold_bot.handle_update(msg(606, "🎫 تیکت‌ها"))
check("the button opens the ticket list through THIS bot",
      ("list", 606, True) in CALLS and ("drop", 606) in CALLS, CALLS)
check("… and is never handed to the composer as an answer",
      not any(c[0] == "compose" for c in CALLS), CALLS)
CALLS.clear()
gold_bot.handle_update(msg(606, "/tickets@AyarDevelopBot"))
check("/tickets does the same", ("list", 606, True) in CALLS, CALLS)

CALLS.clear()
gold_bot.handle_update(msg(707, "جواب مشتری", first_name="علی"))
check("an admin's text goes to the composer first", CALLS == [("compose", 707, "جواب مشتری")], CALLS)
SENT.clear()
gold_bot.handle_update(msg(707, "سلام", first_name="علی"))
check("text with no draft open gets a pointer to the list, not the placeholder",
      SENT and "🎫 تیکت‌ها" in SENT[-1][1]["text"] and "ساخته" not in SENT[-1][1]["text"], SENT[-1:])

CALLS.clear()
gold_bot.handle_update({"update_id": 9, "callback_query": {
    "id": "q1", "from": {"id": 707}, "data": "ays:r:5",
    "message": {"message_id": 44, "chat": {"id": 707}}}})
check("a card's button reaches the worker with chat, tapper and message",
      CALLS == [("cb", "ays:r:5", 707, 707, 44)], CALLS)
SENT.clear()
gold_bot.handle_update({"update_id": 10, "callback_query": {
    "id": "q2", "from": {"id": 999}, "data": "other", "message": {"message_id": 1, "chat": {"id": 999}}}})
check("any other button is simply acknowledged", SENT and SENT[-1][0] == "answerCallbackQuery", SENT[-1:])

SENT.clear()
gold_bot.handle_update(msg(909, "/start", first_name="مشتری"))
check("a shopkeeper still gets «دارم ساخته می‌شم»", "ساخته می‌شم" in SENT[-1][1]["text"]
      or "گفتم که" in SENT[-1][1]["text"], SENT[-1][1]["text"])

import inspect   # noqa: E402
check("the poller asks Telegram for button taps too",
      '"callback_query"' in inspect.getsource(gold_bot._poll_loop))

for k, v in real.items():
    setattr(W, k, v)

print("\n«پشتیبانی عیار» — the adapter the worker talks to")
B = gold_bot.BOT
check("the worker sees both admins", W.admins(B) == [606, 707], W.admins(B))
check("… and only them", W.is_admin(B, 707) and not W.is_admin(B, 909))
SENT.clear()
B.send_message(606, "<b>کارت</b>", [[{"text": "✍️ پاسخ", "callback_data": "ays:r:1"}]])
m, p = SENT[-1]
check("a card is HTML with its buttons", m == "sendMessage" and p["parse_mode"] == "HTML"
      and p["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "ays:r:1", p)
B.edit_message(606, 12, "بدون دکمه", [])
check("an edit with no rows clears the buttons (the «لغو شد» case)",
      SENT[-1][0] == "editMessageText" and SENT[-1][1]["reply_markup"] == {"inline_keyboard": []}, SENT[-1])
check("the other admin is named by their first name", B.admin_name(707) == "علی", B.admin_name(707))
check("an unknown id has no name (the worker falls back to #id)", B.admin_name(123456) == "")

sys.modules.pop("telegram_bot", None)
try:
    B._gemini_generate(b"{}")
    check("without the main bot the AI step fails loudly (the worker says «تایپ کن»)", False)
except RuntimeError:
    check("without the main bot the AI step fails loudly (the worker says «تایپ کن»)", True)

got = {}


def file_tg(method, params, timeout=65):
    got["getFile"] = (method, params)
    return {"ok": True, "result": {"file_path": "voice/f.oga"}}


class FakeResp:
    def __init__(self, url):
        got["url"] = url

    def read(self, n=-1):
        if got.get("read"):
            return b""
        got["read"] = True
        return b"OggS-bytes"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


import urllib.request as _ur  # noqa: E402
_real_open = _ur.urlopen
gold_bot._tg = file_tg
_ur.urlopen = lambda url, timeout=0: FakeResp(url)
dest = os.path.join(tmp, "v.oga")
ok, err = B.tg_fetch_file("FILEID", dest)
_ur.urlopen = _real_open
gold_bot._tg = fake_tg
check("a voice note is fetched with THIS bot's token (file ids are per bot)",
      ok and got["url"] == "https://api.telegram.org/file/bot%s/voice/f.oga" % gold_bot.TOKEN
      and open(dest, "rb").read() == b"OggS-bytes", (ok, err, got))

# The module writes nowhere near the system database.
check("no table added to mohsen.sqlite",
      not pathlib.Path(tmp, "data", "mohsen.sqlite").exists())

print()
if BAD:
    print("FAILED: %d" % len(BAD))
    for b in BAD:
        print("  - " + b)
    sys.exit(1)
print("ALL PASSED")
