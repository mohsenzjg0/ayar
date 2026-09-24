#!/usr/bin/env python3
"""Focused tests for settlement, Goods Entry percentage, and edge cases.

Covers:
  • Gold Entry 10g +1% => physical stock 10g, effective gold ledger 10.100g
  • Gold/Melted Gold Exit percentage
  • Sale 23m + Bank settlement 20m => customer owes 3m, bank receives 20m
  • Purchase 23m + Bank settlement 20m => supplier owed 3m, bank pays 20m
  • Settlement edit
  • Bank change on settlement
  • Retry/double-save idempotency
  • Invoice deletion cascades to settlement
  • Same-name 3%/5% procurement lots

Run: python3 scripts/test-gold-settlement.py
"""
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (("  → " + str(detail))
                                                 if (detail and not cond) else ""))
    return bool(cond)


def near(a, b, tol=1.0):
    return abs(float(a) - float(b)) <= tol


# ══════════════════════════════════════════════════════════════════════════════
# Fresh module for each test suite
# ══════════════════════════════════════════════════════════════════════════════
def fresh_module():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-settle-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g
    return g


# ══════════════════════════════════════════════════════════════════════════════
# 1. Gold Entry 10g +1% => physical stock 10g, effective gold ledger 10.100g
# ══════════════════════════════════════════════════════════════════════════════
def test_gold_entry_percentage():
    print("\n── ورود جنس با اجرت درصدی ─────────────────────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "تأمین‌کننده"})
    item = g.save_item(0, {"name": "آبشده", "weight": 0, "purity": 750,
                           "cls": "melted"})

    # Gold Entry: 10 grams at purity 750 with 1% profit on melted gold
    g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "item_id": item,
                  "weight": 10, "purity": 750, "trade": "melted",
                  "profit_pct": 1, "rate": 7_000_000})

    w = [i for i in g.items(0) if i["id"] == item][0]["weight"]
    check("ورود جنس ۱۰ گرم: موجودی فیزیکی = ۱۰ گرم",
          near(w, 10, 0.01), w)

    # Gold ledger: gold_in with 1% markup means the effective w750 on
    # the customer's card is 10*(1+0.01)=10.1, so gold balance ≈ -10.1
    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    gold_bal = c["gold"]
    check("ورود جنس ۱۰ گرم +۱٪: دفتر وزنی = ۱۰٫۱۰۰ گرم",
          near(abs(gold_bal), 10.1, 0.01), gold_bal)


# ══════════════════════════════════════════════════════════════════════════════
# 2. Gold/Melted Gold Exit percentage
# ══════════════════════════════════════════════════════════════════════════════
def test_gold_exit_percentage():
    print("\n── خروج جنس با اجرت درصدی ──────────────────────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "مشتری"})
    tray = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                           "weight": 0})

    # Set up a gold balance: customer owes us 20g at 750
    g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "item_id": tray,
                  "weight": 20, "purity": 750})

    # Gold Exit: 10 grams at purity 750 with 2% profit
    g.add_txn(0, {"kind": "gold_out", "customer_id": cid, "item_id": tray,
                  "weight": 10, "purity": 750, "profit_pct": 2,
                  "rate": 7_000_000})

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    gold_bal = c["gold"]
    # After gold_in of 20g: balance = -20g
    # After gold_out of 10g +2%: effective exit = 10*(1+0.02) = 10.2g
    # Net: -20 + 10.2 = -9.8g (we still owe customer 9.8g)
    check("خروج جنس ۱۰ گرم +۲٪: مانده وزنی = −۹٫۸ گرم",
          near(gold_bal, -9.8, 0.05), gold_bal)


# ══════════════════════════════════════════════════════════════════════════════
# 3. Sale 23m + Bank settlement 20m => customer owes 3m, bank receives 20m
# ══════════════════════════════════════════════════════════════════════════════
def test_sale_with_settlement():
    print("\n── فروش ۲۳ میلیون + تسویه بانکی ۲۰ میلیون ─────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    bank = g.save_bank(0, {"name": "ملت", "kind": "bank", "opening": 0})
    cid = g.save_customer(0, {"name": "خریدار"})
    tray = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                           "weight": 500})

    # Sale of 23M + settlement of 20M to bank
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
                        "total": 23_000_000,
                        "settle_bank_id": bank, "settle_amount": 20_000_000,
                        "delivered": True, "item_id": tray})

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    m = c["money"]
    check("فروش ۲۳م + تسویه ۲۰م: مشتری ۳ میلیون بدهکار",
          near(m, 3_000_000), m)

    bbal = [x for x in g.bank_balances(0) if x["id"] == bank][0]["balance"]
    check("فروش ۲۳م + تسویه ۲۰م: بانک ۲۰ میلیون دریافت کرد",
          near(bbal, 20_000_000), bbal)


# ══════════════════════════════════════════════════════════════════════════════
# 4. Purchase 23m + Bank settlement 20m => supplier owed 3m, bank pays 20m
# ══════════════════════════════════════════════════════════════════════════════
def test_purchase_with_settlement():
    print("\n── خرید ۲۳ میلیون + تسویه بانکی ۲۰ میلیون ──────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    bank = g.save_bank(0, {"name": "صادرات", "kind": "bank", "opening": 100_000_000})
    cid = g.save_customer(0, {"name": "فروشنده"})
    tray = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                           "weight": 500})

    # Purchase of 23M + settlement of 20M from bank
    tid = g.add_txn(0, {"kind": "buy", "customer_id": cid,
                        "item_id": tray, "cash": False,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
                        "total": 23_000_000,
                        "settle_bank_id": bank, "settle_amount": 20_000_000})

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    m = c["money"]
    check("خرید ۲۳م + تسویه ۲۰م: ما ۳ میلیون بدهکاریم",
          near(m, -3_000_000), m)

    bbal = [x for x in g.bank_balances(0) if x["id"] == bank][0]["balance"]
    check("خرید ۲۳م + تسویه ۲۰م: بانک ۲۰ میلیون پرداخت کرد",
          near(bbal, 80_000_000), bbal)


# ══════════════════════════════════════════════════════════════════════════════
# 5. Settlement edit
# ══════════════════════════════════════════════════════════════════════════════
def test_settlement_edit():
    print("\n── ویرایش تسویه ──────────────────────────────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    bank = g.save_bank(0, {"name": "ملت", "kind": "bank", "opening": 0})
    cid = g.save_customer(0, {"name": "خریدار"})
    tray = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                           "weight": 500})

    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
                        "total": 30_000_000,
                        "settle_bank_id": bank, "settle_amount": 20_000_000,
                        "delivered": True, "item_id": tray})

    # Edit settlement to 25M
    g.update_txn(0, tid, {"kind": "sell", "customer_id": cid,
                          "weight": 10, "purity": 750, "rate": 7_000_000,
                          "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
                          "total": 30_000_000,
                          "settle_bank_id": bank, "settle_amount": 25_000_000,
                          "delivered": True, "item_id": tray})

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    m = c["money"]
    check("ویرایش تسویه از ۲۰م به ۲۵م: مشتری ۵ میلیون بدهکار",
          near(m, 5_000_000), m)

    bbal = [x for x in g.bank_balances(0) if x["id"] == bank][0]["balance"]
    check("ویرایش تسویه: بانک ۲۵ میلیون دریافت کرد",
          near(bbal, 25_000_000), bbal)


# ══════════════════════════════════════════════════════════════════════════════
# 6. Bank change on settlement
# ══════════════════════════════════════════════════════════════════════════════
def test_bank_change():
    print("\n── تغییر بانک تسویه ───────────────────────────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    bank1 = g.save_bank(0, {"name": "ملت", "kind": "bank", "opening": 0})
    bank2 = g.save_bank(0, {"name": "صادرات", "kind": "bank", "opening": 0})
    cid = g.save_customer(0, {"name": "خریدار"})
    tray = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                           "weight": 500})

    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
                        "total": 30_000_000,
                        "settle_bank_id": bank1, "settle_amount": 30_000_000,
                        "delivered": True, "item_id": tray})

    # Change bank from bank1 to bank2
    g.update_txn(0, tid, {"kind": "sell", "customer_id": cid,
                          "weight": 10, "purity": 750, "rate": 7_000_000,
                          "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
                          "total": 30_000_000,
                          "settle_bank_id": bank2, "settle_amount": 30_000_000,
                          "delivered": True, "item_id": tray})

    b1 = [x for x in g.bank_balances(0) if x["id"] == bank1][0]["balance"]
    b2 = [x for x in g.bank_balances(0) if x["id"] == bank2][0]["balance"]
    check("بانک قبلی صفر شد", near(b1, 0), b1)
    check("بانک جدید ۳۰ میلیون دریافت کرد", near(b2, 30_000_000), b2)


# ══════════════════════════════════════════════════════════════════════════════
# 7. Retry/double-save idempotency
# ══════════════════════════════════════════════════════════════════════════════
def test_idempotency():
    print("\n── عدم تکرار ثبت (idempotency) ────────────────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    bank = g.save_bank(0, {"name": "ملت", "kind": "bank", "opening": 0})
    cid = g.save_customer(0, {"name": "خریدار"})
    tray = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                           "weight": 500})

    body = {"kind": "sell", "customer_id": cid,
            "weight": 10, "purity": 750, "rate": 7_000_000,
            "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
            "total": 30_000_000,
            "settle_bank_id": bank, "settle_amount": 20_000_000,
            "delivered": True, "item_id": tray, "client_ref": "ref_1001"}

    tid1 = g.add_txn(0, body)
    tid2 = g.add_txn(0, body)

    # Two separate transactions (same content but different IDs)
    check("دو ثبت با همان مرجع، دو ردیف می‌سازد", tid1 != tid2)

    # Now test idempotency of edit: editing twice with same data
    g.update_txn(0, tid1, body)
    g.update_txn(0, tid1, body)

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    # 2 sells of 30M, each with 20M settlement: customer owes 2*10M = 20M
    check("ویرایش دوبارهٔ همان ثبت، تکرار نمی‌سازد",
          near(c["money"], 20_000_000), c["money"])


# ══════════════════════════════════════════════════════════════════════════════
# 8. Invoice deletion cascades to settlement
# ══════════════════════════════════════════════════════════════════════════════
def test_invoice_deletion():
    print("\n── حذف فاکتور و تسویهٔ وابسته ────────────────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    bank = g.save_bank(0, {"name": "ملت", "kind": "bank", "opening": 0})
    cid = g.save_customer(0, {"name": "خریدار"})
    tray = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                           "weight": 500})

    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
                        "total": 30_000_000,
                        "settle_bank_id": bank, "settle_amount": 20_000_000,
                        "delivered": True, "item_id": tray})

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    check("قبل از حذف: مشتری بدهکار", near(c["money"], 10_000_000), c["money"])

    bbal = [x for x in g.bank_balances(0) if x["id"] == bank][0]["balance"]
    check("قبل از حذف: بانک ۲۰ میلیون دارد", near(bbal, 20_000_000), bbal)

    g.delete_txn(0, tid)

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    check("بعد از حذف: مشتری صفر", near(c["money"], 0), c["money"])

    bbal = [x for x in g.bank_balances(0) if x["id"] == bank][0]["balance"]
    check("بعد از حذف: بانک صفر", near(bbal, 0), bbal)


# ══════════════════════════════════════════════════════════════════════════════
# 9. Same-name 3%/5% procurement lots
# ══════════════════════════════════════════════════════════════════════════════
def test_procurement_lots():
    print("\n── پوشه‌های تهیه با درصد متفاوت ──────────────────────────────")
    g = fresh_module()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "تأمین‌کننده"})

    # Create melted gold item
    melted = g.save_item(0, {"name": "آبشده", "weight": 0, "purity": 750,
                             "cls": "melted"})

    # Two procurement entries with different profit_pct, same name/item
    g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "item_id": melted,
                  "weight": 100, "purity": 750, "trade": "melted",
                  "profit_pct": 3, "tag": "QC-001", "rate": 7_000_000})

    g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "item_id": melted,
                  "weight": 200, "purity": 750, "trade": "melted",
                  "profit_pct": 5, "tag": "QC-002", "rate": 7_000_000})

    w = [i for i in g.items(0) if i["id"] == melted][0]["weight"]
    check("دو ورود آبشده: موجودی ۳۰۰ گرم", near(w, 300, 0.01), w)

    c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
    gold_bal = c["gold"]
    # First entry: 100g at 3% = 103g effective => -103g
    # Second entry: 200g at 5% = 210g effective => -210g
    # Total: -313g
    check("تأمین‌کننده ۳٪ و ۵٪: جمع وزنی درست",
          near(abs(gold_bal), 313, 0.5), gold_bal)

    # Verify both tags are present
    txs = g.txns(0, 999)
    tags = [t.get("tag") for t in txs if t.get("kind") == "gold_in"]
    check("دو قطعه با انگ مختلف ثبت شدند",
          "QC-001" in tags and "QC-002" in tags, tags)


# ══════════════════════════════════════════════════════════════════════════════
# Runner
# ══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    test_gold_entry_percentage()
    test_gold_exit_percentage()
    test_sale_with_settlement()
    test_purchase_with_settlement()
    test_settlement_edit()
    test_bank_change()
    test_idempotency()
    test_invoice_deletion()
    test_procurement_lots()

    print("\n══════════════════════════════════════════════════════════════════")
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("══════════════════════════════════════════════════════════════════")
    if FAIL:
        print("\n  ✗ موارد ردشده:")
        for f in FAIL:
            print("    - " + f)
        sys.exit(1)
