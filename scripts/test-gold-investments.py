#!/usr/bin/env python3
"""Regression checks for monthly investment contracts and their bookkeeping."""

import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(("  ✓ " if condition else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not condition else ""))


def near(a, b, tolerance=0.001):
    return abs(float(a) - float(b)) <= tolerance


def fresh():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-invest-")
    os.environ["GOLD_RATE_ONLINE"] = "0"
    sys.modules.pop("gold_shop", None)
    import gold_shop
    return gold_shop


def pay_in_gold():
    print("\n── سودی که ما باید بدهیم ─────────────────────────────────")
    g = fresh()
    g.save_rate(0, {"day": g.today(), "gram18": 10_000_000})
    ali = g.save_customer(0, {"name": "علی", "open_gold": -100})
    iid = g.save_investment(0, {
        "customer_id": ali,
        "principal_unit": "gold",
        "principal_qty": 50,
        "profit_mode": "fixed",
        "profit_value": 1,
        "profit_unit": "gold",
        "next_due_day": g.today(),
    })
    inv = g.investments(0)[0]
    check("قرارداد از ۵۰ گرمِ بدهی ۱۰۰ گرمی ساخته می‌شود",
          inv["direction"] == "pay" and inv["principal_qty"] == 50, inv)
    check("هر دو ستون سود سپرده از ابتدا ساخته می‌شوند",
          {(c["side"], c["name"]) for c in g.cats(0)} == {
              ("expense", "سود سپرده پرداختی"),
              ("income", "سود سپرده دریافتی"),
          })

    refused = False
    try:
        g.save_investment(0, {
            "customer_id": ali, "principal_unit": "gold",
            "principal_qty": 51, "profit_mode": "fixed",
            "profit_value": 1, "profit_unit": "gold",
            "next_due_day": g.today(),
        })
    except g.GoldError:
        refused = True
    check("یک مانده دوبار به قراردادها تخصیص داده نمی‌شود", refused)

    due = inv["next_due_day"]
    result = g.settle_investment(0, {
        "id": iid, "method": "balance", "day": g.today(),
    })
    ali_row = g.customer_balances(0)[0]
    expense = next(c for c in g.cats(0) if c["side"] == "expense")
    check("یک گرم سود به طلب طلایی علی اضافه می‌شود",
          near(ali_row["gold"], -101), ali_row["gold"])
    check("ارزش روز همان سود در هزینه ثبت می‌شود",
          near(expense["month"], 10_000_000, 1), expense)
    check("سررسید بعدی دقیقاً یک ماه شمسی جلو می‌رود",
          result["next_due_day"] == g.add_jalali_month(due), result)
    generated = [t for t in g.txns(0, 20)
                 if t["investment_settlement_id"] == result["id"]]
    check("تسویه در حساب مشتری و هزینه به هم متصل است",
          len(generated) == 2, generated)

    protected = False
    try:
        g.delete_txn(0, generated[0]["id"])
    except g.GoldError:
        protected = True
    check("سند تولیدشده جدا از تسویه حذف نمی‌شود", protected)

    g.delete_investment_settlement(0, result["id"])
    check("برگرداندن تسویه، مانده مشتری را هم برمی‌گرداند",
          near(g.customer_balances(0)[0]["gold"], -100))
    check("و هزینهٔ سود سپرده را پاک می‌کند",
          near(next(c for c in g.cats(0)
                    if c["side"] == "expense")["month"], 0, 1))
    check("و سررسید قبلی دوباره آماده است",
          g.investments(0)[0]["next_due_day"] == due)


def receive_coin_as_cash():
    print("\n── سودی که مشتری باید بدهد ────────────────────────────────")
    g = fresh()
    coin = g.save_item(0, {"name": "سکه تمام", "cls": "coin",
                           "weight": 8.133, "purity": 900,
                           "unit_price": 100_000_000})
    unit = "item:%d" % coin
    amir = g.save_customer(0, {"name": "امیر"})
    g.add_txn(0, {"kind": "adjust", "customer_id": amir,
                  "unit": unit, "trade": "coin", "count": 5})
    bank = g.save_bank(0, {"name": "ملت", "opening": 0})
    iid = g.save_investment(0, {
        "customer_id": amir,
        "principal_unit": unit,
        "principal_qty": 2,
        "profit_mode": "percent",
        "profit_value": 1.5,
        "next_due_day": g.today(),
    })
    inv = g.investments(0)[0]
    check("۱٫۵٪ از دو سکه، ۰٫۰۳ سکه می‌شود",
          inv["direction"] == "receive"
          and near(inv["monthly_profit"], 0.03, 0.000001), inv)
    result = g.settle_investment(0, {
        "id": iid, "method": "cash", "bank_id": bank,
        "rate": 100_000_000, "day": g.today(),
    })
    bank_row = g.bank_balances(0)[0]
    income = next(c for c in g.cats(0) if c["side"] == "income")
    check("معادل ۰٫۰۳ سکه سه میلیون به بانک وارد می‌کند",
          near(bank_row["balance"], 3_000_000, 1), bank_row)
    check("همان سه میلیون در درآمد سود سپرده می‌نشیند",
          near(income["month"], 3_000_000, 1), income)
    check("تسویه پولی مانده پنج سکهٔ اصل را دست نمی‌زند",
          near(g.customer_balances(0)[0]["pend"][unit], 5),
          g.customer_balances(0)[0]["pend"])
    check("ارزش پولی روی سابقهٔ تسویه فریز می‌شود",
          near(result["money_value"], 3_000_000, 1), result)


def due_day_never_erodes():
    """A سررسید on the 31st must still be the 31st after passing اسفند.

    Stepping from the previous due day clamps 31 → 29 in اسفند and, because
    clamping is one-way, every later month inherits the 29. Over a contract
    that runs for years the payment date silently walks backwards.
    """
    print("\n── سررسیدی که عقب نمی‌رود ─────────────────────────────────")
    g = fresh()
    first = "2026-04-20"                       # ۳۱ فروردین ۱۴۰۵
    check("روز لنگر، ۳۱ خوانده می‌شود", g.jalali_day_of(first) == 31)
    reza = g.save_customer(0, {"name": "رضا", "open_money": 500_000_000})
    iid = g.save_investment(0, {
        "customer_id": reza, "principal_unit": "money",
        "principal_qty": 100_000_000, "profit_mode": "fixed",
        "profit_value": 1_000_000, "profit_unit": "money",
        "next_due_day": first,
    })
    days, due = [], first
    for _ in range(14):
        result = g.settle_investment(0, {"id": iid, "method": "balance",
                                         "day": due})
        due = result["next_due_day"]
        days.append(g.jalali_day_of(due))
    check("اسفند کوتاه است و همان‌جا کوتاه می‌شود", 29 in days, days)
    check("ولی ماهِ بعدش دوباره ۳۱ است، نه ۲۹",
          days[days.index(29) + 1] == 31, days)
    check("هیچ ماهی از لنگر جلو نمی‌زند", max(days) == 31, days)

    # An edit that does not move the date must not re-read the anchor off a
    # next_due_day اسفند has already clamped.
    row = g.investments(0)[0]
    g.save_investment(0, {"id": iid, "customer_id": reza,
                          "principal_unit": "money",
                          "principal_qty": 100_000_000,
                          "profit_mode": "fixed", "profit_value": 1_000_000,
                          "profit_unit": "money",
                          "next_due_day": row["next_due_day"],
                          "note": "یادداشت تازه"})
    check("ویرایش یادداشت، لنگر قرارداد را خراب نمی‌کند",
          g.investments(0)[0]["due_anchor"] == 31, g.investments(0)[0])


if __name__ == "__main__":
    pay_in_gold()
    receive_coin_as_cash()
    due_day_never_erodes()
    print("\n══════════════════════════════════════════════════════════")
    print("  %d گذشت، %d افتاد" % (len(PASS), len(FAIL)))
    if FAIL:
        for name in FAIL:
            print("   ✗ " + name)
        raise SystemExit(1)
