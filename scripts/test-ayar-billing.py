#!/usr/bin/env python3
"""«خرید عیار پرو» — the billing core, offline, against a throwaway data dir.

No network, no bot, no browser: the chain readings and the model's reading of
a receipt are handed in exactly the shape the worker hands them, so every rule
Mohsen set is checked as arithmetic.

    python3 scripts/test-ayar-billing.py
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
from datetime import timedelta

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = tempfile.mkdtemp(prefix="ayar-billing-test-")
assert "/opt/mohsen-app/data" not in os.path.realpath(TMP)
os.environ.update({"MOHSEN_BASE_DIR": TMP, "AYAR_PREVIEW_ALL": "1",
                   "GOLD_RATE_ONLINE": "0", "GOLD_REMINDER_OFF": "1"})
os.environ.pop("AYAR_MIGRATION_GATE", None)
sys.path.insert(0, str(ROOT))

import gold_shop  # noqa: E402
import ayar_billing as B  # noqa: E402

assert gold_shop._db_path().startswith(TMP), gold_shop._db_path()
assert B.db_path().startswith(TMP), B.db_path()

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


N = [0]


def make_user(plan="demo", days=30):
    N[0] += 1
    uid = gold_shop.admin_create_user({
        "username": "shop%d" % N[0], "email": "s%d@example.com" % N[0],
        "phone": "0912%07d" % N[0], "password": "Passw0rd!long", "plan": plan,
        "days": days})
    return uid


def session_for(uid):
    row = gold_shop.user_row(uid)
    return {"owner": uid, "actor_id": uid, "kind": "user", "admin": False,
            "username": row["username"], "plan": gold_shop.plan_state(row),
            "viewing": None}


def until_of(uid):
    return gold_shop.user_row(uid)["plan_until"]


def left(uid):
    return gold_shop.plan_state(gold_shop.user_row(uid))["days_left"]


TODAY = gold_shop.tehran_today()
BSC_META = {"bsc:usdt": {"symbol": "USDT", "decimals": 18},
            "bsc:usdc": {"symbol": "USDC", "decimals": 18},
            "bsc:native": {"symbol": "BNB", "decimals": 18}}


def e18(x):
    from decimal import Decimal
    return int(Decimal(str(x)).scaleb(18))


def main():
    # ── plans: stacking ─────────────────────────────────────────────────
    u = make_user("pro", 25)
    rec = gold_shop.extend_plan_for_purchase(u, "monthly")
    check("pro 25 days + monthly = 55 days", left(u) == 55, left(u))
    check("the purchase record names both ends", rec["prev_until"] and rec["new_until"] == until_of(u))
    d = make_user("demo", 20)
    gold_shop.extend_plan_for_purchase(d, "monthly")
    check("demo 20 days + monthly = 50 days pro",
          left(d) == 50 and gold_shop.user_row(d)["plan"] == "pro", (left(d),))
    e = make_user("pro", 5)
    gold_shop.set_user_plan(e, "pro", until=(TODAY - timedelta(days=4)).isoformat())
    gold_shop.extend_plan_for_purchase(e, "yearly")
    check("expired + yearly = 365 from today", left(e) == 365, left(e))
    lt = make_user("pro", 10)
    gold_shop.extend_plan_for_purchase(lt, "lifetime")
    check("lifetime purchase leaves no end date",
          gold_shop.plan_state(gold_shop.user_row(lt))["forever"])
    check("a lifetime account cannot buy again",
          raises(lambda: gold_shop.extend_plan_for_purchase(lt, "monthly"), "دائمی"))

    # ── admin console stacking ──────────────────────────────────────────
    a = make_user("pro", 25)
    gold_shop.set_user_plan(a, "pro", days=30, stack=True)
    check("console with stack: 25 + 30 = 55", left(a) == 55, left(a))
    gold_shop.set_user_plan(a, "pro", days=30, stack=False)
    check("console without stack keeps the old from-today rule", left(a) == 30, left(a))
    gold_shop.set_user_plan(a, "demo", days=7, stack=True)
    check("a demotion is never stacked on pro time", left(a) == 7, left(a))
    exact = (TODAY + timedelta(days=100)).isoformat()
    gold_shop.set_user_plan(a, "pro", until=exact, stack=True)
    check("an exact date is exactly that date", until_of(a) == exact)

    # ── revoke arithmetic ───────────────────────────────────────────────
    r1 = make_user("demo", 20)
    ap1 = gold_shop.extend_plan_for_purchase(r1, "monthly")
    ap2 = gold_shop.extend_plan_for_purchase(r1, "monthly")
    gold_shop.revoke_plan_purchase(r1, ap1, later_purchases=1)
    check("revoking the first of two months leaves the second (80 → 50)",
          left(r1) == 50 and gold_shop.user_row(r1)["plan"] == "pro", left(r1))
    gold_shop.revoke_plan_purchase(r1, ap2, later_purchases=0, back_to_demo=True)
    check("revoking the only remaining purchase returns the demo (20 days)",
          left(r1) == 20 and gold_shop.user_row(r1)["plan"] == "demo",
          (left(r1), gold_shop.user_row(r1)["plan"]))
    r2 = make_user("pro", 5)
    gold_shop.set_user_plan(r2, "pro", until=(TODAY - timedelta(days=2)).isoformat())
    ap = gold_shop.extend_plan_for_purchase(r2, "monthly")
    gold_shop.revoke_plan_purchase(r2, ap, 0)
    check("revoking a purchase made on an expired account locks it again",
          gold_shop.plan_state(gold_shop.user_row(r2))["expired"], until_of(r2))

    # ── settings ────────────────────────────────────────────────────────
    buyer = make_user("pro", 25)
    s = session_for(buyer)
    check("no price → not for sale",
          raises(lambda: B.create_invoice(s, {"plan": "monthly", "method": "crypto",
                                              "asset": "usdt_bep20"}), "اعلام نشده"))
    check("price floor refused", raises(lambda: B.set_prices({"monthly": "5000"}), "بین"))
    B.set_prices({"monthly": "۱٬۲۰۰٬۰۰۰", "yearly": "12000000", "lifetime": ""})
    check("Persian digits and separators are read as a price",
          B.prices() == {"monthly": 1200000, "yearly": 12000000, "lifetime": None}, B.prices())
    check("a card that fails Luhn is refused",
          raises(lambda: B.set_card({"number": "6037991234567890", "holder": "x"}), "درست"))
    check("Mohsen's initial IBAN is valid and visible in the same setting",
          B.card()["iban"] == "IR270560611828005118670601"
          and B.iban_valid(B.card()["iban"]), B.card())
    check("an invalid IBAN is refused",
          raises(lambda: B.set_card({"number": "", "iban": "IR270000000000000000000000",
                                      "holder": "x"}), "شبا"))
    check("card-to-card cannot open before a card is set",
          raises(lambda: B.create_invoice(s, {"plan": "monthly", "method": "card"}), "راه‌اندازی"))
    B.set_card({"number": "6037-9975-9942-3515", "holder": "محسن تست", "bank": "ملی"})
    check("a valid card and the configured IBAN are stored and ready",
          B.card()["ready"] and B.card()["card_ready"] and B.card()["iban_ready"]
          and B.card()["iban"] == "IR270560611828005118670601", B.card())
    changed = B.set_card({"number": "6037997599423515", "holder": "محسن تست", "bank": "ملی",
                          "iban": "IR970560611828005118670602"})
    check("the admin setting changes the IBAN through the same mechanism as the card",
          changed["iban"] == "IR970560611828005118670602" and changed["iban_ready"], changed)
    B.set_card({"number": "6037997599423515", "holder": "محسن تست", "bank": "ملی",
                "iban": "IR270560611828005118670601"})
    check("admin cannot buy for a shop",
          raises(lambda: B.create_invoice({"admin": True, "owner": 0},
                                          {"plan": "monthly", "method": "card"}), "مغازه‌دار"))
    check("a lifetime shop is told it needs nothing",
          raises(lambda: B.create_invoice(session_for(lt), {"plan": "monthly",
                                                            "method": "card"}), "دائمی"))

    # ── card invoice: unique amount, limits ─────────────────────────────
    inv = B.create_invoice(s, {"plan": "monthly", "method": "card"})
    check("card invoice opens with a unique amount just under the price",
          inv["status"] == "open" and 1200000 - 999 <= inv["pay_toman"] < 1200000, inv.get("pay_toman"))
    check("card invoice lasts 24 hours", abs(inv["seconds_left"] - 86400) < 5)
    check("the card is on the invoice", inv["card"]["number"] == "6037997599423515"
          and inv["card"]["holder"] == "محسن تست"
          and inv["card"]["iban"] == "IR270560611828005118670601")
    inv2 = B.create_invoice(s, {"plan": "yearly", "method": "card"})
    check("two open invoices get different unique amounts", inv2["pay_toman"] != inv["pay_toman"])
    check("a third open invoice is refused",
          raises(lambda: B.create_invoice(s, {"plan": "monthly", "method": "card"}), "دو فاکتور"))
    B.cancel_invoice(s, inv2["id"])
    check("cancelling frees a place", B.client_state(s)["limits"]["open_left"] == 1)
    for _ in range(3):
        extra = B.create_invoice(s, {"plan": "monthly", "method": "card"})
        B.cancel_invoice(s, extra["id"])
    check("five requests a day, counted even when cancelled",
          raises(lambda: B.create_invoice(s, {"plan": "monthly", "method": "card"}), "امروز"))

    # ── receipts ────────────────────────────────────────────────────────
    jpeg = b"\xff\xd8\xff\xe0" + os.urandom(4000)
    check("a non-image is refused",
          raises(lambda: B.upload_receipt(s, inv["id"], b"hello" * 1000), "فقط عکس"))
    got = B.upload_receipt(s, inv["id"], jpeg)
    check("a receipt puts the invoice under review", got["status"] == "reviewing")
    check("a second receipt waits for the first",
          raises(lambda: B.upload_receipt(s, inv["id"], jpeg + b"x"), "در حال بررسی"))
    rid = got["receipts"][0]["id"]
    when = gold_shop.jalali_text if hasattr(gold_shop, "jalali_text") else None
    jy = B.jalali_text(TODAY.isoformat()).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
    good = {"is_bank_receipt": True, "transaction_success": True,
            "amount": str(inv["pay_toman"] * 10), "amount_unit": "rial",
            "destination_card": "6037-99**-****-3515", "tracking_numbers": ["۱۲۳۴۵۶۷۸۹۰۱۲"],
            "date_jalali": jy, "time": "23:59", "tamper_signs": [], "ai_generated_signs": [],
            "confidence": 93}
    v = B.record_receipt_verdict(rid, good, "test-model")
    check("an exact receipt is approved automatically", v["outcome"] == "auto_approved", v)
    view = B.invoice_view(s, inv["id"])
    check("…and the invoice is paid and the plan extended (25 + 30 = 55)",
          view["status"] == "paid" and left(buyer) == 55, (view["status"], left(buyer)))
    ev = B.db().execute("SELECT tg FROM bl_event WHERE kind='receipt_auto'").fetchone()
    check("Mohsen is queued a message for it", ev and ev["tg"] == "pending")

    # the same tracking number again, on a new invoice
    inv3 = B.create_invoice(session_for(make_user("demo", 10)), {"plan": "monthly", "method": "card"})
    u3 = inv3_user = B.db().execute("SELECT user_id FROM bl_invoice WHERE id=?", (inv3["id"],)).fetchone()["user_id"]
    s3 = session_for(u3)
    B.upload_receipt(s3, inv3["id"], b"\xff\xd8\xff\xe1" + os.urandom(5000))
    r3 = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (inv3["id"],)).fetchone()["id"]
    dup = dict(good, amount=str(inv3["pay_toman"]), amount_unit="toman")
    v3 = B.record_receipt_verdict(r3, dup)
    check("a tracking number seen before is a hard reject", v3["outcome"] == "rejected"
          and any("پیگیری" in x for x in v3["hard"]), v3)
    check("…and the invoice is open again for a real receipt",
          B.invoice_view(s3, inv3["id"])["status"] == "open")
    check("the same FILE twice is refused without a model",
          B.upload_receipt(s3, inv3["id"], jpeg)["receipts"][0]["status"] == "rejected")
    B.upload_receipt(s3, inv3["id"], b"\x89PNG\r\n\x1a\n" + os.urandom(6000))
    r3b = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=? AND status='pending_ai'",
                         (inv3["id"],)).fetchone()["id"]
    wrong_card = dict(good, tracking_numbers=["998877665544"], amount=str(inv3["pay_toman"]),
                      amount_unit="toman", destination_card="6219-86**-****-1111")
    check("somebody else's card is a hard reject",
          B.record_receipt_verdict(r3b, wrong_card)["outcome"] == "rejected")
    B.upload_receipt(s3, inv3["id"], b"\x89PNG\r\n\x1a\n" + os.urandom(6100))
    r3c = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=? AND status='pending_ai'",
                         (inv3["id"],)).fetchone()["id"]
    old = dict(good, tracking_numbers=["111122223333"], amount=str(inv3["pay_toman"] - 70000),
               amount_unit="toman",
               date_jalali=B.jalali_text((TODAY - timedelta(days=3)).isoformat())
               .translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")))
    check("a receipt dated before the invoice is a hard reject",
          B.record_receipt_verdict(r3c, old)["outcome"] == "rejected")
    B.upload_receipt(s3, inv3["id"], b"\x89PNG\r\n\x1a\n" + os.urandom(6200))
    r3d = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=? AND status='pending_ai'",
                         (inv3["id"],)).fetchone()["id"]
    more = dict(good, tracking_numbers=["444455556666"], amount=str(inv3["pay_toman"] + 50000),
                amount_unit="toman", tamper_signs=[{"field": "مبلغ", "sign": "رقم مبلغ با فونت دیگری است",
                                                    "strength": "strong"}])
    pre = B.judge_receipt(r3d, more)
    check("a STRONG editing sign asks for the forensic look", pre["needs_forensic"], pre)
    vq = B.record_receipt_verdict(r3d, more, forensic={
        "verdict": "edited", "evidence": [{"field": "مبلغ", "what": "رقم سوم مبلغ پررنگ‌تر است"}],
        "summary": "مبلغ دستکاری شده"})
    check("…and the forensic look finding an edit → Mohsen's queue, flagged",
          vq["outcome"] == "queued" and any("جعل" in x for x in vq["soft"]), vq)
    check("…the shop is not activated yet", B.invoice_view(s3, inv3["id"])["status"] == "reviewing")
    check("credit for the extra cannot be booked before approval",
          raises(lambda: B.decide_receipt(r3d, "credit"), "اول رسید"))
    B.decide_receipt(r3d, "approve", "test")
    check("Mohsen approves → paid", B.invoice_view(s3, inv3["id"])["status"] == "paid"
          and gold_shop.user_row(u3)["plan"] == "pro")
    check("card overpay is NOT credited by itself", B.credit_available(u3) == 0)
    B.decide_receipt(r3d, "credit", "test")
    check("…only by Mohsen's button: +50,000 toman", B.credit_available(u3) == 50000,
          B.credit_available(u3))
    check("and only once", raises(lambda: B.decide_receipt(r3d, "credit"), "قبلاً"))
    before = left(u3)
    B.decide_receipt(r3d, "revoke", "test")
    check("revoke takes the plan back to the demo it was",
          gold_shop.user_row(u3)["plan"] == "demo", (gold_shop.user_row(u3)["plan"], before))
    check("first revoke does not close card-to-card", not B._user_flags(u3)["card_blocked"])
    inv4 = B.create_invoice(s3, {"plan": "monthly", "method": "card"})
    check("five receipts a day is the ceiling",
          raises(lambda: B.upload_receipt(s3, inv4["id"], b"\xff\xd8\xff\xdb" + os.urandom(7000)),
                 "امروز"))
    with B._tx() as c:
        c.execute("UPDATE bl_receipt SET day='2000-01-01' WHERE user_id=?", (u3,))
    B.upload_receipt(s3, inv4["id"], b"\xff\xd8\xff\xdb" + os.urandom(7000))
    r4 = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (inv4["id"],)).fetchone()["id"]
    B.record_receipt_verdict(r4, dict(good, tracking_numbers=["777788889999"],
                                      amount=str(inv4["pay_toman"]), amount_unit="toman"))
    B.decide_receipt(r4, "revoke", "test")
    check("the second revoke closes card-to-card for that shop", B._user_flags(u3)["card_blocked"])
    check("…and a new card invoice is refused",
          raises(lambda: B.create_invoice(s3, {"plan": "monthly", "method": "card"}), "بسته"))

    # AI unavailable → retry → Mohsen's queue after 15 minutes
    q = make_user("demo", 10)
    sq = session_for(q)
    iq = B.create_invoice(sq, {"plan": "monthly", "method": "card"})
    B.upload_receipt(sq, iq["id"], b"\xff\xd8\xff\xee" + os.urandom(3000))
    rq = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (iq["id"],)).fetchone()["id"]
    check("a busy model is retried, not queued at once", B.receipt_ai_failed(rq, "busy") is False)
    with B._tx() as c:
        c.execute("UPDATE bl_receipt SET created_ts=? WHERE id=?", (time.time() - 16 * 60, rq))
    check("after 15 minutes it goes to Mohsen", B.receipt_ai_failed(rq, "busy") is True
          and B.db().execute("SELECT status FROM bl_receipt WHERE id=?", (rq,)).fetchone()[0] == "queued")

    # ── what the BUYER is told: the outcome, never the road ─────────────
    # 2026-09-13, Mohsen's own test: «RuntimeError: model returned no reading»
    # and «کارت مقصد این رسید، کارت عیار نیست.؛ تاریخ…» reached the buyer, and
    # «رسید به بررسی مدیر رفت» told them a person was looking.
    with B._tx() as c:
        c.execute("UPDATE bl_receipt SET reason='RuntimeError: model returned no reading' WHERE id=?", (rq,))
    seen_q = B.invoice_view(sq, iq["id"])
    check("a receipt waiting for Mohsen reads «در حال بررسی» to the buyer, with no reason",
          seen_q["receipts"][0]["status"] == "reviewing"
          and seen_q["receipts"][0]["status_fa"] == "در حال بررسی"
          and "reason" not in seen_q["receipts"][0], seen_q["receipts"])
    seen_3 = B.invoice_view(s3, inv3["id"])
    blob = json.dumps(seen_3, ensure_ascii=False)
    check("rejected receipts read «رسید شما تأیید نشد» and carry none of the findings",
          all(r["status"] in ("reviewing", "approved", "rejected", "revoked") for r in seen_3["receipts"])
          and any(r["status_fa"] == "رسید شما تأیید نشد" for r in seen_3["receipts"])
          and "کارت مقصد" not in blob and "پیگیری" not in blob and "مدیر" not in blob, blob[:300])
    said = []
    for who in (u3, q):
        said += [(n["title"] or "") + " " + (n["body"] or "") for n in gold_shop.get_notifications(who)]
    check("no notice to a buyer names the admin, a model, an error or a finding",
          not any(w in t for t in said for w in ("مدیر", "Error", "کارت مقصد", "تاریخ این رسید",
                                                 "بررسی دستی", "هوش مصنوعی")), said)
    check("a rejection notice is just «رسید شما تأیید نشد»",
          any(t.strip() == "رسید شما تأیید نشد" for t in said), said)
    check("an activation notice is «تبریک! 🥳 عیار پرو شما فعال شد» + «عیار در دست شماست…تا <date>»",
          any(t.startswith("تبریک! 🥳 عیار پرو شما فعال شد عیار در دست شماست") and " تا ۱۴" in t
              for t in said), said)
    check("an open invoice is announced as «شما یک پرداخت معلق دارید!»",
          any(t.endswith("شما یک پرداخت معلق دارید!") for t in said), said)
    check("uploading a receipt or its going to the queue sends the buyer nothing",
          not any("رسیدت رسید" in t or "به بررسی" in t for t in said), said)

    # a bank app's «confirm transfer» screen is not a receipt
    pv = make_user("demo", 10)
    spv = session_for(pv)
    ipv = B.create_invoice(spv, {"plan": "monthly", "method": "card"})
    B.upload_receipt(spv, ipv["id"], b"\xff\xd8\xff\xe2" + os.urandom(3300))
    rpv = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (ipv["id"],)).fetchone()["id"]
    vpv = B.record_receipt_verdict(rpv, dict(good, transaction_success=None,
                                              tracking_numbers=["555566667777"],
                                              amount=str(ipv["pay_toman"]), amount_unit="toman"))
    check("a receipt that never says the transfer succeeded waits for Mohsen",
          vpv["outcome"] == "queued" and any("موفق" in x for x in vpv["soft"]), vpv)

    # An IBAN order can be accepted by the bank before PAYA/SATNA settles it.
    # Exact destination, rial amount and unique tracking make it a real
    # candidate, but pending settlement must wait for Mohsen instead of being
    # auto-approved or rejected.
    ui = make_user("demo", 10)
    si = session_for(ui)
    ii = B.create_invoice(si, {"plan": "monthly", "method": "card"})
    B.upload_receipt(si, ii["id"], b"\xff\xd8\xff\xe3" + os.urandom(3400))
    ri = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (ii["id"],)).fetchone()["id"]
    iban_pending = dict(good, transfer_type="iban", settlement_status="pending",
                        transaction_success=None, destination_card="",
                        destination_iban="IR27 0560 6118 2800 5118 6706 01",
                        tracking_numbers=["884422661199"], amount=str(ii["pay_toman"] * 10),
                        amount_unit="rial")
    vi = B.record_receipt_verdict(ri, iban_pending, "test-model")
    # Mohsen, 2026-09-23: «کاربر نباید منتظر تأخیر باشه» — an IBAN order the
    # bank accepted is a payment; the bank's settlement delay is not the
    # customer's to wait on.
    check("a tracked IBAN transfer pending settlement is APPROVED, with a note for Mohsen",
          vi["outcome"] == "auto_approved" and vi["iban_match"] is True
          and any("تأخیر" in x for x in vi["notes"]), vi)
    check("…and the shop is Pro at once", B.invoice_view(si, ii["id"])["status"] == "paid")

    # ── credit purchases ────────────────────────────────────────────────
    c1 = make_user("demo", 3)
    sc = session_for(c1)
    with B._tx() as c:
        B.add_credit(c, c1, 1_300_000, "manual", note="test")
    check("credit covering the price must use «فعال‌سازی با اعتبار»",
          raises(lambda: B.create_invoice(sc, {"plan": "monthly", "method": "card"}), "اعتبار تو کل"))
    paid = B.activate_with_credit(sc, {"plan": "monthly"})
    check("activation with credit: paid, 3 + 30 days, 100,000 left",
          paid["status"] == "paid" and left(c1) == 33 and B.credit_available(c1) == 100000,
          (paid["status"], left(c1), B.credit_available(c1)))
    ci = B.create_invoice(sc, {"plan": "yearly", "method": "card"})
    check("partial credit is taken off the card amount",
          ci["credit_used"] == 100000 and ci["due_toman"] == 11_900_000
          and ci["pay_toman"] < 11_900_000, ci)
    check("credit promised to an open invoice is not spendable twice", B.credit_available(c1) == 0)
    B.cancel_invoice(sc, ci["id"])
    check("cancelling gives the promise back", B.credit_available(c1) == 100000)

    # ── crypto: stablecoin happy path with overpay ──────────────────────
    k = make_user("pro", 25)
    sk = session_for(k)
    ck = B.create_invoice(sk, {"plan": "monthly", "method": "crypto", "asset": "usdt_bep20"})
    check("a crypto invoice waits for an address", ck["status"] == "creating")
    B.quote_invoice(ck["id"], "0xabc", 77, 150000, 1)
    v = B.invoice_view(sk, ck["id"])
    check("1,200,000 toman at 150,000 = 8.00 USDT, 30 minutes",
          v["amount"] == "8" and v["usd"] == "8" and abs(v["seconds_left"] - 1800) < 5, v)
    t0 = time.time()
    B.crypto_observe(ck["id"], {"bsc:usdt": e18(5)}, {}, BSC_META, {}, 150000, t0 + 30)
    check("money at the tip is not money yet", B.invoice_view(sk, ck["id"])["status"] == "open")
    tip = B.invoice_view(sk, ck["id"])
    check("5 of 8 seen: arriving, but not ALL of it (the clock still runs for the rest)",
          tip["pending"] is True and tip["pending_full"] is False, tip)
    B.crypto_observe(ck["id"], {"bsc:usdt": e18(5), "bsc:usdc": e18(4)},
                     {"bsc:usdt": e18(5), "bsc:usdc": e18(4)}, BSC_META, {}, 160000, t0 + 60)
    v = B.invoice_view(sk, ck["id"])
    check("USDT + USDC on the same address pay together (5 + 4 ≥ 8)",
          v["status"] == "paid" and left(k) == 55, (v["status"], left(k)))
    check("the extra dollar is credit at the LOCKED rate (1 × 150,000)",
          B.credit_available(k) == 150000, B.credit_available(k))
    B.crypto_observe(ck["id"], {"bsc:usdt": e18(5), "bsc:usdc": e18(4)},
                     {"bsc:usdt": e18(5), "bsc:usdc": e18(4)}, BSC_META, {}, 160000, t0 + 90)
    check("the same scan twice credits nothing twice", B.credit_available(k) == 150000)
    B.crypto_observe(ck["id"], {"bsc:usdt": e18(5), "bsc:usdc": e18(4), "bsc:native": e18("0.01")},
                     {"bsc:usdt": e18(5), "bsc:usdc": e18(4), "bsc:native": e18("0.01")},
                     BSC_META, {"BNB": 600}, 160000, t0 + 120)
    check("BNB on the address is credit at today's price (0.01 × 600 × 160,000)",
          B.credit_available(k) == 150000 + 960000, B.credit_available(k))
    check("…and Mohsen hears about it",
          B.db().execute("SELECT COUNT(*) FROM bl_event WHERE kind='wrong_asset'").fetchone()[0] == 1)

    # ── crypto: native coin, short, expiry → partial credit ─────────────
    m = make_user("demo", 5)
    sm = session_for(m)
    cm = B.create_invoice(sm, {"plan": "monthly", "method": "crypto", "asset": "ltc"})
    B.quote_invoice(cm["id"], "ltc1qtest", 78, 150000, 80)
    vm = B.invoice_view(sm, cm["id"])
    check("8 USD at 80 USD/LTC = 0.1 LTC, rounded up to 5 decimals", vm["amount"] == "0.1", vm)
    meta = {"litecoin:native": {"symbol": "LTC", "decimals": 8}}
    exp = B.db().execute("SELECT expires_ts FROM bl_invoice WHERE id=?", (cm["id"],)).fetchone()[0]
    B.crypto_observe(cm["id"], {"litecoin:native": 6_000_000}, {"litecoin:native": 6_000_000},
                     meta, {"LTC": 70}, 150000, exp - 100)
    vm = B.invoice_view(sm, cm["id"])
    check("0.06 of 0.1 LTC: still open, 0.04 left", vm["status"] == "open"
          and vm["remaining"] == "0.04", vm)
    check("…and the buyer reads «در انتظار باقی مبلغ», flagged partial, with a 30-minute window",
          vm["partial"] is True and vm["status_fa"] == "در انتظار باقی مبلغ"
          and vm["window_seconds"] == 1800, vm)
    B.crypto_observe(cm["id"], {"litecoin:native": 6_000_000}, {"litecoin:native": 6_000_000},
                     meta, {"LTC": 70}, 150000, exp + 200)
    vm = B.invoice_view(sm, cm["id"])
    check("at expiry the 0.06 LTC becomes credit at the locked 80 USD (0.06×80×150,000)",
          vm["status"] == "expired" and B.credit_available(m) == 720000,
          (vm["status"], B.credit_available(m)))
    B.crypto_observe(cm["id"], {"litecoin:native": 11_000_000}, {"litecoin:native": 11_000_000},
                     meta, {"LTC": 90}, 150000, exp + 900)
    check("a late 0.05 LTC is credit at TODAY's price (0.05×90×150,000 = 675,000) …",
          B.db().execute("SELECT amount FROM bl_credit WHERE user_id=? AND kind='late'",
                         (m,)).fetchone()[0] == 675000)
    check("… and 720,000 + 675,000 ≥ 1,200,000 buys the monthly plan automatically",
          gold_shop.user_row(m)["plan"] == "pro" and left(m) == 35
          and B.credit_available(m) == 195000, (gold_shop.user_row(m)["plan"], left(m),
                                                B.credit_available(m)))

    # ── crypto: seen inside the window, confirmed after it ──────────────
    g = make_user("demo", 1)
    sg = session_for(g)
    cg = B.create_invoice(sg, {"plan": "monthly", "method": "crypto", "asset": "usdc_bep20"})
    B.quote_invoice(cg["id"], "0xdef", 79, 150000, 1)
    exp = B.db().execute("SELECT expires_ts FROM bl_invoice WHERE id=?", (cg["id"],)).fetchone()[0]
    B.crypto_observe(cg["id"], {"bsc:usdc": e18(8)}, {}, BSC_META, {}, 150000, exp - 5)
    seen_view = B.invoice_view(sg, cg["id"])
    check("all 8 seen at the tip: «واریز شما را دریافت کردیم» territory (pending_full)",
          seen_view["pending_full"] is True)
    check("a paid-but-unconfirmed invoice reads «در حال بررسی نهایی», never «در انتظار پرداخت»",
          seen_view["status_fa"] == "در حال بررسی نهایی", seen_view["status_fa"])
    B.crypto_observe(cg["id"], {"bsc:usdc": e18(8)}, {}, BSC_META, {}, 150000, exp + 300)
    check("seen before the deadline, unconfirmed after it → confirming",
          B.invoice_view(sg, cg["id"])["status"] == "confirming")
    check("money seen on the chain sends the buyer no «واریزت دیده شد» notice",
          not any("دیده شد" in (n["title"] or "") + (n["body"] or "")
                  for n in gold_shop.get_notifications(g)))
    check("…and the invoice notice is the pending one, with no amount or 30-minute line",
          any(n["body"] == "شما یک پرداخت معلق دارید!" for n in gold_shop.get_notifications(g)))
    B.crypto_observe(cg["id"], {"bsc:usdc": e18(8)}, {"bsc:usdc": e18(8)}, BSC_META, {}, 300000,
                     exp + 900)
    check("…and when it confirms it pays at the locked quote, whatever the rate did",
          B.invoice_view(sg, cg["id"])["status"] == "paid" and B.credit_available(g) == 0)

    # ── idempotency and crash recovery ──────────────────────────────────
    h = make_user("pro", 10)
    sh = session_for(h)
    with B._tx() as c:
        B.add_credit(c, h, 1_200_000, "manual")
    now = time.time()
    with B._tx() as c:
        cur = c.execute(
            "INSERT INTO bl_invoice(user_id,plan,method,status,price_toman,credit_used,due_toman,"
            "day,created_at,created_ts,updated_at,applied_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (h, "monthly", "credit", "applying", 1200000, 1200000, 0, TODAY.isoformat(),
             gold_shop.now_iso(), now, "2000-01-01T00:00:00+00:00",
             json.dumps({"expect": {"prev_plan": "pro", "prev_until": until_of(h)}})))
        crash = cur.lastrowid
    check("recovery finishes a purchase a crash left behind", B.recover_applying() == 1
          and left(h) == 40 and B.credit_available(h) == 0, (left(h), B.credit_available(h)))
    check("…and running it again does nothing", B.recover_applying() == 0 and left(h) == 40)
    check("apply_payment on a paid invoice is a no-op",
          B.apply_payment(crash) == "paid" and left(h) == 40)
    fresh = B.db().execute("SELECT COUNT(*) FROM bl_invoice WHERE status='applying'").fetchone()[0]
    check("nothing is left half-applied", fresh == 0)

    # ── lifetime paid twice → held for Mohsen ───────────────────────────
    L = make_user("demo", 10)
    sl = session_for(L)
    B.set_prices({"lifetime": "50000000"})
    c_l = B.create_invoice(sl, {"plan": "lifetime", "method": "crypto", "asset": "usdt_bep20"})
    c_l2 = B.create_invoice(sl, {"plan": "lifetime", "method": "crypto", "asset": "usdt_bep20"})
    B.quote_invoice(c_l["id"], "0x111", 90, 500000, 1)
    B.quote_invoice(c_l2["id"], "0x222", 91, 500000, 1)
    for inv_id in (c_l["id"], c_l2["id"]):
        B.crypto_observe(inv_id, {"bsc:usdt": e18(100)}, {"bsc:usdt": e18(100)}, BSC_META, {},
                         500000, time.time())
    check("the first lifetime payment makes the shop lifetime",
          gold_shop.plan_state(gold_shop.user_row(L))["forever"])
    check("the second is held for Mohsen, not lost and not credited",
          B.invoice_view(sl, c_l2["id"])["status"] == "held" and B.credit_available(L) == 0
          and B.db().execute("SELECT COUNT(*) FROM bl_event WHERE kind='lifetime_extra'").fetchone()[0] == 1)

    # ── expiry reminders wait for publication ───────────────────────────
    R = make_user("pro", 3)
    from datetime import datetime
    noon = datetime.now(gold_shop.TEHRAN_TZ).replace(hour=12)
    # The real control plane is not this test's to read: pro_badge is public
    # on the server since 2026-09-13, which silently sent the reminder here.
    os.environ["AYAR_MIGRATION_GATE"] = "closed"
    try:
        quiet = B.expiry_reminders(noon)
    finally:
        os.environ.pop("AYAR_MIGRATION_GATE", None)
    check("reminders do nothing while pro_badge is unpublished", quiet == 0)
    os.environ["AYAR_MIGRATION_GATE"] = "open"
    try:
        sent = B.expiry_reminders(noon)
        again = B.expiry_reminders(noon)
        night = B.expiry_reminders(noon.replace(hour=23))
    finally:
        os.environ.pop("AYAR_MIGRATION_GATE", None)
    got = gold_shop.get_notifications(R)
    check("published: «۳ روز مانده» once, never twice, never at night",
          sent >= 1 and again == 0 and night == 0
          and any("رو به پایان" in n["title"] for n in got), (sent, again, night))
    check("billing notices carry their audience for the app's button",
          any((n.get("audience") or "").startswith("billing") for n in gold_shop.get_notifications(k)))
    admin_list = gold_shop.admin_notifications({"admin": True, "owner": 0})
    check("…and never appear in the admin's list of sent announcements",
          not any((n.get("audience") or "").startswith("billing") for n in admin_list))

    # ── «آفر ویژه» ──────────────────────────────────────────────────────
    B.set_prices({"monthly": "1200000", "yearly": "12000000", "lifetime": "50000000"})
    later = TODAY + timedelta(days=2)

    def offer(**kw):
        o = {"on": True, "price": "9,000,000", "end_date": later.isoformat(), "end_time": "23:30",
             "timer": True, "title": "جشنوارهٔ پاییز"}
        o.update(kw)
        return o

    base = {"monthly": "1200000", "yearly": "12000000", "lifetime": "50000000"}
    check("an offer at or above the price is refused",
          raises(lambda: B.set_prices(dict(base, offers={"yearly": offer(price="12000000")})), "کمتر از قیمت اصلی"))
    check("an offer that already ended is refused",
          raises(lambda: B.set_prices(dict(base, offers={"yearly": offer(end_date=(TODAY - timedelta(days=1)).isoformat())})), "گذشته"))
    check("an offer with no end is refused",
          raises(lambda: B.set_prices(dict(base, offers={"yearly": offer(end_date="", end_time="")})), "پایان"))
    check("an offer longer than a year is refused",
          raises(lambda: B.set_prices(dict(base, offers={"yearly": offer(end_date=(TODAY + timedelta(days=400)).isoformat())})), "یک سال"))
    check("an offer on a plan with no price is refused, and nothing is saved",
          raises(lambda: B.set_prices({"lifetime": "", "offers": {"lifetime": offer()}}), "قیمت اصلی")
          and B.prices()["lifetime"] == 50000000 and not B.offers_raw())
    B.set_prices(dict(base, offers={"yearly": offer(), "monthly": offer(on=False, price="900000")}))
    ob = make_user("demo", 12)
    so = session_for(ob)
    cs = B.client_state(so)
    check("the buyer's yearly price IS the offer, with what it was and by how much",
          cs["prices"]["yearly"] == 9000000 and cs["offers"]["yearly"]["was"] == 12000000
          and cs["offers"]["yearly"]["pct"] == 25 and cs["offers"]["yearly"]["save"] == 3000000
          and cs["offers"]["yearly"]["title"] == "جشنوارهٔ پاییز" and cs["offers"]["yearly"]["timer"], cs["offers"])
    check("an offer switched off is not an offer, but keeps its fields",
          "monthly" not in cs["offers"] and cs["prices"]["monthly"] == 1200000
          and B.offers_raw()["monthly"]["price"] == 900000)
    end_ts = cs["offers"]["yearly"]["ends_ts"]
    check("the end is that Tehran minute",
          abs(end_ts - B.datetime(later.year, later.month, later.day, 23, 30, tzinfo=B.TEHRAN_TZ).timestamp()) < 1)
    os.environ["AYAR_PREVIEW_HOLD"] = "pro_hub"
    try:
        held = B.client_state(so)
    finally:
        os.environ.pop("AYAR_PREVIEW_HOLD", None)
    check("a build without «pro_hub» neither shows nor charges the offer",
          held["prices"]["yearly"] == 12000000 and held["offers"] == {})
    oinv = B.create_invoice(so, {"plan": "yearly", "method": "card"})
    check("an invoice made during the offer is priced at the offer and says so",
          oinv["price_toman"] == 9000000 and oinv["offer"]["was"] == 12000000 and oinv["offer"]["pct"] == 25,
          (oinv["price_toman"], oinv.get("offer")))
    B.set_prices(dict(base))
    check("saving the prices alone leaves the offers as they were",
          B.offers_raw()["yearly"]["on"] and B.client_state(so)["prices"]["yearly"] == 9000000)
    draft = B.offer_broadcast_draft()
    check("the announcement writes itself: «🔥 جشنوارهٔ پاییز» / «پلن سالانه با ۲۵٪ تخفیف؛ فقط تا …»",
          draft["title"] == "🔥 جشنوارهٔ پاییز" and draft["body"].startswith("پلن سالانه با ۲۵٪ تخفیف؛ فقط تا ")
          and "ساعت ۲۳:۳۰" in draft["body"], draft)
    lifer = make_user("pro", 10)
    gold_shop.extend_plan_for_purchase(lifer, "lifetime")
    everyone = B.offer_recipients()
    check("it goes to every open account but the lifetime ones",
          ob in everyone and buyer in everyone and lifer not in everyone and draft["count"] == len(B.offer_recipients()) - 0,
          (len(everyone),))
    check("a stale page cannot send it", raises(lambda: B.offer_broadcast({"run": "nope"}), "عوض شده"))
    sent = B.offer_broadcast({"run": draft["run"], "title": "🔥 آفر!", "body": "متن ویرایش‌شده"})
    notes = [n for n in gold_shop.get_notifications(ob) if n["audience"] == "billing:offer"]
    check("sent once: one notice, the edited words, the offer's audience",
          sent["count"] == len(everyone) and len(notes) == 1 and notes[0]["title"] == "🔥 آفر!"
          and notes[0]["body"] == "متن ویرایش‌شده" and not [n for n in gold_shop.get_notifications(lifer) if n["audience"] == "billing:offer"])
    check("…and never twice for the same offer",
          raises(lambda: B.offer_broadcast({"run": draft["run"]}), "قبلاً") and B.offer_broadcast_draft()["sent"])
    B.set_prices(dict(base, offers={"yearly": offer(timer=False, end_time="22:00")}))
    again = B.offer_broadcast_draft()
    check("a new end is a new run: it may be announced again, and «فرصت محدود» with no countdown",
          not again["sent"] and again["run"] != draft["run"] and again["body"].endswith("فرصت محدود"), again)
    B.set_prices({"yearly": "8000000"})
    check("a price lowered under the offer silently retires the offer",
          B.offers_admin()["yearly"]["status"] == "invalid" and B.client_state(so)["prices"]["yearly"] == 8000000
          and "yearly" not in B.client_state(so)["offers"])
    B.set_prices(dict(base))
    raw = B.offers_raw()
    raw["yearly"]["ends_ts"] = time.time() - 1
    B.meta_put(B.OFFERS_KEY, raw)
    check("an ended offer: the price is the price again",
          B.client_state(so)["prices"]["yearly"] == 12000000 and B.offers_admin()["yearly"]["status"] == "ended"
          and B.offer_broadcast_draft() is None)
    kept = B.invoice_view(so, oinv["id"])
    check("…and the invoice made during it keeps the offer price and its «با آفر»",
          kept["price_toman"] == 9000000 and kept["offer"]["pct"] == 25)
    check("the admin view carries the offers", B.admin_state()["offers"]["yearly"]["status"] == "ended")
    B.cancel_invoice(so, oinv["id"])
    B.meta_put(B.OFFERS_KEY, {})

    # ── sweep ───────────────────────────────────────────────────────────
    w = make_user("demo", 10)
    sw = session_for(w)
    cw_inv = B.create_invoice(sw, {"plan": "monthly", "method": "card"})
    with B._tx() as c:
        c.execute("UPDATE bl_invoice SET expires_ts=? WHERE id=?", (time.time() - 5, cw_inv["id"]))
    B.sweep()
    check("an unpaid card invoice expires after its day",
          B.invoice_view(sw, cw_inv["id"])["status"] == "expired")
    stuck = B.create_invoice(sw, {"plan": "monthly", "method": "crypto", "asset": "trx"})
    with B._tx() as c:
        c.execute("UPDATE bl_invoice SET created_ts=? WHERE id=?", (time.time() - 600, stuck["id"]))
    check("the buyer is told before any sweep has run",
          B.invoice_view(sw, stuck["id"])["status"] == "failed")
    B.sweep()
    check("a crypto invoice nobody gave an address fails with a sentence",
          B.invoice_view(sw, stuck["id"])["status"] == "failed"
          and "کارت و شبا" in B.invoice_view(sw, stuck["id"])["error"])
    check("the admin view builds", isinstance(B.admin_state()["invoices"], list))

    print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
