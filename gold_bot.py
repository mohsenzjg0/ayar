"""«عیار» — the shop's OWN Telegram bot (@AyarDevelopBot).

Part of the removable GOLD-SHOP-MODULE: one file, no table in
`data/mohsen.sqlite`, and nothing in here is imported by the rest of the
system. Deleting this file and the tagged block in `app.py` removes it.

For a shopkeeper it still does one thing: whoever opens it is told the bot is
being built. The first contact gets a greeting by name; every contact after
that gets the shorter «I already told you» line with a different icon, so the
bot reads as alive rather than as a stuck auto-reply.

For the support admins it is «پشتیبانی عیار» (since 2026-09-19 — Mohsen:
«می‌خوام که از طریق این ربات باشه … یه مدیر دیگه هم وجود داره … تیکت ها رو
هر دو تامون ببینیم و پاسخ بدیم»). Every ticket and customer message arrives
here as a card, in every admin's chat, and is answered here. The work itself
is `ayar_support_worker`, unchanged in spirit from when it lived in the main
bot; `_SupportBot` below is the handful of bot calls it makes, answered by
THIS bot's token. Who is an admin is `support_admins()`.

THREE THINGS THAT ARE NOT INCIDENTAL:

1. **It is a second poller, in the same process.** One daemon thread, one long
   poll, no extra container. `getUpdates` is per-TOKEN, so it does not compete
   with the main bot's loop — but two processes holding the SAME token would,
   which is why `app.py` gates the start on `MOHSEN_DISABLE_BOT` exactly as it
   gates the main bot: a test server must never become a second poller.

2. **Premium icons are attempted, never required.** Text is written with plain
   emoji and `bot_emoji.decorate()` turns it into the pack icons at the send
   boundary — the same single style the main bot uses. But custom emoji are
   gated on the bot owner's Premium, and this bot is new: if Telegram refuses,
   the message is sent again as plain emoji AND the module stops trying for
   the rest of the process. A refused decoration must cost an icon, never the
   message.

3. **The user table is this module's own**, in `data/gold-shop.sqlite` through
   `gold_shop.db()` — the same connection and the same lock, because that file
   is opened once per process and a second connection to a WAL database is how
   «database is locked» starts.
"""
import html
import json
import os
import random
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request

import ayar_outbox
import ayar_support_worker as support_bot
import bot_emoji
import gold_shop

API = "https://api.telegram.org/bot"

#: Filled by start(). Empty means the bot is off, not broken.
TOKEN = ""

#: Filled by start() from `support_admins()`: the Telegram ids that get the
#: ticket cards and may answer them.
ADMIN_IDS = []

#: What an admin can type (or tap on the keyboard) to see the ticket list.
LIST_TEXTS = ("🎫 تیکت‌ها", "تیکت", "تیکت‌ها", "تیکت ها", "تیکت‌های عیار")
ADMIN_KB = {"keyboard": [[{"text": LIST_TEXTS[0]}]], "resize_keyboard": True,
            "is_persistent": True}

#: Flipped to False the first time Telegram refuses a custom emoji. A new bot
#: whose owner has no Premium would otherwise pay two API calls for every
#: single message it ever sends.
_PREMIUM = [True]

#: Deliberately a small, RELATED set: things being built, and waiting. Every
#: one of them has an entry in bot_emoji.ICONS, so every one of them arrives
#: as an animated pack icon rather than as a system glyph.
BUILD_ICONS = ("🛠", "🔧", "⚙", "⏳", "⏱", "🤖", "🧪", "⚡")


def _tg(method, params, timeout=65):
    """Telegram, with the plain-emoji safety net. Never raises."""
    # The test lane never reaches a customer's Telegram. Reads (getUpdates and
    # friends) answer empty rather than being filed — only a method that sends
    # something to a person is worth a place in the outbox.
    if ayar_outbox.active():
        if not method.startswith("send") and method != "editMessageText":
            return {"ok": True, "result": []}
        ayar_outbox.capture(
            "bot", to=str(params.get("chat_id", "")), subject=method,
            body=params.get("text") or params.get("caption") or "",
            meta={"method": method})
        return {"ok": True, "result": {"message_id": 0, "outbox": True}}
    text = params.get("text")
    if text and params.get("parse_mode") == "HTML" and _PREMIUM[0]:
        params = dict(params, text=bot_emoji.decorate(text))
    req = urllib.request.Request(
        API + TOKEN + "/" + method,
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "description": "HTTP %s" % e.code}
        if bot_emoji.looks_like_custom_emoji_error(body.get("description")):
            _PREMIUM[0] = False
            print("Ayar bot: custom emoji refused (%s); plain from now on"
                  % str(body.get("description"))[:80], flush=True)
            plain = dict(params)
            plain["text"] = bot_emoji.strip(plain.get("text") or "")
            # The retry carries no tags, so it cannot come back through here.
            return _tg(method, plain, timeout)
        return body
    except Exception as e:
        return {"ok": False, "_network": True,
                "description": "network: %s: %s" % (type(e).__name__, e)}


def support_admins():
    """Who answers tickets: the main bot's admin (`TELEGRAM_ADMIN_ID`), always,
    plus `AYAR_SUPPORT_ADMINS` — comma-separated Telegram user ids.

    In the environment for the same reason `GOLD_ADMINS` is: a list in the
    database would be one screen away from being edited by the app it
    guards. Unknown or malformed entries are skipped, never guessed at."""
    ids = []
    raw = [os.environ.get("TELEGRAM_ADMIN_ID", "")]
    raw += (os.environ.get("AYAR_SUPPORT_ADMINS") or "").split(",")
    for item in raw:
        item = item.strip()
        if item.isdigit() and int(item) and int(item) not in ids:
            ids.append(int(item))
    return ids


def _ensure_schema():
    conn = gold_shop.db()
    with gold_shop._DB_LOCK:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS gs_bot_user (
            user_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            name TEXT DEFAULT '',
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            hits INTEGER NOT NULL DEFAULT 0)""")
        conn.commit()


def _remember(user):
    """Record this contact and answer the only question that matters here:
    is this the first time we have ever heard from them?

    Insert-then-update under the module lock, so two messages arriving at once
    cannot both read «never seen» and both send the greeting.
    """
    uid = int(user.get("id") or 0)
    name = (user.get("first_name") or "").strip()
    uname = (user.get("username") or "").strip()
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    conn = gold_shop.db()
    with gold_shop._DB_LOCK:
        cur = conn.execute(
            "INSERT OR IGNORE INTO gs_bot_user"
            " (user_id, username, name, first_seen, last_seen, hits)"
            " VALUES (?,?,?,?,?,0)", (uid, uname, name, now, now))
        first = cur.rowcount == 1
        conn.execute(
            "UPDATE gs_bot_user SET hits = hits + 1, last_seen = ?,"
            " name = ?, username = ? WHERE user_id = ?",
            (now, name, uname, uid))
        conn.commit()
    return first


def _display_name(user):
    name = (user.get("first_name") or "").strip()
    if not name:
        name = (user.get("username") or "").strip()
    return html.escape(name) if name else "دوست من"


def welcome_text(user):
    return ("سلام %s 🤖⚡\n"
            "من دارم ساخته می‌شم! 🛠\n"
            "صبر داشته باش" % _display_name(user))


def again_text():
    return ("عزیزم، گفتم که!\n"
            "دارم ساخته می‌شم! %s" % random.choice(BUILD_ICONS))


class _SupportBot:
    """The bot calls `ayar_support_worker` makes, answered with THIS token.

    Same names and shapes as the main bot's (`send_message(chat, text, rows)`,
    `edit_message`, `answer_cq`, …), because that is what the worker was
    written against. Everything goes through `_tg`, so the plain-emoji safety
    net and the test lane's outbox apply to every card.

    The voice-to-text and «مؤدبانه‌اش کن» calls borrow the MAIN bot's model
    router — its keys, failover and budgets — which lives in the same
    process. Without it (a server with no main bot) they raise, and the
    worker already answers that with «متن را تایپ کن»."""

    ADMIN_ID = 0

    @property
    def TOKEN(self):
        return TOKEN

    @property
    def ADMIN_IDS(self):
        return list(ADMIN_IDS)

    @property
    def CTX(self):
        main = sys.modules.get("telegram_bot")
        return getattr(main, "CTX", None) or {}

    def send_message(self, chat_id, text, kb=None, **_kw):
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if kb:
            params["reply_markup"] = {"inline_keyboard": kb}
        return _tg("sendMessage", params, timeout=30)

    def edit_message(self, chat_id, message_id, text, kb=None):
        params = {"chat_id": chat_id, "message_id": message_id, "text": text,
                  "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if kb is not None:
            params["reply_markup"] = {"inline_keyboard": kb}
        return _tg("editMessageText", params, timeout=30)

    def answer_cq(self, cq_id, text=None, alert=False):
        params = {"callback_query_id": cq_id}
        if text:
            params["text"] = text[:190]
            params["show_alert"] = alert
        _tg("answerCallbackQuery", params, timeout=15)

    def delete_message(self, chat_id, message_id):
        return _tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id},
                   timeout=15)

    def tg_api(self, method, params=None, timeout=65):
        return _tg(method, params or {}, timeout)

    def tg_fetch_file(self, file_id, dest_path):
        """A voice note or a photo an admin sent THIS bot. A file_id belongs to
        the bot that received it, so it is fetched with this token."""
        r = _tg("getFile", {"file_id": file_id}, timeout=30)
        if not r.get("ok"):
            return False, str(r.get("description") or "getFile failed")
        path = (r.get("result") or {}).get("file_path")
        if not path:
            return False, "file_path missing"
        try:
            with urllib.request.urlopen("%s/file/bot%s/%s" % (API.rsplit("/", 1)[0], TOKEN, path),
                                        timeout=120) as resp, open(dest_path, "wb") as out:
                shutil.copyfileobj(resp, out)
            return True, ""
        except Exception as e:
            return False, "%s: %s" % (type(e).__name__, e)

    def log_event(self, kind, detail):
        print("Ayar bot [%s]: %s" % (kind, detail), flush=True)

    def admin_name(self, uid):
        """How a card names the OTHER admin: first name, else @username."""
        row = gold_shop.db().execute(
            "SELECT name, username FROM gs_bot_user WHERE user_id=?", (int(uid),)).fetchone()
        if row is None:
            return ""
        return (row["name"] or "").strip() or (
            "@" + row["username"] if row["username"] else "")

    def _main(self):
        main = sys.modules.get("telegram_bot")
        if main is None or not getattr(main, "TOKEN", ""):
            raise RuntimeError("main bot not running")
        return main

    def _gemini_transcribe(self, *args, **kwargs):
        return self._main()._gemini_transcribe(*args, **kwargs)

    def _gemini_generate(self, *args, **kwargs):
        return self._main()._gemini_generate(*args, **kwargs)

    def _gemini_response_parts(self, data):
        return self._main()._gemini_response_parts(data)


BOT = _SupportBot()


def admin_welcome_text(user):
    return ("سلام %s 🛟\n"
            "این‌جا «پشتیبانی عیار» است: هر تیکت تازه و هر پیام مشتری همین‌جا "
            "کارت می‌شود. با «✍️ پاسخ» جواب را می‌نویسی (یا ویس و عکس می‌فرستی) "
            "و تا «ارسال» را نزنی چیزی برای مشتری نمی‌رود.\n\n"
            "🎫 فهرست تیکت‌ها: دکمهٔ پایین صفحه یا /tickets" % _display_name(user))


def _admin_say(chat_id, text):
    _tg("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                        "reply_markup": ADMIN_KB,
                        "link_preview_options": {"is_disabled": True}}, timeout=30)


def _admin_message(msg, user, chat_id):
    text = (msg.get("text") or "").strip()
    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if command or text in LIST_TEXTS:
        # Going somewhere else: an open draft does not follow, and the list
        # button must never become the text of a customer's answer.
        support_bot.drop_draft(chat_id)
        if command == "/start":
            _admin_say(chat_id, admin_welcome_text(user))
            return
        if command == "/tickets" or text in LIST_TEXTS:
            support_bot.open_list(BOT, chat_id)
            return
    elif support_bot.handle_message(BOT, msg, chat_id, text):
        return
    _admin_say(chat_id, "برای دیدن تیکت‌ها «%s» را بزن؛ کارت هر تیکت تازه هم "
                        "خودش همین‌جا می‌رسد." % LIST_TEXTS[0])


def _on_callback(cq):
    uid = int((cq.get("from") or {}).get("id") or 0)
    message = cq.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or uid
    data = cq.get("data") or ""
    if data.startswith("ays:"):
        # The worker checks the tapper is an admin before anything moves.
        support_bot.handle_callback(BOT, data, chat_id, uid, cq.get("id"),
                                    message.get("message_id"))
        return
    BOT.answer_cq(cq.get("id"))


def handle_update(upd):
    if upd.get("callback_query"):
        _on_callback(upd["callback_query"])
        return
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return
    user = msg.get("from") or {}
    chat = msg.get("chat") or {}
    if not user.get("id") or not chat.get("id"):
        return
    if int(user["id"]) in ADMIN_IDS and chat.get("type", "private") == "private" \
            and upd.get("message"):
        _remember(user)
        _admin_message(msg, user, chat["id"])
        return
    # Anything a person sends gets the same answer — a bot that stays silent
    # on «سلام» looks dead, and there is nothing else here to say yet.
    first = _remember(user)
    _tg("sendMessage", {
        "chat_id": chat["id"],
        "text": welcome_text(user) if first else again_text(),
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }, timeout=30)


def _poll_loop():
    offset = 0
    backoff = 2
    while True:
        try:
            res = _tg("getUpdates",
                      {"offset": offset, "timeout": 50,
                       "allowed_updates": ["message", "callback_query"]}, timeout=60)
            if not res.get("ok"):
                time.sleep(min(backoff, 30))
                backoff = min(backoff * 2, 30)
                continue
            backoff = 2
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_update(upd)
                except Exception as e:
                    print("Ayar bot update failed: %s: %s"
                          % (type(e).__name__, e), flush=True)
        except Exception:
            time.sleep(min(backoff, 30))
            backoff = min(backoff * 2, 30)


def _announce():
    """Give the chat list a /start entry — and each admin a /tickets one.
    Cosmetic, so failure is silence."""
    _tg("setMyCommands", {"commands": [
        {"command": "start", "description": "عیار"}]}, timeout=15)
    for chat in ADMIN_IDS:
        _tg("setMyCommands", {"commands": [
            {"command": "tickets", "description": "🎫 تیکت‌های پشتیبانی عیار"},
            {"command": "start", "description": "عیار"}],
            "scope": {"type": "chat", "chat_id": chat}}, timeout=15)


def start(token=None):
    """Spawn the poller and the support worker. False (not an exception) when
    there is no token."""
    global TOKEN, ADMIN_IDS
    TOKEN = token or os.environ.get("GOLD_BOT_TOKEN", "")
    if not TOKEN:
        return False
    ADMIN_IDS = support_admins()
    _ensure_schema()
    threading.Thread(target=_announce, daemon=True).start()
    threading.Thread(target=_poll_loop, daemon=True,
                     name="ayar-bot").start()
    # «پشتیبانی عیار»: ticket import, the admins' cards, delivery of answers,
    # auto-close. Its own thread; one line in the log if it cannot start.
    try:
        support_bot.start(BOT)
    except Exception as exc:
        print("Ayar support worker failed to start: %s" % type(exc).__name__, flush=True)
    return True
