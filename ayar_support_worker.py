"""«پشتیبانی عیار» in «عیار»'s own bot — cards, the reply composer and delivery.

Runs ONLY in the main container, beside @AyarDevelopBot (`gold_bot`, which
hands this module `tb` — an adapter with the same few calls the main bot
has). The customer site has no poller and no reason to have one. Until
2026-09-19 it lived in Mohsen's personal bot; he moved it here and added a
second admin: «تیکت ها رو هر دو تامون ببینیم و پاسخ بدیم». Every admin in
`tb.ADMIN_IDS` is equal. Three jobs:

  • every customer message — a new ticket, a follow-up, a screenshot, «بستن»
    — becomes a card in EVERY admin's chat with «✍️ پاسخ»;
  • «✍️ پاسخ» opens a composer: they type, or send a voice note (turned into
    text) or a photo, see a preview, can have it rewritten politely, and
    NOTHING leaves until «ارسال» is tapped (Mohsen's rule for every outward
    action). Drafts are per chat, so two admins never share one;
  • an answer is delivered as an email, a push and a card in «عیار»'s own
    notification centre; the sender's preview is edited into a receipt of
    exactly which of those three landed, and every OTHER admin gets a copy
    saying who answered and what — so nobody answers a ticket twice.

The composer lives in memory on purpose: it is a conversation in progress, and
a draft that survived a restart would be a message he no longer remembers
writing. What he actually SENT lives in `ayar_support`'s database.
"""
import html
import json
import os
import secrets
import threading
import time
import traceback
import uuid

import ayar_support as support
from gold_shop import GoldError

TICK = 8.0
IMPORT_EVERY = 20.0
HOUSEKEEP_EVERY = 3600.0
DRAFT_TTL = 30 * 60
LIST_PAGE = 8
RLM = "‏"
STATUS_DOT = {"open": "🟠", "answered": "🟢", "closed": "⚪️"}

_STATE = {"tb": None, "thread": None, "last_import": 0.0, "last_hk": 0.0,
          "last_error": "", "failures": {}}
_LOCK = threading.Lock()
_DRAFTS = {}


def _e(value):
    return html.escape(str(value if value is not None else ""), quote=False)


def _rtl(text):
    return "\n".join(RLM + line if line else line for line in str(text).split("\n"))


def admins(tb=None):
    """Every chat that gets the cards, in a stable order."""
    tb = tb or _STATE["tb"]
    ids = list(getattr(tb, "ADMIN_IDS", None) or ())
    if not ids and getattr(tb, "ADMIN_ID", 0):
        ids = [tb.ADMIN_ID]
    return [int(x) for x in ids if x]


def is_admin(tb, uid):
    return bool(uid) and int(uid) in admins(tb)


def _who(tb, uid):
    try:
        name = tb.admin_name(uid)
    except Exception:
        name = ""
    return name or ("#%s" % uid)


def _actor_uid(actor):
    """`telegram:<uid>` → uid, or 0."""
    try:
        return int(str(actor or "").split(":", 1)[1])
    except (IndexError, ValueError):
        return 0


def _log(msg):
    tb = _STATE["tb"]
    try:
        tb.log_event("admin", "ayar support: %s" % msg)
    except Exception:
        print("ayar support:", msg, flush=True)


def start(tb):
    """Called once from `gold_bot.start`. Never raises into the bot."""
    with _LOCK:
        _STATE["tb"] = tb
        if _STATE["thread"] and _STATE["thread"].is_alive():
            return False
        thread = threading.Thread(target=_loop, name="ayar-support", daemon=True)
        _STATE["thread"] = thread
        thread.start()
    return True


def _loop():
    time.sleep(6)
    while True:
        try:
            tick()
        except Exception as exc:
            _STATE["last_error"] = "%s: %s" % (type(exc).__name__, exc)
            _log("tick failed: %s" % _STATE["last_error"][:300])
        support.WAKE.wait(TICK)
        support.WAKE.clear()


def tick(now=None):
    now = now or time.time()
    if now - _STATE["last_import"] >= IMPORT_EVERY:
        _STATE["last_import"] = now
        support.import_ledger_tickets(now)
    _deliver_to_bot()
    for _ in range(5):
        row = support.claim_delivery()
        if row is None:
            break
        result = support.deliver(row)
        merged = support.finish_delivery(row["id"], result)
        _receipt_to_admin(row, merged)
    _rewind_notices()
    if now - _STATE["last_hk"] >= HOUSEKEEP_EVERY:
        _STATE["last_hk"] = now
        support.housekeeping(now)


def _rewind_notices():
    """Mohsen asked to hear about every «بازگردانی دفتر» — if the shop writes a
    ticket about it later, he already knows what happened and when."""
    tb = _STATE["tb"]
    if not admins(tb):
        return
    try:
        import ayar_history
        rows = ayar_history.pending_notices()
    except Exception:
        return
    for row in rows:
        try:
            summary = json.loads(row["summary"] or "{}")
        except ValueError:
            summary = {}
        fake = {"owner": row["owner"], "username": "", "id": 0}
        try:
            user = support.gold_shop.user_row(int(row["owner"]))
            fake["username"] = (user["username"] if user else "") or ""
        except Exception:
            pass
        label = ayar_history.CHOICE.get(row["choice"], ("", 0))[0]
        kind = {"exact": "نقطهٔ دقیق", "chain": "نزدیک‌ترین نسخهٔ بعدی",
                "seed": "نسخهٔ پشتیبان"}.get(row["kind"], row["kind"])
        lines = ["↩️ <b>بازگردانی دفتر</b>", _shop_line(fake), "",
                 "گزینه: <b>%s</b> — %s" % (_e(label), _e(kind)),
                 "دفتر برگشت به: <b>%s</b>" % _e(ayar_history.moment_fa(row["target_ts"])),
                 "زمان انجام: %s" % _e(ayar_history.moment_fa(row["ts"])), "",
                 _e(ayar_history.summary_line(summary))]
        text = _rtl("\n".join(lines))
        sent = [tb.send_message(chat, text) for chat in admins(tb)]
        if any(isinstance(res, dict) and res.get("ok") for res in sent):
            ayar_history.mark_notice(row["id"], "sent")
        else:
            break


# ── what Mohsen reads ───────────────────────────────────────────────────────


def _shop_line(t):
    shop = support._shop_title(t["owner"])
    who = t["username"] or ("#%s" % t["owner"])
    plan = ""
    try:
        row = support.gold_shop.user_row(int(t["owner"]))
        if row is not None:
            state = support.gold_shop.plan_state(row)
            plan = "پرو" if state.get("plan") == "pro" and not state.get("expired") else "دمو"
    except Exception:
        plan = ""
    parts = ["🏪 <b>%s</b>" % _e(shop)] if shop else []
    parts.append("👤 %s" % _e(who))
    if plan:
        parts.append(plan)
    return " — ".join(parts)


def _ticket_buttons(t):
    tid = int(t["id"])
    row = [{"text": "✍️ پاسخ", "callback_data": "ays:r:%d" % tid},
           {"text": "📜 کل گفتگو", "callback_data": "ays:t:%d" % tid}]
    if t["status"] == "closed":
        second = [{"text": "🔓 باز کردن تیکت", "callback_data": "ays:o:%d" % tid}]
    else:
        second = [{"text": "🔒 بستن تیکت", "callback_data": "ays:c:%d" % tid}]
    return [row, second]


def card_for(t, m, first):
    tid = support.fa_digits(t["id"])
    if m["side"] == "system":
        head = "🔒 <b>مشتری تیکت #%s را بست</b>" % tid
        lines = [head, _shop_line(t)]
        return _rtl("\n".join(lines)), _ticket_buttons(t)
    if first:
        head = "🎫 <b>تیکت تازه #%s</b> — %s" % (tid, _e(t["category"] or "پشتیبانی"))
    elif m["file"]:
        head = "📎 <b>عکس تازه در تیکت #%s</b>" % tid
    else:
        head = "💬 <b>پیام تازه در تیکت #%s</b>" % tid
    lines = [head, _shop_line(t)]
    if first and t["contact"]:
        lines.append("📧 <code>%s</code>" % _e(t["contact"]))
    lines.append("🕒 %s" % support.tehran_stamp(m["created_ts"]))
    body = (m["body"] or "").strip()
    if body:
        if len(body) > 2800:
            body = body[:2799] + "…"
        lines += ["", "<blockquote>%s</blockquote>" % _e(body)]
    return _rtl("\n".join(lines)), _ticket_buttons(t)


def _card_to(tb, chat, m, text, kb):
    if m["file"]:
        blob, mime = support.admin_file(m["id"])
        if blob and send_photo(tb, chat, blob, mime, text[:1000], kb):
            return True
    res = tb.send_message(chat, text, kb)
    return bool(isinstance(res, dict) and res.get("ok"))


def _deliver_to_bot():
    tb = _STATE["tb"]
    chats = admins(tb)
    if not chats:
        return
    for m in support.pending_for_bot(10):
        t = support.ticket(m["ticket_id"])
        if t is None:
            support.mark_tg(m["id"], "skip")
            continue
        first_id = support.db().execute(
            "SELECT MIN(id) FROM sp_msg WHERE ticket_id=?", (t["id"],)).fetchone()[0]
        text, kb = card_for(t, m, m["id"] == first_id)
        # One admin who blocked the bot must not hold the other's cards
        # hostage: the card counts as delivered once ANY admin has it.
        ok = False
        for chat in chats:
            ok = _card_to(tb, chat, m, text, kb) or ok
        if ok:
            support.mark_tg(m["id"], "sent")
            _STATE["failures"].pop(m["id"], None)
            continue
        fails = _STATE["failures"].get(m["id"], 0) + 1
        _STATE["failures"][m["id"]] = fails
        if fails >= 5:
            support.mark_tg(m["id"], "failed")
            _log("card for message %s could not be sent" % m["id"])
        # Telegram is unreachable right now; the rest of the queue waits for
        # the next tick instead of failing one by one.
        break


def _delivery_lines(merged):
    lines = []
    email = str(merged.get("email") or "")
    if email.startswith("sent"):
        lines.append("📧 ایمیل: رسید ✓")
    elif email == "skipped:no-address":
        lines.append("📧 ایمیل: آدرسی ثبت نشده")
    elif email == "skipped:no-key":
        lines.append("📧 ایمیل: کلید ایمیل روی سرور نیست ✗")
    elif email:
        lines.append("📧 ایمیل: ناموفق ✗ <code>%s</code>" % _e(email[:60]))
    note = merged.get("notification")
    lines.append("🔔 اعلان داخل عیار: %s" % ("✓" if isinstance(note, int) else "ناموفق ✗"))
    pushed = int(merged.get("push") or 0)
    lines.append("📱 اعلان گوشی: %s" % (("%s دستگاه ✓" % support.fa_digits(pushed))
                                      if pushed else "گوشی‌ای برای اعلان ثبت نکرده"))
    return lines


def _receipt_to_admin(row, merged):
    tb = _STATE["tb"]
    chats = admins(tb)
    if not chats:
        return
    t = support.ticket(row["ticket_id"])
    if t is None:
        return
    sender = _actor_uid(row["actor"])
    lines = ["✅ <b>پاسخ تیکت #%s فرستاده شد</b>" % support.fa_digits(t["id"]),
             _shop_line(t)]
    if len(chats) > 1 and sender:
        lines.append("✍️ پاسخ‌دهنده: %s" % _e(_who(tb, sender)))
    body = (row["body"] or "").strip()
    if body:
        lines += ["", "<blockquote>%s</blockquote>" % _e(support._snippet(body, 900))]
    if row["file"]:
        lines.append("📎 با یک عکس")
    lines += [""] + _delivery_lines(merged)
    text = _rtl("\n".join(lines))
    kb = _ticket_buttons(t)
    chat_msg = merged.get("chat_msg")
    home = int(merged.get("chat_id") or sender or 0)
    for chat in chats:
        done = None
        if chat == home and chat_msg:
            done = tb.edit_message(chat, chat_msg, text, kb)
        if not (isinstance(done, dict) and done.get("ok")):
            tb.send_message(chat, text, kb)


def send_photo(tb, chat_id, blob, mime, caption="", kb=None):
    """sendPhoto from memory, with an HTML caption and buttons. True on 200."""
    import http.client
    import ayar_outbox
    if ayar_outbox.active():
        # The one bot send that does not go through `gold_bot._tg`, so it has
        # to be caught here too ([[gold-test-site-cannot-reach-a-customer]]).
        ayar_outbox.capture("bot", to=str(chat_id), subject="sendPhoto", body=caption,
                            meta={"method": "sendPhoto", "bytes": len(blob or b"")})
        return True
    boundary = uuid.uuid4().hex
    fields = [("chat_id", str(chat_id))]
    if caption:
        fields += [("caption", caption), ("parse_mode", "HTML")]
    if kb:
        fields.append(("reply_markup", json.dumps({"inline_keyboard": kb})))
    head = b"".join(
        ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
         % (boundary, name, value)).encode("utf-8") for name, value in fields)
    ext = (mime or "image/jpeg").split("/")[-1]
    head += ("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"ticket.%s\"\r\n"
             "Content-Type: %s\r\n\r\n" % (boundary, ext, mime or "image/jpeg")).encode()
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    try:
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=60)
        conn.request("POST", "/bot%s/sendPhoto" % tb.TOKEN, body=head + blob + tail,
                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
        resp = conn.getresponse()
        ok = resp.status == 200
        resp.read()
        conn.close()
        return ok
    except Exception:
        return False


# ── lists and threads ───────────────────────────────────────────────────────


def list_view(status="open", page=0):
    counts = support.counts()
    page = max(0, int(page))
    rows = support.admin_tickets(status, LIST_PAGE + 1, page * LIST_PAGE)
    more = len(rows) > LIST_PAGE
    rows = rows[:LIST_PAGE]
    title = {"open": "در انتظار پاسخ", "answered": "پاسخ داده شده",
             "closed": "بسته", "all": "همه"}.get(status, "همه")
    lines = ["🎫 <b>تیکت‌های پشتیبانی عیار</b>", "",
             "🟠 در انتظار پاسخ: <b>%s</b>   🟢 پاسخ داده: <b>%s</b>   ⚪️ بسته: <b>%s</b>"
             % tuple(support.fa_digits(counts[k]) for k in ("open", "answered", "closed")),
             "", "فهرست: <b>%s</b>" % title]
    if not rows:
        lines.append("<i>تیکتی در این فهرست نیست.</i>")
    else:
        lines.append("<i>روی هر تیکت بزن تا گفتگویش باز شود.</i>")
    kb = []
    for t, last in rows:
        who = support._shop_title(t["owner"]) or t["username"] or "#%s" % t["owner"]
        label = "%s #%s — %s — %s" % (STATUS_DOT.get(t["status"], "•"),
                                      support.fa_digits(t["id"]), who,
                                      t["category"] or "پشتیبانی")
        kb.append([{"text": label[:60], "callback_data": "ays:t:%d" % t["id"]}])
    kb.append([{"text": "%s🟠 باز" % ("• " if status == "open" else ""), "callback_data": "ays:l:open:0"},
               {"text": "%s🟢 پاسخ‌داده" % ("• " if status == "answered" else ""), "callback_data": "ays:l:answered:0"},
               {"text": "%s⚪️ بسته" % ("• " if status == "closed" else ""), "callback_data": "ays:l:closed:0"}])
    nav = []
    if page:
        nav.append({"text": "→ قبلی", "callback_data": "ays:l:%s:%d" % (status, page - 1)})
    if more:
        nav.append({"text": "بعدی ←", "callback_data": "ays:l:%s:%d" % (status, page + 1)})
    if nav:
        kb.append(nav)
    return _rtl("\n".join(lines)), kb


def open_list(tb, chat_id, status="open"):
    _STATE["tb"] = _STATE["tb"] or tb
    support.import_ledger_tickets()
    text, kb = list_view(status)
    tb.send_message(chat_id, text, kb)


def thread_view(tid):
    t = support.ticket(tid)
    if t is None:
        return None, None
    msgs = support.thread_rows(tid)
    head = ["📜 <b>تیکت #%s</b> — %s — %s %s" % (
        support.fa_digits(t["id"]), _e(t["category"] or "پشتیبانی"),
        STATUS_DOT.get(t["status"], ""), support.STATUS_FA.get(t["status"], "")),
        _shop_line(t)]
    if t["contact"]:
        head.append("📧 <code>%s</code>" % _e(t["contact"]))
    head.append("━━━━━━━━━━")
    blocks = []
    photos = 0
    for m in msgs:
        stamp = support.tehran_stamp(m["created_ts"])
        if m["side"] == "system":
            blocks.append("⚙️ <i>%s</i> — %s" % (_e(m["body"]), stamp))
            continue
        who = "👤 <b>مشتری</b>" if m["side"] == "customer" else "🛟 <b>پشتیبانی</b>"
        piece = "%s — %s" % (who, stamp)
        if m["file"]:
            photos += 1
            piece += "\n📎 <i>%s</i>" % ("عکس (پاک شده بعد از ۹۰ روز)" if m["file_gone"] else "عکس")
        if m["body"]:
            piece += "\n%s" % _e(support._snippet(m["body"], 1200) if len(m["body"]) > 1200
                                   else m["body"])
        blocks.append(piece)
    # Newest last, and the oldest dropped first when it would not fit.
    budget = 3600 - len("\n".join(head))
    kept = []
    for piece in reversed(blocks):
        if budget - len(piece) - 2 < 0 and kept:
            kept.append("<i>… پیام‌های قدیمی‌تر</i>")
            break
        kept.append(piece)
        budget -= len(piece) + 2
    text = _rtl("\n".join(head) + "\n" + "\n\n".join(reversed(kept)))
    kb = _ticket_buttons(t)
    if photos:
        kb.append([{"text": "🖼 دیدن عکس‌ها (%s)" % support.fa_digits(photos),
                    "callback_data": "ays:f:%d" % t["id"]}])
    kb.append([{"text": "📋 همهٔ تیکت‌ها", "callback_data": "ays:l:open:0"}])
    return text, kb


# ── the composer ────────────────────────────────────────────────────────────


def _draft(chat_id):
    d = _DRAFTS.get(chat_id)
    if d and time.time() - d["ts"] > DRAFT_TTL:
        _DRAFTS.pop(chat_id, None)
        return None
    return d


def _preview(d):
    t = support.ticket(d["tid"])
    lines = ["✍️ <b>پیش‌نمایش پاسخ به تیکت #%s</b>" % support.fa_digits(d["tid"])]
    if t is not None:
        lines.append(_shop_line(t))
    if d.get("from_voice"):
        lines.append("🎙 <i>از روی ویس تو</i>")
    if d.get("polished"):
        lines.append("✨ <i>نسخهٔ مؤدبانه‌شده</i>")
    lines.append("")
    if d.get("text"):
        lines.append("<blockquote>%s</blockquote>" % _e(d["text"]))
    if d.get("blob"):
        lines.append("📎 یک عکس پیوست است")
    lines += ["", "با «ارسال» این پاسخ هم‌زمان ایمیل، اعلان گوشی و اعلان داخل عیار "
                  "برای مشتری می‌شود. تا نزنی، چیزی نمی‌رود."]
    tok = d["token"]
    kb = [[{"text": "✅ ارسال", "callback_data": "ays:s:%s" % tok}]]
    if d.get("polished"):
        kb.append([{"text": "↩️ متن خودم", "callback_data": "ays:u:%s" % tok}])
    elif d.get("text"):
        kb.append([{"text": "✨ مؤدبانه‌اش کن", "callback_data": "ays:p:%s" % tok}])
    kb.append([{"text": "✏️ ویرایش", "callback_data": "ays:e:%s" % tok},
               {"text": "❌ انصراف", "callback_data": "ays:x:%s" % tok}])
    return _rtl("\n".join(lines)), kb


def _show_preview(tb, chat_id, d, edit=False):
    text, kb = _preview(d)
    if edit and d.get("preview_mid"):
        res = tb.edit_message(chat_id, d["preview_mid"], text, kb)
        if isinstance(res, dict) and res.get("ok"):
            return
    res = tb.send_message(chat_id, text, kb)
    try:
        d["preview_mid"] = res["result"]["message_id"]
    except Exception:
        pass


def begin_reply(tb, chat_id, tid):
    t = support.ticket(tid)
    if t is None:
        tb.send_message(chat_id, "این تیکت پیدا نشد.")
        return
    busy = [c for c, other in list(_DRAFTS.items())
            if c != chat_id and other.get("tid") == int(tid) and _draft(c) is not None]
    d = {"tid": int(tid), "stage": "await", "ts": time.time(),
         "token": secrets.token_hex(4), "text": "", "orig": "", "blob": None}
    _DRAFTS[chat_id] = d
    last = support.db().execute(
        "SELECT body FROM sp_msg WHERE ticket_id=? AND side='customer' ORDER BY id DESC LIMIT 1",
        (t["id"],)).fetchone()
    lines = ["✍️ <b>پاسخ تیکت #%s</b>" % support.fa_digits(t["id"]), _shop_line(t)]
    if last and last["body"]:
        lines += ["", "<blockquote>%s</blockquote>" % _e(support._snippet(last["body"], 500))]
    if busy:
        lines += ["", "⚠️ %s هم همین حالا دارد به این تیکت پاسخ می‌نویسد."
                  % "، ".join(_e(_who(tb, c)) for c in busy)]
    lines += ["", "متن پاسخ را بنویس — یا ویس بفرست تا به متن تبدیل شود، یا عکس (با کپشن) بفرست."]
    tb.send_message(chat_id, _rtl("\n".join(lines)),
                    [[{"text": "❌ انصراف", "callback_data": "ays:x:%s" % d["token"]}]])


def drop_draft(chat_id):
    """He went somewhere else (a command, the list button): the draft does not follow."""
    _DRAFTS.pop(chat_id, None)


def handle_message(tb, msg, chat_id, text):
    """The admin's next message belongs to an open composer. True = consumed."""
    d = _draft(chat_id)
    if d is None:
        return False
    if text and text.startswith("/"):
        # A command is him going somewhere else; the draft does not follow.
        _DRAFTS.pop(chat_id, None)
        return False
    if d["stage"] != "await":
        # A preview is on his screen waiting for a tap. Whatever he sends now
        # is something else (a link, a question) and must reach its own route;
        # «✏️ ویرایش» is how he gets back to typing the answer.
        return False
    photo = msg.get("photo")
    document = msg.get("document") or {}
    voice = msg.get("voice") or msg.get("audio")
    if photo or str(document.get("mime_type") or "").startswith("image/"):
        file_id = photo[-1]["file_id"] if photo else document["file_id"]
        caption = (msg.get("caption") or "").strip()
        threading.Thread(target=_take_photo, args=(tb, chat_id, d, file_id, caption),
                         daemon=True).start()
        return True
    if voice:
        threading.Thread(target=_take_voice, args=(tb, chat_id, d, voice),
                         daemon=True).start()
        return True
    if text:
        d.update(text=text, orig=text, polished=False, from_voice=False,
                 stage="preview", ts=time.time())
        d["preview_mid"] = None
        _show_preview(tb, chat_id, d)
        return True
    return False


def _fetch(tb, file_id, suffix):
    tmp_dir = tb.CTX.get("tmp_dir") if hasattr(tb, "CTX") else None
    tmp_dir = str(tmp_dir or "/tmp")
    path = os.path.join(tmp_dir, "ays-%s%s" % (secrets.token_hex(6), suffix))
    ok, err = tb.tg_fetch_file(file_id, path)
    return (path if ok else None), err


def _take_photo(tb, chat_id, d, file_id, caption):
    path, err = _fetch(tb, file_id, ".img")
    try:
        if not path:
            tb.send_message(chat_id, "⚠️ عکس دریافت نشد: %s" % _e(err or ""))
            return
        with open(path, "rb") as fh:
            blob = fh.read()
        if not support.sniff_image(blob)[0]:
            tb.send_message(chat_id, "⚠️ فقط عکس JPG، PNG یا WebP پیوست می‌شود.")
            return
        if len(blob) > support.FILE_MAX_BYTES:
            tb.send_message(chat_id, "⚠️ عکس باید کمتر از ۸ مگابایت باشد.")
            return
        d["blob"] = blob
        if caption:
            d.update(text=caption, orig=caption, polished=False, from_voice=False)
        d.update(stage="preview", ts=time.time())
        d["preview_mid"] = None
        _show_preview(tb, chat_id, d)
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _take_voice(tb, chat_id, d, voice):
    note = tb.send_message(chat_id, "🎙 دارم ویس را به متن تبدیل می‌کنم…")
    path, err = _fetch(tb, voice["file_id"], ".ogg")
    try:
        if not path:
            tb.send_message(chat_id, "⚠️ ویس دریافت نشد: %s" % _e(err or ""))
            return
        try:
            said = tb._gemini_transcribe(path, voice.get("mime_type") or "audio/ogg",
                                         purpose="transcribe")
        except Exception as exc:
            tb.send_message(chat_id, "⚠️ تبدیل ویس به متن نشد (%s). متن را تایپ کن."
                            % _e(type(exc).__name__))
            return
        said = str(said or "").strip()
        if not said:
            tb.send_message(chat_id, "⚠️ از ویس متنی درنیامد. متن را تایپ کن.")
            return
        d.update(text=said, orig=said, polished=False, from_voice=True,
                 stage="preview", ts=time.time())
        d["preview_mid"] = None
        try:
            tb.delete_message(chat_id, note["result"]["message_id"])
        except Exception:
            pass
        _show_preview(tb, chat_id, d)
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


POLISH_PROMPT = (
    "متن زیر پاسخ «پشتیبانی عیار» (نرم‌افزار حسابداری طلافروشی) به یک مشتری است. "
    "آن را به فارسی روان، مؤدبانه، گرم و حرفه‌ای بازنویسی کن.\n"
    "قواعد: هیچ واقعیت، عدد، قول، زمان یا دستورالعملی را اضافه یا حذف نکن؛ فقط لحن "
    "و نگارش بهتر شود. اگر متن سلام ندارد، یک سلام کوتاه اضافه کن. امضا، نام "
    "شخص یا «پشتیبانی عیار» در آخر ننویس (سیستم خودش اضافه می‌کند). "
    "فقط متن نهایی را برگردان، بدون هیچ توضیح یا علامت نقل‌قول.\n\n"
)


def polish(tb, text, customer=""):
    doc = {"contents": [{"role": "user", "parts": [{"text": (
        POLISH_PROMPT
        + ("پیام مشتری (فقط برای فهم لحن؛ به آن پاسخ تازه نده):\n%s\n\n" % customer
           if customer else "")
        + "پاسخ پشتیبانی برای بازنویسی:\n%s" % text)}]}],
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 2048}}
    data, _model = tb._gemini_generate(json.dumps(doc).encode(), timeout=45, purpose="qa")
    parts = tb._gemini_response_parts(data)
    out = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    return out.strip("«»\"' \n")


def _do_polish(tb, chat_id, d):
    customer = support.db().execute(
        "SELECT body FROM sp_msg WHERE ticket_id=? AND side='customer' ORDER BY id DESC LIMIT 1",
        (d["tid"],)).fetchone()
    try:
        better = polish(tb, d["orig"] or d["text"], customer["body"] if customer else "")
    except Exception as exc:
        better = ""
        _log("polish failed: %s" % type(exc).__name__)
    if not better:
        tb.send_message(chat_id, "⚠️ هوش مصنوعی الان جواب نداد؛ متن خودت سر جایش است.")
        _show_preview(tb, chat_id, d, edit=True)
        return
    d.update(text=better[:support.MSG_MAX_CHARS], polished=True, ts=time.time())
    _show_preview(tb, chat_id, d, edit=True)


# ── buttons ─────────────────────────────────────────────────────────────────


def handle_callback(tb, data, chat_id, uid, cq_id, msg_id):
    _STATE["tb"] = _STATE["tb"] or tb
    if not is_admin(tb, uid):
        tb.answer_cq(cq_id, "فقط مدیر.", alert=True)
        return
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    try:
        if action == "l":
            page = int(parts[3]) if len(parts) > 3 else 0
            text, kb = list_view(arg or "open", page)
            tb.answer_cq(cq_id)
            res = tb.edit_message(chat_id, msg_id, text, kb)
            if not (isinstance(res, dict) and res.get("ok")):
                tb.send_message(chat_id, text, kb)
            return
        if action == "t":
            text, kb = thread_view(int(arg))
            tb.answer_cq(cq_id)
            if text is None:
                tb.send_message(chat_id, "این تیکت پیدا نشد.")
                return
            tb.send_message(chat_id, text, kb)
            return
        if action == "r":
            tb.answer_cq(cq_id)
            begin_reply(tb, chat_id, int(arg))
            return
        if action == "c":
            closed = support.admin_close(int(arg), actor="telegram:%s" % uid)
            tb.answer_cq(cq_id, "🔒 تیکت بسته شد." if closed else "از قبل بسته بود.")
            _refresh_buttons(tb, chat_id, msg_id, int(arg))
            return
        if action == "o":
            opened = support.admin_reopen(int(arg))
            tb.answer_cq(cq_id, "🔓 تیکت دوباره باز شد." if opened else "بسته نبود.")
            _refresh_buttons(tb, chat_id, msg_id, int(arg))
            return
        if action == "f":
            tb.answer_cq(cq_id)
            sent = 0
            for m in support.thread_rows(int(arg)):
                if not m["file"] or m["file_gone"]:
                    continue
                blob, mime = support.admin_file(m["id"])
                if blob and send_photo(tb, chat_id, blob, mime, "📎 %s — %s" % (
                        "مشتری" if m["side"] == "customer" else "پشتیبانی",
                        support.tehran_stamp(m["created_ts"]))):
                    sent += 1
            if not sent:
                tb.send_message(chat_id, "عکسی برای نشان دادن نماند.")
            return
        d = _draft(chat_id)
        if d is None or d["token"] != arg:
            tb.answer_cq(cq_id, "این پیش‌نویس دیگر باز نیست.", alert=True)
            return
        if action == "x":
            _DRAFTS.pop(chat_id, None)
            tb.answer_cq(cq_id, "لغو شد.")
            tb.edit_message(chat_id, msg_id, "❌ پاسخ تیکت #%s لغو شد."
                            % support.fa_digits(d["tid"]), [])
            return
        if action == "e":
            d.update(stage="await", ts=time.time())
            tb.answer_cq(cq_id)
            tb.send_message(chat_id, _rtl("✏️ متن تازه را بفرست (یا ویس). %s"
                                          % ("عکس پیوست سر جایش می‌ماند." if d.get("blob") else "")),
                            [[{"text": "❌ انصراف", "callback_data": "ays:x:%s" % d["token"]}]])
            return
        if action == "u":
            d.update(text=d["orig"], polished=False, ts=time.time())
            tb.answer_cq(cq_id)
            _show_preview(tb, chat_id, d, edit=True)
            return
        if action == "p":
            tb.answer_cq(cq_id, "✨ دارم مرتبش می‌کنم…")
            d["preview_mid"] = msg_id
            tb.edit_message(chat_id, msg_id, "✨ دارم متن را مؤدبانه و مرتب می‌کنم…", [])
            threading.Thread(target=_do_polish, args=(tb, chat_id, d), daemon=True).start()
            return
        if action == "s":
            _DRAFTS.pop(chat_id, None)
            support.support_reply(d["tid"], d.get("text") or "", d.get("blob"),
                                  actor="telegram:%s" % uid, chat_msg=msg_id,
                                  chat_id=chat_id)
            tb.answer_cq(cq_id, "در حال ارسال…")
            tb.edit_message(chat_id, msg_id, "⏳ پاسخ تیکت #%s در حال ارسال است…"
                            % support.fa_digits(d["tid"]), [])
            return
        tb.answer_cq(cq_id)
    except GoldError as exc:
        tb.answer_cq(cq_id, str(exc)[:190], alert=True)
    except Exception as exc:
        tb.answer_cq(cq_id, "خطا: %s" % type(exc).__name__, alert=True)
        _log("callback %s failed: %s\n%s" % (data, exc, traceback.format_exc()[-600:]))


def _refresh_buttons(tb, chat_id, msg_id, tid):
    t = support.ticket(tid)
    if t is None or not msg_id:
        return
    try:
        tb.tg_api("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": msg_id,
            "reply_markup": {"inline_keyboard": _ticket_buttons(t)}}, timeout=15)
    except Exception:
        pass
