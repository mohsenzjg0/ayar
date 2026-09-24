#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عیار — نقره، فروش بیشتر از موجودی سکه، و تبدیل سکه به وزن طلا.

Three fixes, one suite, because all three live in `_prepare_txn` /
`_assert_stock` and a change to one of them is exactly the kind of thing that
quietly breaks another:

  ۱. ورود و خروج «نقره» — a row picked off the نقره shelf already says what it
     is, and the classification question must not be asked a second time.
  ۲. «بیشتر از موجودی» برای سکه — selling short is a real deal, but it is a
     PROMISE: it may be written only «بدون تحویل جنس».
  ۳. «تبدیل سکه به وزن طلا» — the coin book empties into the WEIGHT book, at
     the coin's own metal, with the money book untouched and no price read.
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


def fresh():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-fixes-")
    sys.modules.pop("gold_shop", None)
    import gold_shop as g
    return g


def item(g, iid):
    hits = [i for i in g.items(0) if i["id"] == iid]
    return hits[0] if hits else {}


def err(fn, *a, **kw):
    """Run and return the GoldError text, or None if it went through."""
    import gold_shop as g
    try:
        fn(*a, **kw)
        return None
    except g.GoldError as e:
        return str(e)


# ── ۱. نقره ────────────────────────────────────────────────────────────────

def test_silver():
    print("\n── ۱. ورود و خروج نقره ──────────────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "نقره‌فروش"})
    sv = g.save_item(0, {"name": "سرویس نقره ۹۲۵", "cls": "silver",
                         "unit": "silver:925", "purity": 925, "weight": 100})

    tid = None
    e = err(g.add_txn, 0, {"kind": "gold_in", "customer_id": cid,
                           "trade": "silver", "item_id": sv,
                           "unit": "silver:925", "weight": 10, "purity": 925})
    check("۱-۱ ورود جنسِ نقره ثبت می‌شود", e is None, e)
    check("۱-۲ و ۱۰ گرم روی قفسهٔ نقره می‌نشیند",
          near(item(g, sv)["weight"], 110, 1e-6), item(g, sv).get("weight"))
    st = g.statement(0, cid)
    check("۱-۳ تعهد نقره 925 با وزن واقعی در دفتر خودش نوشته می‌شود",
          near(st["pend"].get("silver:925", 0), -10, 1e-6), st["pend"])
    check("۱-۴ و به دفتر طلا سرریز نمی‌کند", near(st["gold"], 0), st["gold"])

    e = err(g.add_txn, 0, {"kind": "gold_out", "customer_id": cid,
                           "trade": "silver", "item_id": sv,
                           "unit": "silver:925", "weight": 4, "purity": 925})
    check("۱-۵ خروج جنسِ نقره ثبت می‌شود", e is None, e)
    check("۱-۶ و ۴ گرم از قفسه کم می‌شود",
          near(item(g, sv)["weight"], 106, 1e-6), item(g, sv).get("weight"))
    st = g.statement(0, cid)
    check("۱-۷ تعهد نقره در همان دفتر جمع جبری می‌شود (−۱۰ + ۴)",
          near(st["pend"].get("silver:925", 0), -6, 1e-6), st["pend"])

    # …and the invoice side of the same shelf.
    e = err(g.add_txn, 0, {"kind": "buy", "customer_id": cid,
                           "trade": "silver", "item_id": sv,
                           "unit": "silver:925", "weight": 20, "purity": 925, "rate": 100_000,
                           "delivered": True})
    check("۱-۸ خرید نقره ثبت می‌شود", e is None, e)
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid,
                           "trade": "silver", "item_id": sv,
                           "unit": "silver:925", "weight": 5, "purity": 925, "rate": 110_000,
                           "delivered": True})
    check("۱-۹ فروش نقره ثبت می‌شود", e is None, e)
    check("۱-۱۰ قفسه بعد از خرید و فروش درست است (۱۰۶+۲۰−۵)",
          near(item(g, sv)["weight"], 121, 1e-6), item(g, sv).get("weight"))

    # نقره with no shelf row named is refused since 2026-09-05 — ورود means
    # the metal moved, so it has to move somewhere. What matters for THIS
    # regression is that the refusal is about the missing piece and not the
    # old «مشخص کن سکه/ارز/نقره‌اش کدام است», which used to reject every
    # single نقره entry for a question the form never asked.
    e = err(g.add_txn, 0, {"kind": "gold_in", "customer_id": cid,
                           "trade": "silver", "unit": "silver:925", "weight": 3, "purity": 925})
    check("۱-۱۱ نوع 925 قفسهٔ هم‌نوع را خودکار پیدا می‌کند",
          e is None and near(item(g, sv)["weight"], 124),
          (e, item(g, sv).get("weight")))
    e = err(g.add_txn, 0, {"kind": "gold_in", "customer_id": cid, "item_id": sv,
                           "trade": "silver", "weight": 3, "purity": 925})
    check("۱-۱۱ب انتخاب قطعهٔ 925 همان نوع را قطعی می‌کند", e is None, e)

    # …but it may not land on a shelf that is not silver.
    au = g.save_item(0, {"name": "دستبند", "cls": "gold", "purity": 750,
                         "weight": 50})
    e = err(g.add_txn, 0, {"kind": "gold_in", "customer_id": cid,
                           "trade": "silver", "item_id": au,
                           "unit": "silver:925", "weight": 3, "purity": 925})
    check("۱-۱۲ نقره روی قفسهٔ طلا نمی‌نشیند", e is not None, e)
    check("۱-۱۳ و قفسهٔ طلا دست‌نخورده می‌ماند",
          near(item(g, au)["weight"], 50, 1e-6), item(g, au).get("weight"))


def test_classification_unchanged():
    print("\n── ۱ب. سکه، ارز و بقیه دست‌نخورده ───────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "مشتری"})

    # An unclassified coin/currency entry still has to say WHICH.
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid,
                           "trade": "coin", "count": 2,
                           "unit_price": 10_000_000})
    check("۱ب-۱ سکه بدون مشخص‌کردن نوعش هنوز رد می‌شود", e is not None, e)
    check("۱ب-۲ و پیام خطا از «سکه یا ارز» می‌گوید",
          bool(e) and "سکه" in e and "ارز" in e, e)
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid,
                           "trade": "currency", "count": 2,
                           "unit_price": 900_000})
    check("۱ب-۳ ارز بدون مشخص‌کردن نوعش هنوز رد می‌شود", e is not None, e)

    coin = g.save_item(0, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.033,
                           "purity": 900, "count": 10})
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "trade": "coin",
                        "unit": "item:%d" % coin, "count": 2,
                        "unit_price": 25_000_000, "cash": True})
    row = dict(g.db().execute("SELECT trade,unit,pend,money FROM gs_txn "
                              "WHERE id=?", (tid,)).fetchone())
    check("۱ب-۴ فروش سکه هنوز trade=coin است", row["trade"] == "coin", row)
    check("۱ب-۵ و تعهدش به «عدد» شمرده می‌شود", near(row["pend"], -2), row)
    check("۱ب-۶ و پولش عوض نشده", near(row["money"], 50_000_000), row)

    # A coin item picked with no explicit trade is still classified as coin.
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid,
                        "unit": "item:%d" % coin, "count": 1,
                        "unit_price": 25_000_000, "cash": True})
    row = dict(g.db().execute("SELECT trade FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("۱ب-۷ سکه بدون trade هم سکه تشخیص داده می‌شود",
          row["trade"] == "coin", row)

    # A silver item picked with no explicit trade is now classified as silver.
    sv = g.save_item(0, {"name": "شمش نقره", "cls": "silver", "unit": "silver:999.9", "purity": 999.9,
                         "weight": 500})
    tid = g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "item_id": sv,
                        "weight": 10, "purity": 999})
    row = dict(g.db().execute("SELECT trade,unit FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("۱ب-۸ نقره بدون trade هم نقره تشخیص داده می‌شود",
          row["trade"] == "silver" and row["unit"] == "silver:999.9", row)

    # …and gold is still gold.
    au = g.save_item(0, {"name": "آبشده ۹۹۵", "cls": "melted", "purity": 995,
                         "weight": 100})
    tid = g.add_txn(0, {"kind": "gold_out", "customer_id": cid,
                        "trade": "melted", "item_id": au, "weight": 10,
                        "purity": 995})
    row = dict(g.db().execute("SELECT trade,unit,gold FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("۱ب-۹ آبشده هنوز به گرم ۷۵۰ روی دفتر طلا می‌رود",
          row["trade"] == "melted" and row["unit"] == ""
          and near(row["gold"], g.to750(10, 995), 1e-3), row)


# ── ۲. فروش بیشتر از موجودی سکه ────────────────────────────────────────────

def test_coin_oversell():
    print("\n── ۲. فروش بیشتر از موجودی سکه ──────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "خریدار"})
    coin = g.save_item(0, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.033,
                           "purity": 900, "count": 3, "unit_price": 10_000_000})
    unit = "item:%d" % coin

    # …within stock, delivered: exactly as before.
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "trade": "coin",
                        "unit": unit, "count": 2, "unit_price": 10_000_000,
                        "delivered": True})
    check("۲-۱ فروش تحویلی در حد موجودی ثبت می‌شود", bool(tid))
    check("۲-۲ و از قفسه کم می‌شود (۳ → ۱)",
          near(item(g, coin)["count"], 1), item(g, coin).get("count"))
    st = g.statement(0, cid)
    check("۲-۳ فروش تحویلی تعهد سکه نمی‌گذارد",
          near(st["pend"].get(unit, 0), 0), st["pend"])
    check("۲-۴ ولی پولش روی حساب مشتری می‌نشیند",
          near(st["money"], 20_000_000), st["money"])
    g.delete_txn(0, tid)
    check("۲-۵ حذفش قفسه را برمی‌گرداند",
          near(item(g, coin)["count"], 3), item(g, coin).get("count"))

    # …beyond stock WITH delivery: refused, and the refusal says what to do.
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid, "trade": "coin",
                           "unit": unit, "count": 5,
                           "unit_price": 10_000_000, "delivered": True})
    check("۲-۶ فروش تحویلیِ بیشتر از موجودی رد می‌شود", e is not None, e)
    check("۲-۷ و راه درستش («فروش پولی») را می‌گوید",
          bool(e) and "فروش پولی" in e, e)
    check("۲-۸ و موجودی واقعی را می‌گوید، نه عدد منفی",
          bool(e) and "۳" in e and "-" not in e, e)
    check("۲-۹ قفسه بعد از رد شدن دست‌نخورده است",
          near(item(g, coin)["count"], 3), item(g, coin).get("count"))

    # …beyond stock WITHOUT delivery: allowed, and it is a promise.
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "trade": "coin",
                        "unit": unit, "count": 5, "unit_price": 10_000_000,
                        "cash": True})
    check("۲-۱۰ فروش بدون تحویلِ بیشتر از موجودی ثبت می‌شود", bool(tid))
    check("۲-۱۱ و قفسه تکان نمی‌خورد (۳ می‌ماند)",
          near(item(g, coin)["count"], 3), item(g, coin).get("count"))
    check("۲-۱۲ قفسه هیچ‌وقت منفی نمی‌شود",
          item(g, coin)["count"] >= 0, item(g, coin).get("count"))
    st = g.statement(0, cid)
    check("۲-۱۳ ۵ عدد تعهدِ تحویل روی حساب مشتری می‌ماند",
          near(st["pend"].get(unit, 0), -5), st["pend"])
    check("۲-۱۴ و کل پول فروش هم درست ثبت شده",
          near(st["money"], 50_000_000), st["money"])

    # …and even with 5 already promised, a delivery of what IS there is fine.
    tid2 = g.add_txn(0, {"kind": "sell", "customer_id": cid, "trade": "coin",
                         "unit": unit, "count": 3, "unit_price": 10_000_000,
                         "delivered": True})
    check("۲-۱۵ تحویلِ آنچه واقعاً هست هنوز مجاز است", bool(tid2))
    check("۲-۱۶ و قفسه دقیقاً صفر می‌شود، نه منفی",
          near(item(g, coin)["count"], 0), item(g, coin).get("count"))
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid, "trade": "coin",
                           "unit": unit, "count": 1,
                           "unit_price": 10_000_000, "delivered": True})
    check("۲-۱۷ و یک عددِ تحویلیِ دیگر از قفسهٔ خالی رد می‌شود", e is not None, e)
    check("۲-۱۸ قفسه هنوز صفر است",
          near(item(g, coin)["count"], 0), item(g, coin).get("count"))

    # خرید unchanged.
    g.add_txn(0, {"kind": "buy", "customer_id": cid, "trade": "coin",
                  "unit": unit, "count": 4, "unit_price": 9_000_000,
                  "delivered": True})
    check("۲-۱۹ خرید تحویلی هنوز به قفسه اضافه می‌کند",
          near(item(g, coin)["count"], 4), item(g, coin).get("count"))
    g.add_txn(0, {"kind": "buy", "customer_id": cid, "trade": "coin",
                  "unit": unit, "count": 4, "unit_price": 9_000_000,
                  "cash": True})
    check("۲-۲۰ و خرید بدون تحویل هنوز به قفسه دست نمی‌زند",
          near(item(g, coin)["count"], 4), item(g, coin).get("count"))


def test_currency_guard_unchanged():
    print("\n── ۲ب. ارز و کالا مثل قبل محافظت می‌شوند ────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "صراف"})
    usd = g.save_item(0, {"name": "دلار", "cls": "currency", "count": 100,
                          "unit": "cur:USD", "unit_price": 900_000})
    unit = "cur:USD"
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid,
                           "trade": "currency", "unit": unit, "count": 150,
                           "unit_price": 900_000, "cash": True})
    check("۲ب-۱ فروش پولی ارز بیشتر از موجودی مجاز است", e is None, e)
    check("۲ب-۲ و موجودی ارز دست‌نخورده است",
          near(item(g, usd)["count"], 100), item(g, usd).get("count"))
    e = err(g.add_txn, 0, {"kind": "sell", "customer_id": cid,
                           "trade": "currency", "unit": unit, "count": 150,
                           "unit_price": 900_000, "delivered": True})
    check("۲ب-۳ فروش تحویلیِ ارزِ بیشتر از موجودی هم رد می‌شود", e is not None, e)
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid,
                        "trade": "currency", "unit": unit, "count": 40,
                        "unit_price": 900_000, "delivered": True})
    check("۲ب-۴ ولی فروش در حد موجودی عادی ثبت می‌شود", bool(tid))
    check("۲ب-۵ و ۴۰ تا از دلارها کم می‌شود",
          near(item(g, usd)["count"], 60), item(g, usd).get("count"))


# ── ۳. تبدیل سکه به وزن طلا ────────────────────────────────────────────────

def _parsian_shop(g, owed):
    """A shop with a PRICED پارسیان ۶۰۰ سوت and a stamped rate for today.

    The price is the whole point of the fixture: the conversion used to read
    it, turn the equivalent weight into money at it, and book that money.
    """
    cid = g.save_customer(0, {"name": "رضا"})
    g.save_bank(0, {"name": "بانک ملت", "opening": 20_000_000})
    coin = g.save_item(0, {"name": "پارسیان ۶۰۰ سوت", "cls": "coin",
                           "weight": 0.600, "purity": 750,
                           "unit_price": 40_000_000, "coin_market": ""})
    g.save_settings(0, {"gram18": 70_000_000})
    g.save_rate(0, {"gram18": 70_000_000,
                    "coins": {"item:%d" % coin: 40_000_000}})
    unit = "item:%d" % coin
    g.add_txn(0, {"kind": "adjust", "customer_id": cid, "unit": unit,
                  "count": owed, "weight": abs(owed), "purity": 1000})
    return cid, coin, unit


def test_coin_to_weight_money_invariant():
    print("\n── ۳. تبدیل سکه به وزن طلا ──────────────────────────────")
    g = fresh()
    cid, coin, unit = _parsian_shop(g, +1)

    before = g.statement(0, cid)
    money_before = before["money"]
    banks_before = {b["id"]: b["balance"] for b in g.bank_balances(0)}
    rows_before = len(list(g.db().execute("SELECT id FROM gs_txn")))
    check("۳-۱ قبل از تبدیل: ۱ سکه بدهکار", near(before["pend"][unit], 1))
    check("۳-۲ قبل از تبدیل: وزن صفر", near(before["gold"], 0))

    tid = g.convert_coin_to_gold(0, {"customer_id": cid, "item_id": coin,
                                     "count": 1})
    after = g.statement(0, cid)

    check("۳-۳ پول مشتری مو نمی‌خورد (before == after)",
          after["money"] == money_before, (money_before, after["money"]))
    check("۳-۴ تعهد سکه دقیقاً به اندازهٔ تبدیل کم می‌شود",
          near(after["pend"].get(unit, 0.0), 0), after["pend"])
    check("۳-۵ وزن دقیقاً ۰٫۶۰۰ گرم می‌شود (۶۰۰ سوت)",
          after["gold"] == 0.600, after["gold"])
    check("۳-۶ جهت بدهکاری حفظ می‌شود (مشتری بدهکارِ وزن)",
          after["gold"] > 0, after["gold"])
    check("۳-۷ بانک‌ها تکان نمی‌خورند",
          {b["id"]: b["balance"] for b in g.bank_balances(0)} == banks_before)
    check("۳-۸ قفسهٔ سکه تکان نمی‌خورد",
          near(item(g, coin)["count"], 0), item(g, coin).get("count"))

    # …and the row itself must carry no money at all.
    row = dict(g.db().execute(
        "SELECT kind,mode,trade,unit,count,money,gold,pend,total,rate,"
        "gold_value,title FROM gs_txn WHERE id=?", (tid,)).fetchone())
    check("۳-۹ ردیف تبدیل هیچ پولی حمل نمی‌کند",
          near(row["money"], 0) and near(row["total"], 0)
          and near(row["gold_value"], 0), row)
    check("۳-۱۰ و هیچ نرخی رویش فریز نشده", near(row["rate"], 0), row)
    check("۳-۱۱ و وزنش دقیقاً ۰٫۶۰۰ است", row["gold"] == 0.600, row)
    check("۳-۱۲ و تعهد سکه‌اش دقیقاً −۱ است", near(row["pend"], -1), row)
    check("۳-۱۳ ردیف تاریخچه با نشانِ «to_gold» ثبت می‌شود",
          row["kind"] == "settle" and row["mode"] == "to_gold", row)
    check("۳-۱۴ و شرحش تبدیل را می‌گوید، نه تسویه",
          "تبدیل" in (row["title"] or "") and "پول" not in (row["title"] or ""),
          row["title"])

    # Exactly one row, and no money row beside it.
    rows_after = list(g.db().execute("SELECT id,kind,money FROM gs_txn"))
    check("۳-۱۵ فقط یک ردیف اضافه شده", len(rows_after) == rows_before + 1,
          len(rows_after))
    check("۳-۱۶ و هیچ ردیف پولی (دریافت/پرداخت) ساخته نشده",
          not any(r["kind"] in ("money_in", "money_out", "income", "expense")
                  for r in rows_after),
          [dict(r) for r in rows_after])


def test_coin_to_weight_no_price_lookup():
    print("\n── ۳ب. هیچ قیمتی خوانده نمی‌شود ─────────────────────────")
    g = fresh()
    cid, coin, unit = _parsian_shop(g, +1)

    calls = []
    real_unit_price_of, real_rate_for = g.unit_price_of, g.rate_for

    def boom_price(*a, **kw):
        calls.append("unit_price_of")
        raise AssertionError("قیمت نباید خوانده شود")

    def boom_rate(*a, **kw):
        calls.append("rate_for")
        raise AssertionError("نرخ نباید خوانده شود")

    g.unit_price_of, g.rate_for = boom_price, boom_rate
    try:
        tid = g.convert_coin_to_gold(0, {"customer_id": cid, "item_id": coin,
                                         "count": 1})
        blew = None
    except Exception as exc:            # noqa: BLE001 — that IS the assertion
        tid, blew = None, str(exc)
    finally:
        g.unit_price_of, g.rate_for = real_unit_price_of, real_rate_for

    check("۳ب-۱ تبدیل بدون هیچ قیمت‌خوانی انجام می‌شود", blew is None, blew)
    check("۳ب-۲ نه unit_price_of صدا زده شد و نه rate_for", calls == [], calls)
    check("۳ب-۳ و نتیجه همان ۰٫۶۰۰ گرم است",
          bool(tid) and g.statement(0, cid)["gold"] == 0.600)


def test_coin_to_weight_creditor_direction():
    print("\n── ۳ج. جهت معکوس: ما بدهکار سکه‌ایم ─────────────────────")
    g = fresh()
    cid, coin, unit = _parsian_shop(g, -1)
    before = g.statement(0, cid)
    check("۳ج-۱ قبل: مشتری طلبکارِ ۱ سکه است", near(before["pend"][unit], -1))
    money_before = before["money"]

    g.convert_coin_to_gold(0, {"customer_id": cid, "item_id": coin,
                               "count": 1})
    after = g.statement(0, cid)
    check("۳ج-۲ پول مو نمی‌خورد", after["money"] == money_before,
          (money_before, after["money"]))
    check("۳ج-۳ تعهد سکه بسته می‌شود",
          near(after["pend"].get(unit, 0.0), 0), after["pend"])
    check("۳ج-۴ و وزن دقیقاً −۰٫۶۰۰ می‌شود (ما بدهکارِ وزن)",
          after["gold"] == -0.600, after["gold"])


def test_coin_to_weight_partial_and_multiples():
    print("\n── ۳د. تبدیل بخشی و چندتایی ─────────────────────────────")
    g = fresh()
    cid, coin, unit = _parsian_shop(g, +3)
    money_before = g.statement(0, cid)["money"]

    g.convert_coin_to_gold(0, {"customer_id": cid, "item_id": coin,
                               "count": 1})
    mid = g.statement(0, cid)
    check("۳د-۱ ۲ سکه باقی می‌ماند", near(mid["pend"].get(unit, 0), 2),
          mid["pend"])
    check("۳د-۲ وزن دقیقاً یک سکه است", mid["gold"] == 0.600, mid["gold"])
    check("۳د-۳ پول هنوز دست‌نخورده", mid["money"] == money_before)

    g.convert_coin_to_gold(0, {"customer_id": cid, "item_id": coin,
                               "count": 2})
    end = g.statement(0, cid)
    check("۳د-۴ بقیه هم بسته می‌شود", near(end["pend"].get(unit, 0), 0),
          end["pend"])
    check("۳د-۵ وزن جمعاً ۱٫۸۰۰ گرم (۳ × ۰٫۶۰۰)", end["gold"] == 1.800,
          end["gold"])
    check("۳د-۶ و پول تا آخر دست‌نخورده", end["money"] == money_before)

    e = err(g.convert_coin_to_gold, 0, {"customer_id": cid, "item_id": coin,
                                        "count": 1})
    check("۳د-۷ تبدیلِ بیشتر از مانده رد می‌شود", e is not None, e)


def test_coin_to_weight_other_coins():
    print("\n── ۳ه. هر سکه‌ای با وزن ثبت‌شده، نه فقط پارسیان ─────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "حسین"})
    emami = g.save_item(0, {"name": "تمام امامی", "cls": "coin",
                            "weight": 8.133, "purity": 900,
                            "unit_price": 900_000_000})
    unit = "item:%d" % emami
    g.save_rate(0, {"gram18": 70_000_000, "coins": {unit: 900_000_000}})
    g.add_txn(0, {"kind": "adjust", "customer_id": cid, "unit": unit,
                  "count": 2, "weight": 2, "purity": 1000})
    money_before = g.statement(0, cid)["money"]
    g.convert_coin_to_gold(0, {"customer_id": cid, "item_id": emami,
                               "count": 2})
    st = g.statement(0, cid)
    # Rounded ONCE, on the whole parcel. This used to be
    # `round(to750(8.133, 900) * 2, 3)` — a per-coin weight put through the
    # milligram and then multiplied — which answered ۱۹٫۵۲۰ for a parcel that
    # holds ۱۹٫۵۱۹. See [[gold-three-decimals]]: the milligram is where a
    # weight STOPS, not a place to pass an intermediate result through.
    want = round(g.to750_exact(8.133 * 2, 900), 3)
    check("۳ه-۱ وزن = وزنِ ذاتی سکه × تعداد", near(st["gold"], want, 1e-9),
          (st["gold"], want))
    check("۳ه-۲ پول دست‌نخورده", st["money"] == money_before)
    check("۳ه-۳ تعهد سکه بسته شد", near(st["pend"].get(unit, 0), 0))


def test_conversion_reversible():
    print("\n── ۳و. حذف تبدیل، همه‌چیز را برمی‌گرداند ────────────────")
    g = fresh()
    cid, coin, unit = _parsian_shop(g, +2)
    money_before = g.statement(0, cid)["money"]
    tid = g.convert_coin_to_gold(0, {"customer_id": cid, "item_id": coin,
                                     "count": 2})
    g.delete_txn(0, tid)
    st = g.statement(0, cid)
    check("۳و-۱ سکه‌ها برمی‌گردند", near(st["pend"].get(unit, 0), 2), st["pend"])
    check("۳و-۲ وزن صفر می‌شود", near(st["gold"], 0), st["gold"])
    check("۳و-۳ و پول همان است که بود", st["money"] == money_before)


def main():
    test_silver()
    test_classification_unchanged()
    test_coin_oversell()
    test_currency_guard_unchanged()
    test_coin_to_weight_money_invariant()
    test_coin_to_weight_no_price_lookup()
    test_coin_to_weight_creditor_direction()
    test_coin_to_weight_partial_and_multiples()
    test_coin_to_weight_other_coins()
    test_conversion_reversible()

    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    if FAIL:
        for f in FAIL:
            print("   ✗ " + f)
        sys.exit(1)


if __name__ == "__main__":
    main()
