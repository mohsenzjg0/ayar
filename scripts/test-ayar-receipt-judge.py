#!/usr/bin/env python3
"""«چک رسید عیار» — the receipt verdict, case by case, offline.

Every case here is a receipt that really came in, or the trick Mohsen used to
test the desk. The model's READING is handed in exactly as the worker hands
it (and the forensic look's answer as `forensic=`), so what is checked is the
rule, not a model's mood:

  * #16, 2026-09-23 11:41 — a REAL customer, everything exact, held for
    Mohsen because the model called the status-bar clock (11:40) against the
    receipt's time (11:41) «tampering». Must go through by itself.
  * #7, 2026-09-19 — a real بلوبانک transfer to the right IBAN, read into
    `destination_card`, hard-rejected as «somebody else's card».
  * IBAN/PAYA «ثبت شد، رسید نهایی نیست» — a payment; approved at once.
  * #15 — an old receipt with a digit changed. Its twin is found and the
    forensic look decides; without that look it waits for Mohsen.

    python3 scripts/test-ayar-receipt-judge.py
"""
import os
import pathlib
import shutil
import sys
import tempfile
from datetime import timedelta

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = tempfile.mkdtemp(prefix="ayar-receipt-judge-")
os.environ.update({"MOHSEN_BASE_DIR": TMP, "AYAR_PREVIEW_ALL": "1",
                   "GOLD_RATE_ONLINE": "0", "GOLD_REMINDER_OFF": "1"})
os.environ.pop("AYAR_MIGRATION_GATE", None)
sys.path.insert(0, str(ROOT))

import gold_shop  # noqa: E402
import ayar_billing as B  # noqa: E402

assert B.db_path().startswith(TMP), B.db_path()
FAILS = []
N = [0]
FA = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
TODAY = gold_shop.tehran_today()
JD = B.jalali_text(TODAY.isoformat()).translate(FA)


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


def shop():
    N[0] += 1
    uid = gold_shop.admin_create_user({
        "username": "rj%d" % N[0], "email": "rj%d@example.com" % N[0],
        "phone": "0935%07d" % N[0], "password": "Passw0rd!long", "plan": "demo", "days": 10})
    row = gold_shop.user_row(uid)
    return uid, {"owner": uid, "actor_id": uid, "kind": "user", "admin": False,
                 "username": row["username"], "plan": gold_shop.plan_state(row), "viewing": None}


def receipt(seed):
    """A fresh invoice with one uploaded photo; returns (invoice, receipt id, session)."""
    uid, s = shop()
    inv = B.create_invoice(s, {"plan": "monthly", "method": "card"})
    B.upload_receipt(s, inv["id"], b"\xff\xd8\xff\xe0" + bytes([seed % 256]) * 10 + os.urandom(3000))
    rid = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=? AND status='pending_ai'",
                         (inv["id"],)).fetchone()["id"]
    return inv, rid, s


def inv_user(inv):
    return B.db().execute("SELECT user_id FROM bl_invoice WHERE id=?", (inv["id"],)).fetchone()[0]


def reading(inv, **kw):
    """Case #16 as the model read it — the real customer's receipt."""
    base = {"is_bank_receipt": True, "stage": "result", "transfer_type": "card",
            "settlement_status": "completed", "transaction_success": True,
            "amount": str(inv["pay_toman"]), "amount_unit": "toman",
            "destination_card": "6219-86**-****-7677", "destination_iban": "",
            "destination_name": "محسن مظفردافن", "source_card": "5022-29**-****-%04d" % (7000 + N[0]),
            "tracking_numbers": ["%06d" % (894000 + N[0]), str(111946325000 + N[0] * 1000)], "date_jalali": JD,
            "time": "23:59", "bank": "بلو بانک (سامان)", "capture": "screenshot",
            "tamper_signs": [], "ai_generated_signs": [], "confidence": 95}
    base.update(kw)
    return base


def main():
    B.set_prices({"monthly": "999999", "yearly": "9999999", "lifetime": ""})
    B.set_card({"number": "6219861906927677", "holder": "محسن مظفر",
                "iban": "IR270560611828005118670601"})

    mails = []
    gold_shop.send_pro_activated_email = lambda *a, **k: mails.append(a) or True

    # ── #16: the real customer held over a clock ───────────────────────
    inv, rid, s = receipt(1)
    v = B.record_receipt_verdict(rid, reading(inv, tamper_signs=[
        "ساعت تراکنش (۱۱:۴۱) پس از ساعت ثبت‌شده در نوار وضعیت گوشی (۱۱:۴۰) است"]), "m")
    check("#16: an exact receipt with only a WEAK (old-style) sign goes through by itself",
          v["outcome"] == "auto_approved" and B.invoice_view(s, inv["id"])["status"] == "paid", v)
    check("…the sign is a note on Mohsen's card, not a reason to hold the customer",
          any("نوار وضعیت" in n for n in v["notes"]) and not v["soft"], v)
    import time as _t
    _t.sleep(0.3)
    check("the buyer is mailed «عیار پرو فعال شد» — once, with the plan and the new end date",
          len(mails) == 1 and mails[0][0] == inv_user(inv) and mails[0][1] == "monthly"
          and mails[0][2] and mails[0][4] == inv["id"], mails)
    B._mail_activated(B.db().execute("SELECT * FROM bl_invoice WHERE id=?", (inv["id"],)).fetchone(), {})
    _t.sleep(0.2)
    check("…and never twice for the same invoice", len(mails) == 1, mails)
    notes = [(n["title"] or "") + " | " + (n["body"] or "") for n in gold_shop.get_notifications(inv_user(inv))]
    check("the bell/push says «تبریک! 🥳 عیار پرو شما فعال شد | عیار در دست شماست… تا <date>»",
          any(t.startswith("تبریک! 🥳 عیار پرو شما فعال شد | عیار در دست شماست") and "تا ۱۴" in t for t in notes), notes)
    subject, page, text = gold_shop._pro_activated_bodies(gold_shop.user_row(inv_user(inv)), "yearly",
                                                          "۱۴۰۶/۰۷/۰۱", 9999999, 42)
    check("the mail: subject, RTL, plan, date, price, a way in",
          "عیار پرو" in subject and 'dir="rtl"' in page and "اشتراک سالانه" in page
          and "۱۴۰۶/۰۷/۰۱" in page and "۹٬۹۹۹٬۹۹۹ تومان" in page and "https://ayardevelop.com" in page
          and "عیار در دست شماست" in text and "<img" not in page, text)
    shots = os.environ.get("PRO_MAIL_SHOT")
    if shots:
        pathlib.Path(shots).write_text("<meta charset=utf-8><body style='margin:0'>" + page, encoding="utf-8")
    inv, rid, s = receipt(2)
    v = B.judge_receipt(rid, reading(inv, tamper_signs=[
        {"field": "ساعت", "sign": "ساعت نوار وضعیت یک دقیقه عقب‌تر است", "strength": "strong"}]))
    check("a STRONG sign asks for the forensic look instead of for Mohsen",
          v["needs_forensic"] and v["outcome"] == "auto_approved", v)
    v = B.record_receipt_verdict(rid, reading(inv, tamper_signs=[
        {"field": "ساعت", "sign": "ساعت نوار وضعیت یک دقیقه عقب‌تر است", "strength": "strong"}]),
        "m", forensic={"verdict": "genuine", "evidence": [], "summary": "رسید سالم است"})
    check("…and a «genuine» from it approves", v["outcome"] == "auto_approved", v)
    inv, rid, s = receipt(3)
    v = B.record_receipt_verdict(rid, reading(inv, tamper_signs=[
        {"field": "مبلغ", "sign": "رقم دوم مبلغ پررنگ‌تر است", "strength": "strong"}]),
        "m", forensic={"verdict": "unavailable"})
    check("…a model that cannot give it does not hold a customer over a sign",
          v["outcome"] == "auto_approved" and any("در دسترس" in n for n in v["notes"]), v)

    # ── #7: the IBAN read into the card field ──────────────────────────
    inv, rid, s = receipt(4)
    v = B.record_receipt_verdict(rid, reading(
        inv, destination_card="IR - 27 0560 6118 2800 5118 6706 01", destination_name="محسن مظفرافن",
        source_card="IR - 16 0560 6118 2800 5176 2564 01", amount=str(inv["pay_toman"] * 10),
        amount_unit="rial", tracking_numbers=["14055204038249"]), "m")
    check("#7: an IBAN written in the card field is compared as an IBAN — approved, not «wrong card»",
          v["outcome"] == "auto_approved" and v["iban_match"] is True, v)
    inv, rid, s = receipt(5)
    v = B.record_receipt_verdict(rid, reading(inv, destination_card="",
                                              destination_account="0611828005118670601"), "m")
    check("a bare account number inside our IBAN counts as our account",
          v["outcome"] == "auto_approved" and v["account_match"] is True, v)
    inv, rid, s = receipt(6)
    v = B.record_receipt_verdict(rid, reading(inv, destination_card="6037-99**-****-1111",
                                              destination_name="علی رضایی"), "m")
    check("somebody else's card AND name is still a hard reject", v["outcome"] == "rejected", v)
    inv, rid, s = receipt(7)
    v = B.judge_receipt(rid, reading(inv, destination_card="6037-99**-****-1111"))
    check("our holder's name on a number that does not match is a misread to look at, not a reject",
          v["outcome"] == "queued" and v["needs_forensic"] and "dest_conflict" in v["doubt_codes"], v)
    inv, rid, s = receipt(8)
    v = B.record_receipt_verdict(rid, reading(inv, destination_card="", destination_iban=""), "m")
    check("no number printed but our holder's name is: approved", v["outcome"] == "auto_approved", v)

    # ── شبا / پایا ─────────────────────────────────────────────────────
    later = B.jalali_text((TODAY + timedelta(days=3)).isoformat()).translate(FA)
    for seed, settle, date in ((9, "submitted", JD), (10, "pending", later)):
        inv, rid, s = receipt(seed)
        v = B.record_receipt_verdict(rid, reading(
            inv, transfer_type="iban", settlement_status=settle, transaction_success=None,
            destination_card="", destination_iban="IR27 0560 6118 2800 5118 6706 01",
            amount=str(inv["pay_toman"] * 10), amount_unit="rial", date_jalali=date,
            tracking_numbers=["%d" % (140507010000 + seed * 1000)]), "m")
        check("PAYA «%s»%s: approved at once, Mohsen told it may land later"
              % (settle, " with a later settlement date" if date != JD else ""),
              v["outcome"] == "auto_approved" and any("تأخیر" in n for n in v["notes"])
              and B.invoice_view(s, inv["id"])["status"] == "paid", v)
    inv, rid, s = receipt(11)
    v = B.record_receipt_verdict(rid, reading(inv, transfer_type="iban", stage="preview",
                                              transaction_success=None, settlement_status="unknown",
                                              tracking_numbers=[]), "m")
    check("a confirm screen BEFORE sending is not a payment: it waits",
          v["outcome"] == "queued" and "no_result" in v["doubt_codes"], v)
    inv, rid, s = receipt(12)
    v = B.record_receipt_verdict(rid, reading(inv, transaction_success=None, settlement_status="unknown"),
                                 "m", forensic={"verdict": "genuine", "summary": "رسید موفق",
                                                "reread": {"transaction_success": True}})
    check("success not seen by the first read, but the second look sees it: approved",
          v["outcome"] == "auto_approved", v)

    # ── money ──────────────────────────────────────────────────────────
    inv, rid, s = receipt(13)
    v = B.record_receipt_verdict(rid, reading(inv, amount=str(inv["pay_toman"] * 10), amount_unit="toman"), "m")
    check("the unique amount with the unit mislabelled is still exact", v["outcome"] == "auto_approved"
          and v["amount_toman"] == inv["pay_toman"], v)
    inv, rid, s = receipt(14)
    v = B.record_receipt_verdict(rid, reading(inv, amount="1000000"), "m")
    check("paying the round price (more than asked) goes through; the extra is noted",
          v["outcome"] == "auto_approved" and any("بیشتر" in n for n in v["notes"]), v)
    inv, rid, s = receipt(15)
    v = B.record_receipt_verdict(rid, reading(inv, amount=str(inv["pay_toman"] - 20000)), "m")
    check("paying less waits for Mohsen", v["outcome"] == "queued" and not v["needs_forensic"], v)
    inv, rid, s = receipt(16)
    v = B.record_receipt_verdict(rid, reading(inv, tracking_numbers=[], confidence=40, date_jalali=""), "m")
    check("unread tracking, date and a low confidence are notes, not a wait",
          v["outcome"] == "auto_approved", v)

    # ── dates ──────────────────────────────────────────────────────────
    old = B.jalali_text((TODAY - timedelta(days=3)).isoformat()).translate(FA)
    inv, rid, s = receipt(17)
    v = B.record_receipt_verdict(rid, reading(inv, date_jalali=old, amount=str(inv["pay_toman"] - 400)), "m")
    check("an older receipt with another amount is rejected", v["outcome"] == "rejected", v)
    inv, rid, s = receipt(18)
    v = B.record_receipt_verdict(rid, reading(inv, date_jalali=old), "m",
                                 forensic={"verdict": "genuine", "reread": {"date_jalali": JD}})
    check("the unique amount on a date read as «before» — the second read of the date settles it",
          v["outcome"] == "auto_approved", v)
    inv, rid, s = receipt(19)
    v = B.record_receipt_verdict(rid, reading(inv, date_jalali=old), "m",
                                 forensic={"verdict": "genuine", "reread": {"date_jalali": old}})
    check("…and if both reads say «before the invoice», Mohsen decides", v["outcome"] == "queued", v)

    # ── #15: an old receipt with a digit changed ───────────────────────
    inv, rid, s = receipt(20)
    real = reading(inv, source_card="621986******2258", time="00:35",
                   tracking_numbers=["130098056662"])
    B.record_receipt_verdict(rid, real, "m")
    inv2, rid2, s2 = receipt(21)
    copy = dict(real, amount=str(inv2["pay_toman"]), tracking_numbers=["130098056661"])
    v = B.judge_receipt(rid2, copy)
    check("#15: an edited copy of an earlier receipt is found (same payer card, same minute)",
          "twin" in v["doubt_codes"] and v["forensic_refs"] == [rid] and v["needs_forensic"], v)
    v = B.record_receipt_verdict(rid2, copy, "m", forensic={
        "verdict": "edited", "copy_of": "B", "summary": "کپی رسید قبلی با شمارهٔ دیگر",
        "evidence": [{"field": "شمارهٔ پیگیری", "what": "رقم آخر با بقیه هم‌تراز نیست"}]})
    check("…the forensic look calls it an edit → Mohsen's queue, flagged as a probable fake",
          v["outcome"] == "queued" and any("جعل" in x for x in v["soft"])
          and B.invoice_view(s2, inv2["id"])["status"] == "reviewing", v)
    inv3, rid3, s3 = receipt(22)
    v = B.record_receipt_verdict(rid3, dict(copy, amount=str(inv3["pay_toman"]), tracking_numbers=["130098056663"]), "m",
                                 forensic={"verdict": "unavailable"})
    check("…without the forensic look, a twin never goes through by itself", v["outcome"] == "queued", v)
    inv4, rid4, s4 = receipt(23)
    v = B.record_receipt_verdict(rid4, dict(copy, amount=str(inv4["pay_toman"]), tracking_numbers=["130098056664"]), "m",
                                 forensic={"verdict": "unsure"})
    check("…nor on an «unsure»", v["outcome"] == "queued", v)

    # ── tracking numbers ───────────────────────────────────────────────
    inv, rid, s = receipt(24)
    v = B.record_receipt_verdict(rid, reading(inv, tracking_numbers=["130098056662"]), "m")
    check("a full tracking number seen before is a hard reject", v["outcome"] == "rejected"
          and v["dup_tracking"], v)
    inv, rid, s = receipt(25)
    first_stan = B.db().execute("SELECT tracking FROM bl_receipt WHERE id=1").fetchone()[0].split(",")[0]
    v = B.judge_receipt(rid, reading(inv, tracking_numbers=[first_stan]))
    check("a six-digit STAN seen before is a doubt, not a verdict",
          v["outcome"] != "rejected" and "tracking_short_dup" in v["doubt_codes"], v)

    # the same payment sent again for the same invoice after a refusal
    uid, s = shop()
    inv = B.create_invoice(s, {"plan": "monthly", "method": "card"})
    B.upload_receipt(s, inv["id"], b"\xff\xd8\xff\xe0" + os.urandom(3100))
    r1 = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (inv["id"],)).fetchone()["id"]
    B.record_receipt_verdict(r1, reading(inv, is_bank_receipt=False, tracking_numbers=["556600112233"]), "m")
    B.upload_receipt(s, inv["id"], b"\xff\xd8\xff\xe0" + os.urandom(3200))
    r2 = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=? AND status='pending_ai'",
                        (inv["id"],)).fetchone()["id"]
    v = B.record_receipt_verdict(r2, reading(inv, tracking_numbers=["556600112233"]), "m")
    check("a clearer screenshot of the SAME payment for the same invoice is not a «duplicate»",
          v["outcome"] == "auto_approved", v)

    # ── «تأیید به‌هرحال» on a receipt the rules turned away ─────────────
    uid, s = shop()
    inv = B.create_invoice(s, {"plan": "monthly", "method": "card"})
    B.upload_receipt(s, inv["id"], b"\xff\xd8\xff\xe0" + os.urandom(3300))
    rr = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (inv["id"],)).fetchone()["id"]
    v = B.record_receipt_verdict(rr, reading(inv, destination_card="6037-99**-****-1111",
                                             destination_name="کسی دیگر",
                                             tracking_numbers=["778899001122"]), "m")
    check("(setup) the rules reject it", v["outcome"] == "rejected")
    B.decide_receipt(rr, "approve", "telegram:1")
    check("Mohsen can approve a rejected receipt after all → Pro", B.invoice_view(s, inv["id"])["status"] == "paid"
          and gold_shop.user_row(uid)["plan"] == "pro")

    print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
