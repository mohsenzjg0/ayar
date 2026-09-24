#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression matrix for three silver books, stock movement and activity signs."""
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

PASS = []


def check(label, condition, detail=None):
    if not condition:
        raise AssertionError("%s: %r" % (label, detail))
    PASS.append(label)
    print("  ✓ " + label)


def near(a, b, eps=1e-6):
    return abs(float(a) - float(b)) <= eps


def main():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="silver-v2-")
    os.environ["GOLD_RATE_ONLINE"] = "0"
    sys.modules.pop("gold_shop", None)
    import gold_shop as g

    g.save_rate(0, {"day": g.today(), "gram18": 10_000_000,
                    "silver": 999_900,
                    "currencies": {"USD": 900_000}})
    rr = g.rates(0, 1)[0]
    check("نرخ 999.9 همان پایه است", rr["silver_rates"]["999.9"] == 999_900, rr)
    check("نرخ 995 دقیقاً از فرمول خلوص است", rr["silver_rates"]["995"] == 995_000, rr)
    check("نرخ 925 دقیقاً از فرمول خلوص است", rr["silver_rates"]["925"] == 925_000, rr)

    ali = g.save_customer(0, {"name": "علی"})
    amir = g.save_customer(0, {"name": "امیر"})
    bank = g.ensure_cash_box(0)
    silver = {}
    for assay in ("925", "995", "999.9"):
        silver[assay] = g.save_item(0, {
            "name": "شمش نقره " + assay, "cls": "silver",
            "unit": "silver:" + assay, "purity": float(assay), "weight": 100})
    usd = g.save_item(0, {"name": "دلار", "cls": "currency",
                          "unit": "cur:USD", "count": 100,
                          "unit_price": 900_000})

    # A normal currency purchase has no item_id and no cash flag. The unit
    # must find its shelf and move it once; the historical bug skipped this.
    buy_usd = g.add_txn(0, {"kind": "buy", "trade": "currency",
                            "unit": "cur:USD", "customer_id": ali,
                            "count": 10, "unit_price": 900_000})
    check("خرید عادی ارز موجودی را زیاد می‌کند",
          near([i for i in g.items(0) if i["id"] == usd][0]["count"], 110))
    row = next(t for t in g.txns(0, 99) if t["id"] == buy_usd)
    check("خرید ارز فقط یک بار اعمال شده", row["delivered"] == 1 and row["item_id"] == usd, row)
    check("خرید در گردش پول مثبت و جنس منفی است",
          row["activity_money"] > 0 and row["activity_pend"] == -10, row)

    g.add_txn(0, {"kind": "buy", "trade": "currency", "unit": "cur:USD",
                  "customer_id": ali, "count": 20, "unit_price": 900_000,
                  "cash": True})
    check("خرید پولی ارز موجودی را تکان نمی‌دهد",
          near([i for i in g.items(0) if i["id"] == usd][0]["count"], 110))

    # Exercise all three silver shelves and prove there is no cross-assay move.
    for assay in ("925", "995", "999.9"):
        tid = g.add_txn(0, {"kind": "buy", "trade": "silver",
                            "unit": "silver:" + assay, "customer_id": ali,
                            "weight": 10, "rate": rr["silver_rates"][assay]})
        r = next(t for t in g.txns(0, 999) if t["id"] == tid)
        check("خرید نقره %s روی قفسه خودش" % assay,
              near([i for i in g.items(0) if i["id"] == silver[assay]][0]["weight"], 110))
        check("علامت خرید نقره %s" % assay,
              r["activity_money"] > 0 and r["activity_pend"] == -10, r)
    weights = {i["silver_type"]: i["weight"] for i in g.items(0)
               if i["cls"] == "silver"}
    check("سه موجودی نقره مستقل‌اند", weights == {"925": 110.0, "995": 110.0, "999.9": 110.0}, weights)

    sell = g.add_txn(0, {"kind": "sell", "trade": "silver",
                          "unit": "silver:925", "customer_id": ali,
                          "weight": 4, "rate": rr["silver_rates"]["925"]})
    sr = next(t for t in g.txns(0, 999) if t["id"] == sell)
    check("فروش نقره وزن مثبت و پول منفی نشان می‌دهد",
          sr["activity_money"] < 0 and sr["activity_pend"] == 4, sr)
    check("فروش فقط از 925 کم می‌کند",
          near([i for i in g.items(0) if i["id"] == silver["925"]][0]["weight"], 106))

    before = [i for i in g.items(0) if i["id"] == silver["995"]][0]["weight"]
    cash_sell = g.add_txn(0, {"kind": "sell", "trade": "silver",
                              "unit": "silver:995", "customer_id": ali,
                              "weight": 7, "rate": rr["silver_rates"]["995"],
                              "cash": True})
    cr = next(t for t in g.txns(0, 999) if t["id"] == cash_sell)
    check("فروش پولی نقره موجودی را تکان نمی‌دهد",
          near([i for i in g.items(0) if i["id"] == silver["995"]][0]["weight"], before))
    check("تعهد فروش پولی در دفتر 995 می‌ماند", cr["activity_pend"] == 7, cr)

    gin = g.add_txn(0, {"kind": "gold_in", "trade": "silver",
                         "unit": "silver:999.9", "customer_id": ali,
                         "weight": 3})
    gout = g.add_txn(0, {"kind": "gold_out", "trade": "silver",
                          "unit": "silver:999.9", "customer_id": ali,
                          "weight": 2})
    rows = {t["id"]: t for t in g.txns(0, 999)}
    check("ورود جنس مثبت است", rows[gin]["activity_pend"] == 3, rows[gin])
    check("خروج جنس منفی است", rows[gout]["activity_pend"] == -2, rows[gout])

    money_in = g.add_txn(0, {"kind": "money_in", "customer_id": ali,
                              "bank_id": bank, "total": 30_000_000})
    money_out = g.add_txn(0, {"kind": "money_out", "customer_id": ali,
                               "bank_id": bank, "total": 5_000_000})
    rows = {t["id"]: t for t in g.txns(0, 999)}
    check("دریافت پول در ریز مشتری مثبت است", rows[money_in]["activity_money"] == 30_000_000, rows[money_in])
    check("پرداخت پول در ریز مشتری منفی است", rows[money_out]["activity_money"] == -5_000_000, rows[money_out])
    bs = g.bank_statement(0, bank)
    moved = {r["id"]: r["moved"] for r in bs["rows"]}
    check("علامت بانک دریافت/پرداخت دست‌نخورده است",
          moved[money_in] == 30_000_000 and moved[money_out] == -5_000_000, moved)

    mt = g.transfer(0, {"from": {"kind": "cust", "id": ali},
                         "to": {"kind": "cust", "id": amir},
                         "amount": 30_000_000})
    tr = [t for t in g.txns(0, 999) if t["id"] in mt["ids"]]
    by_customer = {t["customer_id"]: t for t in tr}
    check("حواله پولی: علی مثبت و امیر منفی",
          by_customer[ali]["activity_money"] == 30_000_000
          and by_customer[amir]["activity_money"] == -30_000_000, by_customer)

    st = g.transfer(0, {"from": {"kind": "cust", "id": ali},
                         "to": {"kind": "cust", "id": amir},
                         "unit": "silver:925", "count": 6})
    tr = [t for t in g.txns(0, 999) if t["id"] in st["ids"]]
    by_customer = {t["customer_id"]: t for t in tr}
    check("حواله نقره: علی مثبت و امیر منفی",
          by_customer[ali]["activity_pend"] == 6
          and by_customer[amir]["activity_pend"] == -6, by_customer)

    b = g.balance(0)
    silver_lines = {x["key"]: x for x in b["lines"] if x["key"].startswith("silver:")}
    check("بیلان سه ردیف نقره جدا دارد", set(silver_lines) == set(g.SILVER_UNITS), silver_lines)
    head, detail = g._txn_lines(sr, 0)
    check("رسید نوع نقره را نام می‌برد", "نقره 925" in detail, (head, detail))

    # Delete/re-add around a physical currency row detects double application.
    g.delete_txn(0, buy_usd)
    check("حذف خرید ارز دقیقاً یک بار موجودی را برمی‌گرداند",
          near([i for i in g.items(0) if i["id"] == usd][0]["count"], 100))

    # Test update_txn on currency buy
    new_usd = g.add_txn(0, {"kind": "buy", "trade": "currency",
                            "unit": "cur:USD", "customer_id": ali,
                            "count": 10, "unit_price": 900_000})
    check("خرید مجدد ارز موجودی را ۱۱۰ می‌کند",
          near([i for i in g.items(0) if i["id"] == usd][0]["count"], 110))
    g.update_txn(0, new_usd, {"kind": "buy", "trade": "currency",
                              "unit": "cur:USD", "customer_id": ali,
                              "count": 15, "unit_price": 900_000})
    check("ویرایش خرید ارز به ۱۵ موجودی را ۱۱۵ می‌کند و دوبار اعمال نمی‌شود",
          near([i for i in g.items(0) if i["id"] == usd][0]["count"], 115))
    g.delete_txn(0, new_usd)
    check("حذف خرید ارز ویرایش‌شده موجودی را به ۱۰۰ برمی‌گرداند",
          near([i for i in g.items(0) if i["id"] == usd][0]["count"], 100))

    # Test update_txn on silver buy (change weight from 10 to 15)
    buy_sv925 = [t for t in g.txns(0, 999) if t["kind"] == "buy" and t.get("unit") == "silver:925"][0]["id"]
    # Before update: silver 925 shelf had 100 + 10 (buy) - 4 (sell) = 106
    shelf_before = [i for i in g.items(0) if i["id"] == silver["925"]][0]["weight"]
    check("موجودی قبلی نقره ۹۲۵ برابر ۱۰۶ است", near(shelf_before, 106))
    g.update_txn(0, buy_sv925, {"kind": "buy", "trade": "silver",
                                "unit": "silver:925", "customer_id": ali,
                                "weight": 15, "rate": rr["silver_rates"]["925"]})
    check("ویرایش وزن خرید نقره موجودی را به ۱۱۱ می‌رساند (نه ۱۲۱)",
          near([i for i in g.items(0) if i["id"] == silver["925"]][0]["weight"], 111))
    # Test update silver sell (change weight from 4 to 6)
    g.update_txn(0, sell, {"kind": "sell", "trade": "silver",
                           "unit": "silver:925", "customer_id": ali,
                           "weight": 6, "rate": rr["silver_rates"]["925"]})
    check("ویرایش وزن فروش نقره موجودی را به ۱۰۹ می‌رساند",
          near([i for i in g.items(0) if i["id"] == silver["925"]][0]["weight"], 109))
    # Test delete silver sell: stock should increase back by 6 to 115
    g.delete_txn(0, sell)
    check("حذف فروش نقره موجودی را به ۱۱۵ برمی‌گرداند",
          near([i for i in g.items(0) if i["id"] == silver["925"]][0]["weight"], 115))

    # Test update gold_in / gold_out
    g.update_txn(0, gin, {"kind": "gold_in", "trade": "silver",
                          "unit": "silver:999.9", "customer_id": ali,
                          "weight": 8})
    check("ویرایش ورود نقره علامت گردش را به ۸ آپدیت می‌کند",
          next(t for t in g.txns(0, 999) if t["id"] == gin)["activity_pend"] == 8)
    check("موجودی نقره 999.9 بعد از ویرایش ورود ۸ گرم افزایش یافته است",
          near([i for i in g.items(0) if i["id"] == silver["999.9"]][0]["weight"], 116))
    g.delete_txn(0, gin)
    check("حذف ورود نقره موجودی را به ۱۰۸ برمی‌گرداند",
          near([i for i in g.items(0) if i["id"] == silver["999.9"]][0]["weight"], 108))

    # Test mandatory silver type in gold_in / gold_out
    try:
        g.add_txn(0, {"kind": "gold_in", "trade": "silver", "customer_id": ali, "weight": 5})
        check("ورود نقره بدون نوع باید رد شود", False)
    except g.GoldError as ex:
        check("ورود نقره بدون نوع خطا می‌دهد", "نوع نقره" in str(ex))

    try:
        g.add_txn(0, {"kind": "gold_out", "trade": "silver", "customer_id": ali, "weight": 5})
        check("خروج نقره بدون نوع باید رد شود", False)
    except g.GoldError as ex:
        check("خروج نقره بدون نوع خطا می‌دهد", "نوع نقره" in str(ex))

    # Test transfer delete (deleting one half removes both halves without orphan)
    g.delete_txn(0, st["ids"][0])
    tr_left = [t for t in g.txns(0, 999) if t["id"] in st["ids"]]
    check("حذف یک طرف حواله هر دو طرف را حذف می‌کند", len(tr_left) == 0, tr_left)

    print("\n%d بررسی ترکیبی پاس شد." % len(PASS))


if __name__ == "__main__":
    main()
