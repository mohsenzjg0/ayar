#!/usr/bin/env python3
"""«پشتیبانی عیار» — ticket threads, Mohsen's bot composer and delivery, offline.

Against a throwaway data dir: no network, no bot, no mail provider. The mail
call and the bot are stand-ins that record what they were handed, so what is
checked is the real payload, the real card text and the real state machine.

    python3 scripts/test-ayar-support.py
"""
import os
import pathlib
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = tempfile.mkdtemp(prefix="ayar-support-test-")
assert "/opt/mohsen-app/data" not in os.path.realpath(TMP)
os.environ.update({"MOHSEN_BASE_DIR": TMP, "AYAR_PREVIEW_ALL": "1",
                   "GOLD_RATE_ONLINE": "0", "GOLD_REMINDER_OFF": "1",
                   "RESEND_API_KEY": ""})
sys.path.insert(0, str(ROOT))

import gold_shop  # noqa: E402
import ayar_support as SP  # noqa: E402
import ayar_support_worker as W  # noqa: E402

assert gold_shop._db_path().startswith(TMP), gold_shop._db_path()
assert SP.db_path().startswith(TMP), SP.db_path()

FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


def raises(fn, needle=""):
    try:
        fn()
    except gold_shop.GoldError as e:
        return needle in str(e)
    return False


def make_user(n, email=None):
    return gold_shop.admin_create_user({
        "username": "shop%d" % n, "email": email or "shop%d@example.com" % n,
        "phone": "0912%07d" % n, "password": "Passw0rd!long", "plan": "demo", "days": 30})


def me_for(uid):
    row = gold_shop.user_row(uid)
    return {"owner": uid, "username": row["username"], "email": row["email"],
            "phone": row["phone"], "admin": False, "viewing": None}


A = make_user(1)
B = make_user(2)
gold_shop.save_settings(A, {"shop_name": "طلافروشی <آفتاب>"})

print("\n== an old letter is filed, not announced ==")
old = time.time() - 5 * 86400
conn = gold_shop.db()
with gold_shop._DB_LOCK:
    conn.execute("INSERT INTO gs_ticket(owner,username,category,message,contact,created_at) "
                 "VALUES(?,?,?,?,?,?)", (A, "shop1", "پیشنهاد", "نامهٔ قدیمی",
                                         "shop1@example.com",
                                         gold_shop.datetime.fromtimestamp(old).astimezone()
                                         .isoformat(timespec="seconds")))
    conn.commit()
check("first import threads the old letter", SP.import_ledger_tickets() == 1)
old_msg = SP.db().execute("SELECT * FROM sp_msg ORDER BY id LIMIT 1").fetchone()
check("…without waking the bot for it", old_msg["tg"] == "skip")
check("a second import adds nothing", SP.import_ledger_tickets() == 0)

print("\n== a new ticket becomes a thread at once ==")
res = gold_shop.send_ticket(A, {"category": "پشتیبانی عمومی", "message": "بانکم پاک شد، کمک!",
                                "email": "reply-here@example.com"}, me_for(A))
tid = res["id"]
t = SP.ticket(tid)
check("the thread's id IS the gs_ticket id", t is not None and t["owner"] == A)
check("status open", t["status"] == "open")
first = SP.thread_rows(tid)
check("the letter is its first message", len(first) == 1 and first[0]["side"] == "customer"
      and first[0]["body"] == "بانکم پاک شد، کمک!")
check("…and the bot owes Mohsen a card for it", first[0]["tg"] == "pending")
check("importing again does not duplicate it", SP.import_ledger_tickets() == 0
      and len(SP.thread_rows(tid)) == 1)

print("\n== a shop sees only its own tickets ==")
mine = SP.customer_tickets(A)
check("shop A lists both of its tickets", [x["id"] for x in mine][:1] == [tid] and len(mine) == 2)
check("shop B lists nothing", SP.customer_tickets(B) == [])
check("shop B cannot open A's thread", raises(lambda: SP.customer_thread(B, tid), "پیدا نشد"))
check("shop B cannot write in A's thread", raises(lambda: SP.customer_reply(B, tid, "سلام"), "پیدا نشد"))

print("\n== the shop writes back, within ceilings ==")
now = time.time() + 10
SP.customer_reply(A, tid, "یک توضیح دیگر", now=now)
check("a follow-up is stored and owed to the bot",
      SP.thread_rows(tid)[-1]["body"] == "یک توضیح دیگر" and SP.thread_rows(tid)[-1]["tg"] == "pending")
check("a second message in the same breath is refused",
      raises(lambda: SP.customer_reply(A, tid, "باز هم", now=now + 1), "صبر کن"))
check("the same text twice in two minutes is refused",
      raises(lambda: SP.customer_reply(A, tid, "یک توضیح دیگر", now=now + 30), "همین پیام"))
check("an empty message is refused", raises(lambda: SP.customer_reply(A, tid, "   ", now=now + 60)))
check("a message over the limit is refused",
      raises(lambda: SP.customer_reply(A, tid, "x" * 4001, now=now + 60), "طولانی"))

print("\n== Mohsen answers; delivery is claimed once ==")
sent_mail = []


def fake_resend(payload, idem, timeout):
    sent_mail.append((payload, idem))
    return 200, {"id": "email-%d" % len(sent_mail)}, ""


gold_shop._resend_post = fake_resend
gold_shop._resend_key = lambda: "test-key"
reply = "سلام <script>alert(1)</script>\nبانکتان را از «بازگردانی» برگردانید."
mid = SP.support_reply(tid, reply, actor="telegram:1", chat_msg=4242, now=now + 100)
t = SP.ticket(tid)
check("the ticket is now answered", t["status"] == "answered" and t["answered_ts"] > 0)
row = SP.claim_delivery(now=now + 101)
check("the answer is claimed for delivery", row is not None and row["id"] == mid)
check("…and nobody else can claim it", SP.claim_delivery(now=now + 102) is None)
result = SP.deliver(row)
merged = SP.finish_delivery(mid, result)
check("the email went through the real sender", result.get("email", "").startswith("sent:"))
payload, idem = sent_mail[-1]
check("to the account's current address", payload["to"] == ["shop1@example.com"])
check("the subject names the ticket", "#" in payload["subject"] and "پاسخ پشتیبانی عیار" in payload["subject"])
check("the answer is escaped in the HTML", "<script>" not in payload["html"]
      and "&lt;script&gt;" in payload["html"])
check("the shop name is escaped too", "&lt;آفتاب&gt;" in payload["html"])
check("the email carries the button back into the app",
      "مشاهده و پاسخ در عیار" in payload["html"] and ("?ticket=%d" % tid) in payload["html"])
check("the email quotes the shop's own last message", "یک توضیح دیگر" in payload["html"])
check("a plain-text body exists", "بازگردانی" in payload["text"])
check("the idempotency key is per answer", idem.startswith("support-"))
check("the chat message to edit is remembered", merged.get("chat_msg") == 4242)
note = gold_shop.db().execute(
    "SELECT n.*, r.recipient_user_id, r.read_at FROM gs_notification n JOIN "
    "gs_notification_recipient r ON r.notification_id=n.id WHERE n.audience=?",
    ("support:ticket:%d" % tid,)).fetchone()
check("a card is on the shop's bell", note is not None and note["recipient_user_id"] == A)
check("…from «پشتیبانی عیار»", note["sender_name"] == "پشتیبانی عیار")
check("the delivery is marked done", SP.db().execute(
    "SELECT delivery FROM sp_msg WHERE id=?", (mid,)).fetchone()[0] == "done")

print("\n== unread, and reading it ==")
check("one unread answer", SP.unread_count(A) == 1)
check("B has no unread", SP.unread_count(B) == 0)
state = gold_shop.state(A, session=me_for(A))
check("state() carries the unread count", state["support"]["unread"] == 1)
thread = SP.customer_thread(A, tid, now=now + 200)
check("the thread shows the answer on support's side",
      thread["messages"][-1]["side"] == "support" and thread["messages"][-1]["body"] == reply)
check("opening it clears unread", SP.unread_count(A) == 0)
read_at = gold_shop.db().execute(
    "SELECT r.read_at FROM gs_notification n JOIN gs_notification_recipient r "
    "ON r.notification_id=n.id WHERE n.audience=?", ("support:ticket:%d" % tid,)).fetchone()[0]
check("…and marks the bell's card read", bool(read_at))

print("\n== screenshots ==")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 400
SP.customer_upload(A, tid, PNG, now=now + 300)
pic = SP.thread_rows(tid)[-1]
check("an image is stored with the message", pic["file"] and pic["file_mime"] == "image/png")
check("the owner can read it back", SP.customer_file(A, pic["id"])[0] == PNG)
check("another shop cannot", SP.customer_file(B, pic["id"]) == (None, None))
check("a non-image is refused",
      raises(lambda: SP.customer_upload(A, tid, b"GIF89a" + b"0" * 500, now=now + 400), "فقط عکس"))
check("an oversize image is refused",
      raises(lambda: SP.customer_upload(A, tid, b"\xff\xd8\xff" + b"0" * (SP.FILE_MAX_BYTES + 1),
                                        now=now + 500), "۸ مگابایت"))
fake = SP.db().execute("SELECT * FROM sp_msg WHERE id=?", (pic["id"],)).fetchone()
evil = dict(fake)
evil["file"] = "../../../etc/passwd"
check("a path outside the files folder is never read", SP._read_file(evil) == (None, None))
check("the upload re-opened nothing it should not (still open after a customer message)",
      SP.ticket(tid)["status"] == "open")

print("\n== closing and re-opening ==")
SP.customer_close(A, tid, now=now + 600)
check("the shop closed it", SP.ticket(tid)["status"] == "closed"
      and SP.ticket(tid)["closed_by"] == "customer")
check("…and Mohsen is told", SP.thread_rows(tid)[-1]["side"] == "system"
      and SP.thread_rows(tid)[-1]["tg"] == "pending")
SP.customer_reply(A, tid, "ببخشید یک سؤال دیگر", now=now + 700)
check("writing on a closed ticket opens it again", SP.ticket(tid)["status"] == "open")
check("support can close", SP.admin_close(tid, now=now + 800) and SP.ticket(tid)["status"] == "closed")
check("closing twice is a no-op", SP.admin_close(tid, now=now + 801) is False)
check("support can re-open", SP.admin_reopen(tid, now=now + 900)
      and SP.ticket(tid)["status"] in ("open", "answered"))

print("\n== the address an answer goes to ==")
res2 = gold_shop.send_ticket(B, {"category": "سوال", "message": "سلام", "email": "b-typed@example.com"},
                             me_for(B))
with SP._tx() as c:
    c.execute("UPDATE sp_ticket SET contact='not-an-email' WHERE id=?", (res2["id"],))
check("a broken contact falls back to the account's email",
      SP.email_destination(SP.ticket(res2["id"])) == "shop2@example.com")
with gold_shop._DB_LOCK:
    gold_shop.db().execute("UPDATE gs_user SET email=? WHERE id=?",
                           ("shop2-new@example.com", B))
    gold_shop.db().commit()
check("an email change supersedes the address copied into an old ticket",
      SP.email_destination(SP.ticket(res2["id"])) == "shop2-new@example.com")
with gold_shop._DB_LOCK:
    gold_shop.db().execute("UPDATE gs_user SET email='' WHERE id=?", (B,))
    gold_shop.db().commit()
with SP._tx() as c:
    c.execute("UPDATE sp_ticket SET contact='legacy@example.com' WHERE id=?", (res2["id"],))
check("a legacy ticket still falls back to its contact when the account has no email",
      SP.email_destination(SP.ticket(res2["id"])) == "legacy@example.com")

print("\n== housekeeping ==")
# gs_ticket's own 45-second wall is `send_ticket`'s business, pinned by
# test-gold-support-ticket.py; here it would only slow the fixture down.
gold_shop._ticket_allowance = lambda owner, msg: None
t3 = gold_shop.send_ticket(B, {"category": "سوال", "message": "سؤال سوم", "email": "b@example.com"},
                           me_for(B))["id"]
long_ago = time.time() - 3 * 86400
m3 = SP.support_reply(t3, "جواب", now=long_ago)
with SP._tx() as c:
    c.execute("UPDATE sp_ticket SET last_customer_ts=? WHERE id=?", (long_ago - 60, t3))
    c.execute("UPDATE sp_msg SET delivery='done' WHERE id=?", (m3,))
SP.customer_upload(B, t3, PNG, now=time.time() + 5000)
pic3 = SP.thread_rows(t3)[-1]
with SP._tx() as c:
    c.execute("UPDATE sp_msg SET created_ts=? WHERE id=?", (time.time() - 91 * 86400, pic3["id"]))
    c.execute("UPDATE sp_ticket SET status='answered', last_customer_ts=? WHERE id=?",
              (long_ago - 60, t3))
hk = SP.housekeeping()
check("an answered ticket nobody wrote back on for 48h closes itself",
      SP.ticket(t3)["status"] == "closed" and SP.ticket(t3)["closed_by"] == "auto", hk)
check("a 90-day-old screenshot is removed, its message kept",
      SP.db().execute("SELECT file_gone FROM sp_msg WHERE id=?", (pic3["id"],)).fetchone()[0] == 1
      and not os.path.exists(os.path.join(SP.files_dir(), pic3["file"])))
check("a ticket answered one hour ago is left alone", SP.housekeeping()["closed"] == 0)

print("\n== the bot: cards, composer, delivery receipt ==")


class FakeBot:
    ADMIN_ID = 777
    TOKEN = "x"

    def __init__(self):
        self.sent, self.edits, self.cq, self.logs, self.deleted = [], [], [], [], []
        self.CTX = {"tmp_dir": TMP}
        self.polished = "سلام وقت‌تان بخیر؛ لطفاً از «بازگردانی» استفاده بفرمایید."

    def send_message(self, chat, text, kb=None, **kw):
        self.sent.append((chat, text, kb))
        return {"ok": True, "result": {"message_id": 1000 + len(self.sent)}}

    def edit_message(self, chat, mid, text, kb=None):
        self.edits.append((chat, mid, text, kb))
        return {"ok": True}

    def answer_cq(self, cq_id, text=None, alert=False):
        self.cq.append((text, alert))

    def log_event(self, kind, detail):
        self.logs.append(detail)

    def delete_message(self, chat, mid):
        self.deleted.append(mid)

    def tg_api(self, method, params=None, timeout=30):
        return {"ok": True}

    def _gemini_generate(self, body, timeout=10, purpose="qa", **kw):
        self.polish_body = body
        return {"candidates": [{"content": {"parts": [{"text": self.polished}]}}]}, "m"

    def _gemini_response_parts(self, data):
        return data["candidates"][0]["content"]["parts"]


tb = FakeBot()
W._STATE["tb"] = tb
photos = []
W.send_photo = lambda bot, chat, blob, mime, caption="", kb=None: photos.append((chat, caption, kb)) or True
W.tick(now=time.time())
cards = [text for _c, text, _k in tb.sent]
check("the bot got a card for the new ticket",
      any("تیکت تازه" in c and "بانکم پاک شد" in c for c in cards), cards[:3])
check("and one for the follow-up", any("پیام تازه" in c for c in cards))
check("and one for «the shop closed it»", any("مشتری تیکت" in c and "را بست" in c for c in cards))
check("the screenshot went as a photo with buttons", photos and photos[0][2])
check("the old filed letter did not become a card", not any("نامهٔ قدیمی" in c for c in cards))
check("every card has «✍️ پاسخ»", all(any(b["text"] == "✍️ پاسخ" for row in (k or []) for b in row)
                                      for _c, _t, k in tb.sent))
check("HTML in the shop name is escaped on the card",
      any("&lt;آفتاب&gt;" in c for c in cards) and not any("<آفتاب>" in c for c in cards))
check("nothing is owed to the bot any more", not SP.pending_for_bot())

tb.sent.clear()
W.handle_callback(tb, "ays:r:%d" % tid, 777, 777, "cq1", 55)
check("«✍️ پاسخ» opens the composer", W._draft(777) is not None and "پاسخ تیکت" in tb.sent[-1][1])
check("a command escapes the composer", W.handle_message(tb, {"text": "/status"}, 777, "/status") is False
      and W._draft(777) is None)
W.handle_callback(tb, "ays:r:%d" % tid, 777, 777, "cq2", 55)
consumed = W.handle_message(tb, {"text": "بانک را برمی‌گردانیم"}, 777, "بانک را برمی‌گردانیم")
d = W._draft(777)
check("his text becomes a preview", consumed and d["stage"] == "preview"
      and "پیش‌نمایش" in tb.sent[-1][1])
labels = [b["text"] for row in tb.sent[-1][2] for b in row]
check("preview offers send / polish / edit / cancel",
      {"✅ ارسال", "✨ مؤدبانه‌اش کن", "✏️ ویرایش", "❌ انصراف"} <= set(labels), labels)
check("while a preview waits, his next message goes to its own route",
      W.handle_message(tb, {"text": "https://x.com/a"}, 777, "https://x.com/a") is False)
before = len(tb.edits)
W.handle_callback(tb, "ays:p:%s" % d["token"], 777, 777, "cq3", d["preview_mid"])
for _ in range(50):
    if W._draft(777).get("polished"):
        break
    time.sleep(0.05)
check("«مؤدبانه‌اش کن» rewrites the text", W._draft(777)["text"] == tb.polished)
check("the rewrite prompt keeps facts and forbids a signature",
      "امضا" in __import__("json").loads(tb.polish_body)["contents"][0]["parts"][0]["text"]
      and "اضافه یا حذف نکن" in __import__("json").loads(tb.polish_body)["contents"][0]["parts"][0]["text"])
W.handle_callback(tb, "ays:u:%s" % d["token"], 777, 777, "cq4", d["preview_mid"])
check("«↩️ متن خودم» restores his words", W._draft(777)["text"] == "بانک را برمی‌گردانیم")
W.handle_callback(tb, "ays:s:%s" % d["token"], 777, 666, "cq5", d["preview_mid"])
check("a stranger's tap on «ارسال» does nothing", tb.cq[-1][1] is True and W._draft(777) is not None)
W.handle_callback(tb, "ays:s:%s" % d["token"], 777, 777, "cq6", d["preview_mid"])
last = SP.thread_rows(tid)[-1]
check("«ارسال» stores the answer", last["side"] == "support" and last["body"] == "بانک را برمی‌گردانیم")
check("the composer is closed after sending", W._draft(777) is None)
check("a replayed «ارسال» cannot send twice",
      (W.handle_callback(tb, "ays:s:%s" % d["token"], 777, 777, "cq7", 1) or True)
      and [r["side"] for r in SP.thread_rows(tid)].count("support") == 2)
tb.edits.clear()
W.tick(now=time.time())
check("delivery edits the preview into a receipt",
      tb.edits and tb.edits[-1][1] == d["preview_mid"] and "فرستاده شد" in tb.edits[-1][2])
check("the receipt says which channels landed", "ایمیل: رسید" in tb.edits[-1][2]
      and "اعلان داخل عیار: ✓" in tb.edits[-1][2])

print("\n== the bot: lists and threads ==")
text, kb = W.list_view("all")
check("the list counts tickets", "در انتظار پاسخ" in text and kb)
text, kb = W.thread_view(tid)
check("the thread shows both sides", "مشتری" in text and "پشتیبانی" in text)
check("the thread offers the screenshots", any("عکس" in b["text"] for row in kb for b in row))
check("an unknown ticket is answered honestly", W.thread_view(999999) == (None, None))

print("\n== two admins (the move to @AyarDevelopBot) ==")


class TwoAdmins(FakeBot):
    ADMIN_ID = 0
    ADMIN_IDS = [777, 888]
    NAMES = {777: "محسن", 888: "علی"}
    DOWN = set()

    def send_message(self, chat, text, kb=None, **kw):
        if chat in self.DOWN:
            return {"ok": False, "description": "Forbidden: bot was blocked by the user"}
        return FakeBot.send_message(self, chat, text, kb, **kw)

    def admin_name(self, uid):
        return self.NAMES.get(uid, "")


tb2 = TwoAdmins()
W._STATE["tb"] = tb2
C = make_user(3)
res3 = gold_shop.send_ticket(C, {"category": "مالی", "message": "فاکتور کجاست؟",
                                 "email": "shop3@example.com"}, me_for(C))
tid3 = res3["id"]
W.tick(now=time.time())
to = [c for c, text, _k in tb2.sent if "فاکتور کجاست" in text]
check("a new ticket is a card in EVERY admin's chat", sorted(to) == [777, 888], to)

TwoAdmins.DOWN = {888}
tb2.sent.clear()
gold_shop.send_ticket(C, {"category": "سوال", "message": "یک سؤال تازه از C",
                          "email": "shop3@example.com"}, me_for(C))
W.tick(now=time.time())
t4 = [m for m in SP.thread_rows(max(r["id"] for r in SP.db().execute("SELECT id FROM sp_ticket")))]
check("one admin who blocked the bot does not hold the other's card hostage",
      any(c == 777 and "یک سؤال تازه از C" in text for c, text, _k in tb2.sent)
      and t4 and t4[0]["tg"] == "sent", [(c, text[:30]) for c, text, _k in tb2.sent])
TwoAdmins.DOWN = set()

W.handle_callback(tb2, "ays:r:%d" % tid3, 777, 777, "cq21", 71)
tb2.sent.clear()
W.handle_callback(tb2, "ays:r:%d" % tid3, 888, 888, "cq22", 72)
check("the second admin is told the first is already writing",
      "محسن" in tb2.sent[-1][1] and "همین حالا" in tb2.sent[-1][1], tb2.sent[-1][1])
W.drop_draft(777)
check("drop_draft closes a composer from outside", W._draft(777) is None and W._draft(888) is not None)
W.handle_callback(tb2, "ays:r:%d" % tid3, 666, 666, "cq23", 73)
check("a stranger cannot open the composer", tb2.cq[-1][1] is True and W._draft(666) is None)
W.handle_message(tb2, {"text": "فاکتور در بخش «خرید» است"}, 888, "فاکتور در بخش «خرید» است")
d2 = W._draft(888)
W.handle_callback(tb2, "ays:s:%s" % d2["token"], 888, 888, "cq24", d2["preview_mid"])
row = SP.thread_rows(tid3)[-1]
check("the answer is stored with the admin who sent it",
      row["side"] == "support" and row["actor"] == "telegram:888", dict(row))
tb2.sent.clear()
tb2.edits.clear()
W.tick(now=time.time())
check("the sender's own preview becomes the receipt",
      tb2.edits and tb2.edits[-1][0] == 888 and tb2.edits[-1][1] == d2["preview_mid"]
      and "فرستاده شد" in tb2.edits[-1][2], tb2.edits)
copy = [(c, text) for c, text, _k in tb2.sent if "فرستاده شد" in text]
check("the other admin gets a copy naming who answered, with the answer",
      copy and copy[0][0] == 777 and "علی" in copy[0][1] and "بخش «خرید»" in copy[0][1], copy)
check("… and the sender is not sent a second one", not any(c == 888 for c, _t in copy), copy)

W._STATE["tb"] = tb

print("\n== the whole thing never touched the live data dir ==")
check("support DB under the temp dir", SP.db_path().startswith(TMP))
check("files under the temp dir", SP.files_dir().startswith(TMP))

print()
if FAILS:
    print("FAILED %d:" % len(FAILS))
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print("AYAR_SUPPORT_OK")
