#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عیار ۲۰۲۶-۰۹-۰۵ — شش عمل، مرجوعی، تخفیف، اجرت تومانی، و قیمت‌های بی‌اعشار.

Mohsen's restructuring, asserted where it actually lives — in the ledger,
not on a screen:

  ۱. شش عمل و بس: خرید، فروش، خرید پولی، فروش پولی، ورود، خروج — plus
     دریافت and پرداخت پول. «تحویل دادم/ندادم» is gone; whether the جنس moves
     is the OPERATION, not a third box inside it.
  ۲. خرید/فروش/ورود/خروج بدون جنس ثبت نمی‌شوند. پولی هیچ‌وقت جنس جابه‌جا
     نمی‌کند — even when a piece is named on the way in.
  ۳. دریافت و پرداخت پول بدون حساب ثبت نمی‌شوند.
  ۴. «مرجوعی» = خروج جنس با نام خودش، در فاکتور و همه‌جا.
  ۵. اجرت تومانی و تومان‌بر‌گرم، مخصوصاً برای نقره.
  ۶. تخفیف درصدی و مبلغی — روی اجرت می‌نشیند، هرگز روی خودِ طلا.
  ۷. قیمت فروشِ ثبت‌شده روی قفسه، پیش‌فرضِ فروش و خروج همان جنس است؛
     و اجرتِ خرید فقط برای اطلاع، هرگز روی فاکتور مشتری.
  ۸. هیچ قیمت ریالی اعشار ندارد — نه نرخ، نه مظنه، نه جمع، نه مانده.
  ۹. مظنه روی رسیدِ خرید و فروش هست.
"""
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, "/opt/mohsen-app")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def near(a, b, eps=1e-6):
    return abs(float(a) - float(b)) <= eps


def whole(v):
    """A price with no decimals left in it."""
    return abs(float(v) - round(float(v))) < 1e-9


def fresh():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-sixops-")
    sys.modules.pop("gold_shop", None)
    import gold_shop as g
    return g


def item(g, iid):
    hits = [i for i in g.items(0) if i["id"] == iid]
    return hits[0] if hits else {}


def bal(g, cid):
    hits = [c for c in g.customer_balances(0) if c["id"] == cid]
    return hits[0] if hits else {}


def err(fn, *a, **kw):
    import gold_shop as g
    try:
        fn(*a, **kw)
        return None
    except g.GoldError as e:
        return str(e)


# ── ۱. جنس باید جابه‌جا شود ────────────────────────────────────────────────

def test_goods_must_move():
    print("\n── ۱. خرید و فروش و ورود و خروج بدون جنس ثبت نمی‌شوند ────")
    g = fresh()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "مشتری"})
    shelf = g.save_item(0, {"name": "النگو آینه‌ای", "cls": "gold",
                            "purity": 750, "weight": 100})

    for kind in ("sell", "buy", "gold_in", "gold_out"):
        e = err(g.add_txn, 0, {"kind": kind, "customer_id": cid, "weight": 5,
                               "purity": 750, "rate": 7_000_000, "cash": False})
        check("۱-%s بدون جنس رد می‌شود" % kind, e is not None and "جنس" in e, e)
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid, "weight": 5,
                           "purity": 750, "rate": 7_000_000, "cash": False})
    check("۱-۵ و راه درستش را می‌گوید («پولی»)", "پولی" in (e or ""), e)

    # …و با جنس، ثبت می‌شود و قفسه واقعاً تکان می‌خورد.
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                        "weight": 5, "purity": 750, "rate": 7_000_000,
                        "cash": False, "wage_val": 0, "profit_pct": 0,
                        "vat_pct": 0})
    check("۱-۶ با جنس ثبت می‌شود و ۵ گرم از قفسه کم می‌کند",
          near(item(g, shelf)["weight"], 95, 1e-6), item(g, shelf).get("weight"))
    check("۱-۷ و فروشِ جنس‌دار هیچ تعهد وزنی نمی‌سازد",
          near(bal(g, cid)["gold"], 0, 1e-6), bal(g, cid).get("gold"))
    row = [t for t in g.txns(0, 99) if t["id"] == tid][0]
    check("۱-۸ و روی ردیف «تحویل‌شده» ثبت می‌شود", row["delivered"] == 1, row)

    # «قطعهٔ تازه» از داخل همان فرم.
    g.add_txn(0, {"kind": "buy", "customer_id": cid, "new_item": "سرویس عروس",
                  "weight": 12, "purity": 750, "rate": 7_000_000,
                  "cash": False})
    fresh_row = [i for i in g.items(0) if i["name"] == "سرویس عروس"]
    check("۱-۹ «قطعهٔ تازه» از داخل فرم ساخته می‌شود",
          len(fresh_row) == 1 and near(fresh_row[0]["weight"], 12, 1e-6),
          [i["name"] for i in g.items(0)])
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid,
                           "new_item": "چیزی که ندارم", "weight": 1,
                           "purity": 750, "rate": 7_000_000, "cash": False})
    check("۱-۱۰ ولی فروشِ قطعه‌ای که نداری، پوشهٔ خالی نمی‌سازد",
          e is not None and not [i for i in g.items(0)
                                 if i["name"] == "چیزی که ندارم"], e)


def test_cash_moves_nothing():
    print("\n── ۲. خرید و فروش پولی هیچ جنسی جابه‌جا نمی‌کنند ─────────")
    g = fresh()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "همکار"})
    shelf = g.save_item(0, {"name": "شمش", "cls": "gold", "purity": 750,
                            "weight": 100})

    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "cash": True, "wage_val": 0, "profit_pct": 0,
                        "vat_pct": 0})
    check("۲-۱ فروش پولی حتی با جنسِ نام‌برده هم قفسه را تکان نمی‌دهد",
          near(item(g, shelf)["weight"], 100, 1e-6), item(g, shelf)["weight"])
    check("۲-۲ ولی طرف را پولی بدهکار می‌کند",
          near(bal(g, cid)["money"], 70_000_000), bal(g, cid)["money"])
    check("۲-۳ و وزنی طلبکار", near(bal(g, cid)["gold"], -10, 1e-6),
          bal(g, cid)["gold"])
    row = [t for t in g.txns(0, 99) if t["id"] == tid][0]
    check("۲-۴ و ردیفش هیچ جنسی به خودش نمی‌چسباند",
          row["item_id"] is None, row["item_id"])

    # هر چهار جنس: پولی برای همه‌شان کار می‌کند.
    coin = g.save_item(0, {"name": "امامی", "cls": "coin", "weight": 8.133,
                           "purity": 900, "count": 2,
                           "unit_price": 80_000_000, "coin_market": "emami"})
    g.add_txn(0, {"kind": "sell", "trade": "coin", "customer_id": cid,
                  "unit": "item:%d" % coin, "count": 5,
                  "unit_price": 80_000_000, "cash": True})
    check("۲-۵ فروش پولیِ سکه، بیشتر از موجودی هم می‌شود",
          near(bal(g, cid)["pend"].get("item:%d" % coin), -5, 1e-6),
          bal(g, cid)["pend"])
    check("۲-۶ و قفسهٔ سکه دست‌نخورده می‌ماند",
          near(item(g, coin)["count"], 2, 1e-6), item(g, coin)["count"])


def test_bank_required():
    print("\n── ۳. دریافت و پرداخت پول بدون حساب ثبت نمی‌شوند ─────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "پرداختی"})
    for kind in ("money_in", "money_out"):
        e = err(g.add_txn, 0, {"kind": kind, "customer_id": cid,
                               "total": 1_000_000})
        check("۳-%s بدون حساب رد می‌شود" % kind,
              e is not None and "حساب" in e, e)
    bank = g.ensure_cash_box(0)
    e = err(g.add_txn, 0, {"kind": "money_in", "customer_id": cid,
                           "bank_id": bank, "total": 1_000_000})
    check("۳-۳ و با حساب ثبت می‌شود", e is None, e)
    # هزینه و درآمد و حواله دست‌نخورده‌اند — آن‌ها حساب اجباری ندارند.
    cat = g.save_cat(0, {"side": "expense", "name": "اجاره"})
    e = err(g.add_txn, 0, {"kind": "expense", "cat_id": cat,
                           "total": 500_000})
    check("۳-۴ ولی هزینه هنوز بدون حساب هم می‌شود", e is None, e)


# ── ۴. مرجوعی ─────────────────────────────────────────────────────────────

def test_return():
    print("\n── ۴. مرجوعی: همان خروج، با اسم خودش ─────────────────────")
    g = fresh()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "برگردان"})
    shelf = g.save_item(0, {"name": "انگشتر", "cls": "gold", "purity": 750,
                            "weight": 50})

    plain = g.add_txn(0, {"kind": "gold_out", "customer_id": cid,
                          "item_id": shelf, "weight": 4, "purity": 750})
    after_plain = dict(bal(g, cid))
    ret = g.add_txn(0, {"kind": "gold_out", "customer_id": cid,
                        "item_id": shelf, "weight": 4, "purity": 750,
                        "mode": "return"})
    rows = {t["id"]: t for t in g.txns(0, 99)}
    check("۴-۱ مرجوعی دقیقاً همان دفترِ خروج را می‌زند",
          near(rows[ret]["gold"], rows[plain]["gold"], 1e-9),
          (rows[ret]["gold"], rows[plain]["gold"]))
    check("۴-۲ و همان‌قدر از قفسه کم می‌کند",
          near(item(g, shelf)["weight"], 42, 1e-6), item(g, shelf)["weight"])
    check("۴-۳ و حساب وزنی را دو برابرِ یک خروج جابه‌جا می‌کند",
          near(bal(g, cid)["gold"], after_plain["gold"] * 2, 1e-6),
          (bal(g, cid)["gold"], after_plain["gold"]))
    check("۴-۴ و علامتش روی ردیف می‌ماند", rows[ret]["mode"] == "return",
          rows[ret]["mode"])
    head, _ = g._txn_lines(rows[ret], 0)
    check("۴-۵ و در فاکتور «مرجوعی» نوشته می‌شود", head == "مرجوعی", head)
    head2, _ = g._txn_lines(rows[plain], 0)
    check("۴-۶ ولی خروجِ معمولی هنوز «خروج جنس» است", head2 == "خروج جنس",
          head2)


# ── ۵. اجرت تومانی ────────────────────────────────────────────────────────

def test_wage_kinds():
    print("\n── ۵. اجرت تومانی و تومان‌بر‌گرم، مخصوصاً نقره ────────────")
    g = fresh()
    # Mohsen's own example: ۲ گرم، گرمی ۵۰۰، اجرت ۱۵۰۰ → ۲۵۰۰.
    inv = g.invoice(0, 750, 0, "fixed", 1_500, 0, 0, count=2, unit_price=500,
                    wage_weight=2)
    check("۵-۱ کارِ ۲ گرمی، گرمی ۵۰۰، اجرت ۱۵۰۰ → ۲۵۰۰",
          near(inv["total"], 2_500), inv)
    per_gram = g.invoice(0, 750, 0, "gram", 750, 0, 0, count=2,
                         unit_price=500, wage_weight=2)
    check("۵-۲ همان کار با اجرت گرمی ۷۵۰ هم ۲۵۰۰ می‌شود",
          near(per_gram["total"], 2_500), per_gram)

    g2 = fresh()
    cid = g2.save_customer(0, {"name": "نقره‌ای"})
    sv = g2.save_item(0, {"name": "سرویس نقره", "cls": "silver",
                          "unit": "silver:925", "purity": 925, "weight": 100})
    tid = g2.add_txn(0, {"kind": "sell", "trade": "silver", "customer_id": cid,
                         "item_id": sv, "weight": 2, "purity": 1000,
                         "unit": "silver:925",
                         "rate": 500, "wage_kind": "fixed", "wage_val": 1_500,
                         "cash": False})
    row = [t for t in g2.txns(0, 99) if t["id"] == tid][0]
    check("۵-۳ فروش نقره با اجرت تومانی: جمع ۲۵۰۰",
          near(row["total"], 2_500), row["total"])
    check("۵-۴ و اجرتش روی ردیف می‌ماند", near(row["wage_amt"], 1_500),
          row["wage_amt"])
    check("۵-۵ و واحد اجرت هم", row["wage_kind"] == "fixed", row["wage_kind"])
    _, detail = g2._txn_lines(row, 0)
    check("۵-۶ و روی رسید نوشته می‌شود", "اجرت" in detail, detail)
    # اجرتِ گرمیِ نقره روی وزنِ خودِ کار حساب می‌شود، نه وزن خالص.
    tid2 = g2.add_txn(0, {"kind": "sell", "trade": "silver",
                          "customer_id": cid, "item_id": sv, "weight": 2,
                          "unit": "silver:925", "purity": 1000, "rate": 500, "wage_kind": "gram",
                          "wage_val": 750, "cash": False})
    row2 = [t for t in g2.txns(0, 99) if t["id"] == tid2][0]
    check("۵-۷ اجرت گرمیِ نقره روی وزنِ خودِ کار بسته می‌شود",
          near(row2["wage_amt"], 1_500), row2["wage_amt"])


# ── ۶. تخفیف ──────────────────────────────────────────────────────────────

def test_discount():
    print("\n── ۶. تخفیف درصدی و مبلغی ────────────────────────────────")
    g = fresh()
    full = g.invoice(10, 750, 7_000_000, "pct", 5, 0, 0)
    off = g.invoice(10, 750, 7_000_000, "pct", 5, 0, 0, disc_pct=1)
    four = g.invoice(10, 750, 7_000_000, "pct", 4, 0, 0)
    check("۶-۱ «اجرت ۵٪ با ۱٪ تخفیف» دقیقاً همان «اجرت ۴٪» است",
          near(off["total"], four["total"]), (off["total"], four["total"]))
    check("۶-۲ و تخفیف، تفاوت همان دو است",
          near(off["discount"], full["total"] - four["total"]), off)
    check("۶-۳ و اجرتِ ناخالص روی فاکتور می‌ماند (۵٪ بود، نه ۴٪)",
          near(off["wage_gross"], full["wage"]), off)

    # مالیات روی چیزی که واقعاً گرفته شده بسته می‌شود، نه روی تخفیفِ داده‌شده.
    vat = g.invoice(10, 750, 7_000_000, "pct", 5, 0, 10, disc_pct=1)
    vat4 = g.invoice(10, 750, 7_000_000, "pct", 4, 0, 10)
    check("۶-۴ مالیات روی اجرتِ بعد از تخفیف بسته می‌شود",
          near(vat["vat"], vat4["vat"]), (vat["vat"], vat4["vat"]))

    # تخفیف هرگز خودِ طلا را نمی‌خورد.
    huge = g.invoice(10, 750, 7_000_000, "pct", 5, 0, 0, disc_amt=999_000_000)
    check("۶-۵ تخفیفِ بزرگ‌تر از اجرت، به خودِ طلا نمی‌رسد",
          near(huge["total"], huge["gold_value"]), huge)
    check("۶-۶ و مقدارِ واقعیِ اعمال‌شده گزارش می‌شود",
          near(huge["discount"], full["wage"]), huge)

    # روی یک ردیفِ واقعی، و روی رسید.
    cid = g.save_customer(0, {"name": "تخفیف‌گیر"})
    shelf = g.save_item(0, {"name": "دستبند", "cls": "gold", "purity": 750,
                            "weight": 60})
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "wage_val": 5, "profit_pct": 0, "vat_pct": 0,
                        "disc_pct": 1, "cash": False})
    row = [t for t in g.txns(0, 99) if t["id"] == tid][0]
    check("۶-۷ ردیف، درصد تخفیف را نگه می‌دارد",
          near(row["disc_pct"], 1), row["disc_pct"])
    check("۶-۸ و مبلغِ اعمال‌شده را هم",
          near(row["disc_val"], 700_000), row["disc_val"])
    _, detail = g._txn_lines(row, 0)
    check("۶-۹ و رسید هم اجرت را می‌گوید هم تخفیف را",
          "اجرت" in detail and "تخفیف" in detail, detail)
    # …و خرید هیچ‌وقت تخفیف نمی‌گیرد: تخفیف چیزی است که مغازه می‌دهد.
    tb = g.add_txn(0, {"kind": "buy", "customer_id": cid, "item_id": shelf,
                       "weight": 10, "purity": 750, "rate": 7_000_000,
                       "wage_val": 5, "disc_pct": 1, "cash": False})
    rb = [t for t in g.txns(0, 99) if t["id"] == tb][0]
    check("۶-۱۰ خرید تخفیف نمی‌گیرد", near(rb["disc_val"], 0), rb["disc_val"])


# ── ۷. قیمتِ روی قفسه ─────────────────────────────────────────────────────

def test_shelf_price_list():
    print("\n── ۷. اجرت و سود و مالیاتِ روی قفسه = پیش‌فرضِ فروش ───────")
    g = fresh()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "خریدار"})
    shelf = g.save_item(0, {"name": "النگو آینه‌ای", "cls": "gold",
                            "purity": 750, "weight": 100,
                            "sale_wage_kind": "pct", "sale_wage_val": 9,
                            "sale_profit_pct": 3, "sale_vat_pct": 10})

    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                        "weight": 10, "purity": 750, "rate": 7_000_000,
                        "cash": False})
    row = [t for t in g.txns(0, 99) if t["id"] == tid][0]
    want = g.invoice(10, 750, 7_000_000, "pct", 9, 3, 10)
    check("۷-۱ فروشِ بی‌درصد، درصدهای ثبت‌شدهٔ همان جنس را می‌گیرد",
          near(row["total"], want["total"]), (row["total"], want["total"]))
    check("۷-۲ و اجرتش همان است", near(row["wage_amt"], want["wage"]),
          (row["wage_amt"], want["wage"]))

    # عددی که خودت نوشتی همیشه برنده است.
    tid2 = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                         "weight": 10, "purity": 750, "rate": 7_000_000,
                         "wage_val": 2, "profit_pct": 0, "vat_pct": 0,
                         "cash": False})
    row2 = [t for t in g.txns(0, 99) if t["id"] == tid2][0]
    want2 = g.invoice(10, 750, 7_000_000, "pct", 2, 0, 0)
    check("۷-۳ ولی عددی که خودت نوشتی، پیش‌فرض را کنار می‌زند",
          near(row2["total"], want2["total"]), row2["total"])

    # خرید هیچ‌وقت از فهرستِ فروش قیمت نمی‌گیرد.
    tid3 = g.add_txn(0, {"kind": "buy", "customer_id": cid, "item_id": shelf,
                         "weight": 10, "purity": 750, "rate": 7_000_000,
                         "cash": False})
    row3 = [t for t in g.txns(0, 99) if t["id"] == tid3][0]
    check("۷-۴ خرید از فهرستِ فروش قیمت نمی‌گیرد",
          near(row3["wage_amt"], 0), row3["wage_amt"])

    # اجرتِ خرید روی قفسه ثبت می‌شود — فقط برای اطلاع.
    g.add_txn(0, {"kind": "buy", "customer_id": cid, "item_id": shelf,
                  "weight": 5, "purity": 750, "rate": 7_000_000,
                  "wage_kind": "pct", "wage_val": 2, "cash": False})
    check("۷-۵ اجرتِ خرید روی خودِ جنس ثبت می‌شود",
          near(item(g, shelf)["wage_pct"], 2), item(g, shelf).get("wage_pct"))
    check("۷-۶ و فهرستِ فروشش را دست نمی‌زند",
          near(item(g, shelf)["sale_wage_val"], 9),
          item(g, shelf).get("sale_wage_val"))
    last = g.txns(0, 99)[0]
    _, detail = g._txn_lines(last, 0)
    check("۷-۷ و «درصد تهیه» هیچ‌جای فاکتور مشتری نیست",
          "تهیه" not in detail, detail)
    # ویرایشِ نامِ جنس، فهرستِ قیمتش را پاک نمی‌کند.
    g.save_item(0, {"id": shelf, "name": "النگو آینه‌ای ۲", "cls": "gold",
                    "purity": 750, "weight": item(g, shelf)["weight"]})
    check("۷-۸ ویرایشِ جنس، فهرستِ قیمتش را پاک نمی‌کند",
          near(item(g, shelf)["sale_wage_val"], 9)
          and near(item(g, shelf)["wage_pct"], 2),
          (item(g, shelf).get("sale_wage_val"), item(g, shelf).get("wage_pct")))


# ── ۸. اعشار ──────────────────────────────────────────────────────────────

def test_no_decimals():
    print("\n── ۸. هیچ قیمتی اعشار ندارد ──────────────────────────────")
    g = fresh()
    # A مظنه that does not divide evenly is the classic source of ۷٬۴۴۹٬۸۹۹٫۲۳
    g.save_rate(0, {"day": g.today(), "mesghal": 32_000_001,
                    "gram18": 32_000_001 / g.MESGHAL_TO_GRAM18})
    r = g.rate_row_for(0)
    check("۸-۱ نرخ گرمِ ذخیره‌شده اعشار ندارد", whole(r["gram18"]), r["gram18"])
    check("۸-۲ مظنهٔ ذخیره‌شده هم", whole(r["mesghal"]), r["mesghal"])

    cid = g.save_customer(0, {"name": "اعشاری"})
    bank = g.ensure_cash_box(0)
    shelf = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                            "weight": 100})
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                        "weight": 3.333, "purity": 731,
                        "mesghal": 32_000_001, "wage_val": 12.5,
                        "profit_pct": 7.5, "vat_pct": 10, "cash": False})
    row = [t for t in g.txns(0, 99) if t["id"] == tid][0]
    for key in ("rate", "gold_value", "wage_amt", "profit_amt", "vat_amt",
                "total", "money", "mesghal"):
        check("۸-۳ «%s» روی ردیف اعشار ندارد" % key, whole(row[key] or 0),
              row[key])
    check("۸-۴ ولی وزن اعشارش را نگه می‌دارد",
          not whole(row["weight"]) and near(row["weight"], 3.333, 1e-9),
          row["weight"])

    g.add_txn(0, {"kind": "money_in", "customer_id": cid, "bank_id": bank,
                  "total": 1_234_567.89})
    check("۸-۵ ماندهٔ مشتری اعشار ندارد", whole(bal(g, cid)["money"]),
          bal(g, cid)["money"])
    bb = [b for b in g.bank_balances(0) if b["id"] == bank][0]["balance"]
    check("۸-۶ ماندهٔ حساب هم", whole(bb), bb)
    st = g.statement(0, cid)
    check("۸-۷ ماندهٔ صورتحساب هم", whole(st["money"]), st["money"])
    check("۸-۸ و ماندهٔ دوندهٔ هر سطر",
          all(whole(x.get("run_money") or 0) for x in st["rows"]),
          [x.get("run_money") for x in st["rows"]])
    check("۸-۹ ارزش قفسه هم", whole(item(g, shelf)["value"]),
          item(g, shelf)["value"])


# ── ۹. مظنه روی رسید ──────────────────────────────────────────────────────

def test_mesghal_on_receipt():
    print("\n── ۹. مظنه روی رسیدِ خرید و فروش ─────────────────────────")
    g = fresh()
    g.save_settings(0, {"gram18": 7_400_000})
    cid = g.save_customer(0, {"name": "مظنه‌خوان"})
    shelf = g.save_item(0, {"name": "قفسه", "cls": "gold", "purity": 750,
                            "weight": 100})
    sold = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                         "weight": 10, "purity": 750, "rate": 7_400_000,
                         "cash": False, "wage_val": 0, "profit_pct": 0,
                         "vat_pct": 0})
    bought = g.add_txn(0, {"kind": "buy", "customer_id": cid,
                           "item_id": shelf, "weight": 4, "purity": 750,
                           "mesghal": 32_055_320, "cash": False})
    rows = {t["id"]: t for t in g.txns(0, 99)}
    _, d_sold = g._txn_lines(rows[sold], 0)
    _, d_bought = g._txn_lines(rows[bought], 0)
    check("۹-۱ رسیدِ فروش مظنه دارد", "مظنه" in d_sold, d_sold)
    check("۹-۲ رسیدِ خرید هم", "مظنه" in d_bought, d_bought)
    want = g._fa_int(32_055_320)
    check("۹-۴ مظنهٔ تایپ‌شده عیناً چاپ می‌شود", want in d_bought,
          (want, d_bought))
    derived = g._fa_int(g.mesghal_from_gram18(7_400_000))
    check("۹-۵ و وقتی تایپ نشده، از نرخ گرم درمی‌آید", derived in d_sold,
          (derived, d_sold))
    # ارز و سکه مظنه ندارند — مظنه چیزی است که طلا با آن قیمت می‌خورد.
    coin = g.save_item(0, {"name": "امامی", "cls": "coin", "weight": 8.133,
                           "purity": 900, "count": 5, "unit_price": 80_000_000,
                           "coin_market": "emami"})
    ct = g.add_txn(0, {"kind": "sell", "trade": "coin", "customer_id": cid,
                       "unit": "item:%d" % coin, "count": 1,
                       "unit_price": 80_000_000, "cash": True})
    _, d_coin = g._txn_lines(
        [t for t in g.txns(0, 99) if t["id"] == ct][0], 0)
    check("۹-۶ ولی رسیدِ سکه مظنه ندارد", "مظنه" not in d_coin, d_coin)


def main():
    test_goods_must_move()
    test_cash_moves_nothing()
    test_bank_required()
    test_return()
    test_wage_kinds()
    test_discount()
    test_shelf_price_list()
    test_no_decimals()
    test_mesghal_on_receipt()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("   ✗ " + f)
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
