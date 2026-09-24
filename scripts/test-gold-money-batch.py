#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression: multi-row money receipt/payment/transfer is atomic and idempotent."""
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not cond else ""))


def fresh():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-money-batch-")
    sys.modules.pop("gold_shop", None)
    import gold_shop as g
    return g


def balance(g, cid):
    return next(c for c in g.customer_balances(0) if c["id"] == cid)


def bank_balance(g, bid):
    return next(b for b in g.bank_balances(0) if b["id"] == bid)["balance"]


def rows(g):
    return list(g.db().execute("SELECT * FROM gs_txn WHERE owner=0 ORDER BY id"))


def expect_error(g, fn, *args):
    try:
        fn(*args)
    except g.GoldError as exc:
        return str(exc)
    return ""


def setup(g):
    ali = g.save_customer(0, {"name": "علی"})
    maryam = g.save_customer(0, {"name": "مریم"})
    bank1 = g.save_bank(0, {"name": "بانک یک", "kind": "bank"})
    bank2 = g.save_bank(0, {"name": "بانک دو", "kind": "bank"})
    return ali, maryam, bank1, bank2


def test_multi_receipt_and_payment():
    print("\n── دریافت و پرداخت چندردیفی ─────────────────────────────")
    g = fresh()
    ali, _, bank1, bank2 = setup(g)
    received = g.add_money_batch(0, {
        "kind": "money_in", "customer_id": ali, "day": g.today(),
        "note": "سه واریزی", "batch_ref": "receipt-one",
        "entries": [
            {"amount": 100_000, "bank_id": bank1},
            {"amount": 250_000, "bank_id": bank2},
            {"amount": 50_000, "bank_id": bank1},
        ],
    })
    check("سه دریافت، سه سند مستقل می‌سازد", len(received["ids"]) == 3,
          received)
    check("ماندهٔ مشتری جمع هر سه دریافت است",
          balance(g, ali)["money"] == -400_000, balance(g, ali))
    check("هر حساب فقط سهم خودش را می‌گیرد",
          bank_balance(g, bank1) == 150_000 and bank_balance(g, bank2) == 250_000,
          (bank_balance(g, bank1), bank_balance(g, bank2)))

    paid = g.add_money_batch(0, {
        "kind": "money_out", "customer_id": ali, "day": g.today(),
        "batch_ref": "payment-one",
        "entries": [
            {"amount": 70_000, "bank_id": bank1},
            {"amount": 30_000, "bank_id": bank2},
        ],
    })
    check("دو پرداخت، دو سند مستقل می‌سازد", len(paid["ids"]) == 2, paid)
    check("پرداخت‌ها ماندهٔ مشتری را با علامت قدیمی اصلاح می‌کنند",
          balance(g, ali)["money"] == -300_000, balance(g, ali))
    check("پرداخت از ماندهٔ هر حساب خودش کم می‌شود",
          bank_balance(g, bank1) == 80_000 and bank_balance(g, bank2) == 220_000,
          (bank_balance(g, bank1), bank_balance(g, bank2)))


def test_multi_transfer():
    print("\n── حوالهٔ چندردیفی ─────────────────────────────────────")
    g = fresh()
    ali, maryam, _, _ = setup(g)
    out = g.transfer_batch(0, {
        "from": {"kind": "cust", "id": ali},
        "to": {"kind": "cust", "id": maryam},
        "day": g.today(), "note": "سه حواله", "batch_ref": "transfer-one",
        "entries": [{"amount": 20_000}, {"amount": 35_000}, {"amount": 45_000}],
    })
    check("هر حواله همان دو نیمهٔ معتبر قدیمی را می‌سازد",
          len(out["ids"]) == 6 and len(out["links"]) == 3, out)
    check("جمع حواله روی هر دو مشتری و با علامت مخالف می‌نشیند",
          balance(g, ali)["money"] == -100_000
          and balance(g, maryam)["money"] == 100_000,
          (balance(g, ali), balance(g, maryam)))


def test_legacy_single_still_works():
    print("\n── ثبت تک‌مرحله‌ای قدیمی ───────────────────────────────")
    g = fresh()
    ali, maryam, bank1, _ = setup(g)
    tid = g.add_txn(0, {"kind": "money_in", "customer_id": ali,
                        "bank_id": bank1, "total": 90_000})
    transfer = g.transfer(0, {"from": {"kind": "cust", "id": ali},
                              "to": {"kind": "cust", "id": maryam},
                              "amount": 10_000})
    check("add_txn قدیمی یک سند می‌سازد", isinstance(tid, int) and tid > 0, tid)
    check("transfer قدیمی همچنان یک جفت می‌سازد", len(transfer["ids"]) == 2,
          transfer)


def test_atomic_invalid_row():
    print("\n── خطای یک ردیف، rollback همهٔ گروه ────────────────────")
    g = fresh()
    ali, maryam, bank1, _ = setup(g)
    before = len(rows(g))
    error = expect_error(g, g.add_money_batch, 0, {
        "kind": "money_in", "customer_id": ali, "batch_ref": "bad-receipt",
        "entries": [
            {"amount": 100_000, "bank_id": bank1},
            {"amount": 25_000, "bank_id": 999999},
        ],
    })
    check("حساب نامعتبر رد می‌شود", "حساب" in error or "پیدا" in error, error)
    check("از گروه دریافت هیچ سندی باقی نمی‌ماند", len(rows(g)) == before,
          len(rows(g)))

    error = expect_error(g, g.add_money_batch, 0, {
        "kind": "money_out", "customer_id": ali, "batch_ref": "zero-payment",
        "entries": [{"amount": 10_000, "bank_id": bank1},
                    {"amount": "", "bank_id": bank1}],
    })
    check("مبلغ خالی/صفر در دریافت و پرداخت رد می‌شود", bool(error), error)
    check("رد مبلغ خالی هم هیچ پرداخت نیمه‌کاره نمی‌گذارد",
          len(rows(g)) == before, len(rows(g)))

    error = expect_error(g, g.transfer_batch, 0, {
        "from": {"kind": "cust", "id": ali},
        "to": {"kind": "cust", "id": maryam},
        "batch_ref": "bad-transfer",
        "entries": [{"amount": 15_000}, {"amount": 0}],
    })
    check("مبلغ صفر در حواله رد می‌شود", bool(error), error)
    check("از گروه حواله هم هیچ نیمه‌ای باقی نمی‌ماند", len(rows(g)) == before,
          len(rows(g)))


def test_double_submit_is_idempotent():
    print("\n── لمس دوباره، ثبت دوباره نیست ─────────────────────────")
    g = fresh()
    ali, maryam, bank1, bank2 = setup(g)
    baseline = len(rows(g))
    body = {
        "kind": "money_in", "customer_id": ali, "batch_ref": "same-touch",
        "entries": [{"amount": 11_000, "bank_id": bank1},
                    {"amount": 22_000, "bank_id": bank2}],
    }
    first = g.add_money_batch(0, body)
    second = g.add_money_batch(0, body)
    check("پاسخ retry همان شناسه‌ها را برمی‌گرداند",
          first["ids"] == second["ids"] and second.get("duplicate") is True,
          (first, second))
    check("retry تعداد سندها و مانده را دو برابر نمی‌کند",
          len(rows(g)) == baseline + 2 and balance(g, ali)["money"] == -33_000,
          (len(rows(g)), balance(g, ali)))

    tr = {
        "from": {"kind": "cust", "id": ali},
        "to": {"kind": "cust", "id": maryam},
        "batch_ref": "same-transfer-touch",
        "entries": [{"amount": 7_000}, {"amount": 8_000}],
    }
    first_tr = g.transfer_batch(0, tr)
    second_tr = g.transfer_batch(0, tr)
    check("retry حواله هم همان سه‌تایی‌ها را برمی‌گرداند",
          first_tr["ids"] == second_tr["ids"]
          and first_tr["links"] == second_tr["links"]
          and second_tr.get("duplicate") is True, (first_tr, second_tr))
    check("دو بار لمس حواله فقط چهار نیمه ساخته است", len(rows(g)) == baseline + 6,
          len(rows(g)))


def test_ui_contract():
    print("\n── قرارداد رابط کاربری ─────────────────────────────────")
    page = (pathlib.Path(__file__).resolve().parent.parent / "public/gold.html").read_text()
    check("دریافت و پرداخت متن متناسب برای افزودن ردیف دارند",
          "واریزی دیگر" in page and "پرداخت دیگر" in page)
    check("حواله دکمهٔ افزودن مبلغ دیگر دارد", "حوالهٔ دیگر" in page)
    check("ردیف اضافه حذف‌پذیر و جمع گروه نمایان است",
          "batch-remove" in page and "batchTotalPaint" in page)
    check("فرم گروهی فقط یک درخواست به endpoint اتمیک می‌فرستد",
          "push('txn/batch'" in page and "push('transfer/batch'" in page)


def main():
    test_multi_receipt_and_payment()
    test_multi_transfer()
    test_legacy_single_still_works()
    test_atomic_invalid_row()
    test_double_submit_is_idempotent()
    test_ui_contract()
    print("\nقبول: %d  رد: %d" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
