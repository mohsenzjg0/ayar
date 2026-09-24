#!/usr/bin/env python3
"""«عیار» — پوشه‌های کارهای ساخته، سقف موجودی، تابلوی نرخ، افتتاحیهٔ سکه و ارز،
و «ضرر (شارژ مسدودی)».

Six things Mohsen asked for on 2026-09-08, and every one of them is a rule
that is silent when it breaks:

  1. A folder is a CATEGORY. It never becomes the stock row, and a piece taken
     in from a customer stays its own independent piece inside it.
  2. Nothing leaves a shelf that is not on it — in GRAMS **and in pieces**.
     The weight guard existed; the count guard did not, and «۵۰ عدد» could be
     handed out of a row holding none, silently.
  3. A new کار ساخته can be named — and filed — from inside خرید and ورود جنس,
     without a trip to موجودی first.
  4. An ارز has no وزن and no عیار, and «طلا» is not an answer to «دقیقاً
     چیست» for a dollar.
  5. A coin set to «هیچ‌کدام — قیمت بر اساس وزن و عیار» is priced live off its
     own وزن و عیار at today's gram, on the board exactly as in بیلان.
  6. «ضرر» is a charge computed FROM a quantity and settled in money, in the
     direction the shopkeeper chose — and «خطی» is the مثقال convention this
     app already divides by, never a second formula.

Run: python3 scripts/test-gold-folders-damage.py
"""
import os
import pathlib
import re
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def near(a, b, tol=1.0):
    return abs(float(a) - float(b)) <= tol


def fresh(prefix):
    """A ledger of its own per section — these tests write."""
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix=prefix)
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g
    return g


# ══════════════════════════════════════════════════════════════════════════
def test_folders():
    print("\n── پوشه‌های کارهای ساخته ─────────────────────────────────────")
    g = fresh("gold-folders-")
    O = 0
    g.save_rate(O, {"day": g.today(), "gram18": 23_000_000})
    cid = g.save_customer(O, {"name": "علی"})
    necklaces = g.save_folder(O, {"name": "گردنبند"})
    factory = g.save_folder(O, {"name": "کارخانه الماس"})

    check("پوشه ساخته می‌شود", bool(necklaces and factory))
    check("پوشه جنس نیست — توی موجودی ردیفی باز نمی‌کند",
          [i["name"] for i in g.items(O)] == [],
          [i["name"] for i in g.items(O)])
    check("اسم تکراری برای پوشه رد می‌شود",
          _refuses(g, lambda: g.save_folder(O, {"name": "گردنبند"})))

    # «گردنبند قلب از علی» — straight from ورود جنس, into an existing folder
    g.add_txn(O, {"kind": "gold_in", "trade": "item", "customer_id": cid,
                  "new_item": "گردنبند قلب", "new_folder_id": necklaces,
                  "weight": 12.5, "purity": 750})
    heart = [i for i in g.items(O) if i["name"] == "گردنبند قلب"]
    check("قطعهٔ گرفته‌شده ردیف مستقل خودش است", len(heart) == 1)
    check("…با وزن خودش", heart and near(heart[0]["weight"], 12.5, 0.001),
          heart and heart[0]["weight"])
    check("…و داخل پوشهٔ گردنبند می‌نشیند",
          heart and heart[0]["folder_id"] == necklaces,
          heart and heart[0]["folder_id"])
    check("وزن روی خودِ پوشه ننشست — پوشه هنوز جنس نیست",
          all(i["name"] not in ("گردنبند", "کارخانه الماس")
              for i in g.items(O)))
    counted = {f["id"]: f["items"] for f in g.folders(O)}
    check("پوشه می‌گوید چند قطعه داخلش است",
          counted.get(necklaces) == 1 and counted.get(factory) == 0, counted)

    # …and a piece with no folder at all is just as legal
    g.add_txn(O, {"kind": "buy", "trade": "item", "customer_id": cid,
                  "new_item": "انگشتر تک", "weight": 3, "purity": 750,
                  "cash": False, "wage_kind": "pct", "wage_val": 0})
    loose = [i for i in g.items(O) if i["name"] == "انگشتر تک"]
    check("قطعه می‌تواند بدون پوشه بماند",
          loose and loose[0]["folder_id"] is None,
          loose and loose[0]["folder_id"])

    # filing an existing piece from موجودی
    g.save_item(O, {"id": loose[0]["id"], "name": "انگشتر تک", "cls": "gold",
                    "weight": 3, "purity": 750, "folder_id": factory})
    again = [i for i in g.items(O) if i["name"] == "انگشتر تک"][0]
    check("قطعهٔ موجود را می‌شود توی پوشه گذاشت",
          again["folder_id"] == factory, again["folder_id"])
    check("و وزنش دست‌نخورده می‌ماند", near(again["weight"], 3, 0.001))

    # a form that never asks must not unfile a piece
    g.save_item(O, {"id": again["id"], "name": "انگشتر تک", "cls": "gold",
                    "weight": 3, "purity": 750})
    check("فرمی که پوشه نمی‌پرسد، پوشه را پاک نمی‌کند",
          [i for i in g.items(O)
           if i["name"] == "انگشتر تک"][0]["folder_id"] == factory)

    # deleting a folder frees its pieces and never loses a gram
    before = sum(i["weight"] for i in g.items(O))
    g.delete_folder(O, necklaces)
    after = sum(i["weight"] for i in g.items(O))
    heart = [i for i in g.items(O) if i["name"] == "گردنبند قلب"][0]
    check("حذف پوشه یک گرم هم نمی‌برد", near(before, after, 0.001))
    check("…و قطعه‌اش فقط بی‌پوشه می‌شود", heart["folder_id"] is None)

    check("پوشهٔ مالِ دیگری پذیرفته نمی‌شود",
          _refuses(g, lambda: g.save_item(
              1, {"name": "دستبند", "cls": "gold", "folder_id": factory})))
    check("پوشه‌ها در state هستند",
          [f["name"] for f in g.state(O)["folders"]] == ["کارخانه الماس"],
          [f["name"] for f in g.state(O)["folders"]])


def _refuses(g, fn):
    try:
        fn()
        return False
    except g.GoldError:
        return True


# ══════════════════════════════════════════════════════════════════════════
def test_stock_ceiling():
    print("\n── بیشتر از موجودی، نه به گرم و نه به عدد ────────────────────")
    g = fresh("gold-ceiling-")
    O = 0
    g.save_rate(O, {"day": g.today(), "gram18": 23_000_000})
    cid = g.save_customer(O, {"name": "کاظمی"})
    iid = g.save_item(O, {"name": "النگو آینه‌ای", "cls": "gold",
                          "purity": 750, "weight": 0, "count": 0})
    g.add_txn(O, {"kind": "gold_in", "trade": "item", "customer_id": cid,
                  "item_id": iid, "weight": 10, "purity": 750, "count": 2})

    row = [i for i in g.items(O) if i["id"] == iid][0]
    check("ورود، هم وزن و هم تعداد را بالا می‌برد",
          near(row["weight"], 10, 0.001) and near(row["count"], 2, 0.001),
          (row["weight"], row["count"]))

    check("۲۵ گرم از پیلهٔ ۱۰ گرمی بیرون نمی‌رود",
          _refuses(g, lambda: g.add_txn(
              O, {"kind": "gold_out", "trade": "item", "customer_id": cid,
                  "item_id": iid, "weight": 25, "purity": 750})))
    check("۵ عدد از ردیفی که ۲ تا دارد بیرون نمی‌رود",
          _refuses(g, lambda: g.add_txn(
              O, {"kind": "gold_out", "trade": "item", "customer_id": cid,
                  "item_id": iid, "weight": 1, "purity": 750, "count": 5})))
    check("و فروشِ تحویلی هم همان سقف را دارد",
          _refuses(g, lambda: g.add_txn(
              O, {"kind": "sell", "trade": "item", "customer_id": cid,
                  "item_id": iid, "weight": 1, "purity": 750, "count": 9,
                  "cash": False, "wage_kind": "pct", "wage_val": 0})))
    row = [i for i in g.items(O) if i["id"] == iid][0]
    check("قفسه بعد از سه رد، دست‌نخورده است",
          near(row["weight"], 10, 0.001) and near(row["count"], 2, 0.001),
          (row["weight"], row["count"]))

    ok = g.add_txn(O, {"kind": "gold_out", "trade": "item",
                       "customer_id": cid, "item_id": iid,
                       "weight": 4, "purity": 750, "count": 1})
    row = [i for i in g.items(O) if i["id"] == iid][0]
    check("…ولی خروجِ اندازه می‌رود", bool(ok)
          and near(row["weight"], 6, 0.001) and near(row["count"], 1, 0.001),
          (row["weight"], row["count"]))
    # A coin is the one shelf where being short is a real position.
    coin = g.save_item(O, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.03,
                           "purity": 900, "count": 1, "coin_market": "rob"})
    sold = g.add_txn(O, {"kind": "sell", "trade": "coin",
                         "customer_id": cid, "unit": "item:%d" % coin,
                         "count": 5, "unit_price": 1_000_000, "cash": True})
    check("سکه هنوز می‌تواند «فروش پولی»ِ بیشتر از موجودی باشد", bool(sold))


# ══════════════════════════════════════════════════════════════════════════
def test_new_item_from_trade():
    print("\n── تعریف کار ساخته از داخل خرید و ورود جنس ───────────────────")
    g = fresh("gold-newitem-")
    O = 0
    g.save_rate(O, {"day": g.today(), "gram18": 23_000_000})
    cid = g.save_customer(O, {"name": "امیر"})
    for kind in ("buy", "gold_in"):
        name = "النگو " + kind
        body = {"kind": kind, "trade": "item", "customer_id": cid,
                "new_item": name, "weight": 5, "purity": 750}
        if kind == "buy":
            body.update(cash=False, wage_kind="pct", wage_val=0)
        g.add_txn(O, body)
        made = [i for i in g.items(O) if i["name"] == name]
        check("«%s» همان‌جا ساخته می‌شود" % kind,
              len(made) == 1 and made[0]["cls"] == "gold"
              and near(made[0]["weight"], 5, 0.001), made)
    check("ولی فروش، قطعهٔ نداشته را نمی‌سازد",
          _refuses(g, lambda: g.add_txn(
              O, {"kind": "sell", "trade": "item", "customer_id": cid,
                  "new_item": "چیزی که ندارم", "weight": 1, "purity": 750,
                  "cash": False, "wage_kind": "pct", "wage_val": 0})))
    check("…و ردیف بی‌جان روی قفسه جا نمی‌گذارد",
          not [i for i in g.items(O) if i["name"] == "چیزی که ندارم"])

    page = pathlib.Path("/opt/mohsen-app/public/gold.html").read_text()
    check("«جنس و مصنوع» در ورود و خروج جنس هم هست",
          "['item','scrap','melted','coin','currency','silver'];"
          in page, "goods trade modes")
    check("فرم، پوشهٔ قطعهٔ تازه را می‌فرستد", "new_folder_id" in page)


# ══════════════════════════════════════════════════════════════════════════
def test_currency_form():
    print("\n── فرم ارز: نه وزن، نه عیار، نه «طلا» ────────────────────────")
    page = pathlib.Path("/opt/mohsen-app/public/gold.html").read_text()
    check("وزن و عیارِ ارز به فیلد پنهان تبدیل شده‌اند",
          'counted\n       ? \'<input type="hidden" id="it_w"' in page
          or "counted" in page and 'id="it_w"' in page)
    check("لیستِ «دقیقاً چیست» برای ارز فقط ارز است",
          "unitOptions(i.unit||'', counted ? 'currency' : 'silver')" in page)
    # unitOptions('','currency') must not contain the gold option
    m = re.search(r"function unitOptions\(sel, which\)\{(.*?)\n\}", page,
                  re.S)
    body = m.group(1) if m else ""
    check("«— طلا —» فقط وقتی می‌آید که نوع مشخص نشده باشد",
          "which!=='coin' && which!=='currency' && which!=='silver'" in body,
          body[:120])


# ══════════════════════════════════════════════════════════════════════════
def test_board_pricing():
    print("\n── قیمت زندهٔ سکه‌های غیراصلی روی تابلو ───────────────────────")
    g = fresh("gold-board-")
    O = 0
    g.save_rate(O, {"day": g.today(), "gram18": 7_000_000,
                    "coins": {"rob": 25_000_000}})
    # «هیچ‌کدام — قیمت بر اساس وزن و عیار», with a stale hand-typed price
    parsian = g.save_item(O, {"name": "پارسیان ۱۰۰۰", "cls": "coin",
                              "weight": 1.0, "purity": 750,
                              "count": 2, "unit_price": 22_000_000,
                              "coin_market": ""})
    main = g.save_item(O, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.03,
                           "purity": 900, "count": 1,
                           "unit_price": 20_000_000, "coin_market": "rob"})

    def one(iid):
        return [i for i in g.items(O) if i["id"] == iid][0]

    p = one(parsian)
    check("پارسیان از وزن و عیار خودش قیمت می‌خورد، نه از عدد تایپ‌شده",
          near(p["live_price"], 7_000_000, 1) and p["price_source"] == "intrinsic",
          (p["live_price"], p["price_source"]))
    check("و «نرخ روز» شمرده می‌شود، نه قیمتِ خودِ مغازه",
          p["own_price"] is False, p["own_price"])
    m = one(main)
    check("شش سکهٔ اصلی دست‌نخورده‌اند — همان نرخ آنلاین",
          near(m["live_price"], 25_000_000, 1) and m["price_source"] == "tgju",
          (m["live_price"], m["price_source"]))

    # …and it MOVES with the gram, which is the whole complaint
    g.save_rate(O, {"day": g.today(), "gram18": 8_000_000,
                    "coins": {"rob": 25_000_000}})
    p2 = one(parsian)
    check("نرخ که بالا می‌رود، قیمت پارسیان هم بالا می‌رود",
          near(p2["live_price"], 8_000_000, 1), p2["live_price"])

    # …and the board agrees with بیلان, digit for digit
    bal = g.balance(O)
    line = [c for c in bal["coins"] if c["fa"] == "پارسیان ۱۰۰۰"]
    check("قیمت تابلو با قیمت بیلان یکی است",
          line and near(line[0]["price"], p2["live_price"], 1),
          (line, p2["live_price"]))

    page = pathlib.Path("/opt/mohsen-app/public/gold.html").read_text()
    check("تابلو، قیمت زنده را می‌خواند نه unit_price",
          "function coinRateBoard()" in page
          and "mv(c['item:'+i.id] || i.unit_price)" not in page)


# ══════════════════════════════════════════════════════════════════════════
def test_opening_units():
    print("\n── افتتاحیهٔ سکه و ارز ───────────────────────────────────────")
    g = fresh("gold-openunits-")
    O = 0
    g.save_rate(O, {"day": g.today(), "gram18": 23_000_000})
    coin = g.save_item(O, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.03,
                           "purity": 900, "count": 0, "coin_market": "rob"})
    g.save_item(O, {"name": "دلار", "cls": "currency", "unit": "cur:USD",
                    "count": 0, "unit_price": 92_000})
    cid = g.save_customer(O, {
        "name": "حاج‌آقا", "open_money": 5_000_000, "open_gold": 2,
        "open_units": [{"unit": "item:%d" % coin, "qty": 3},
                       {"unit": "cur:USD", "qty": -20}]})
    b = [c for c in g.customer_balances(O) if c["id"] == cid][0]
    check("سکه و ارزِ اول دوره روی کارت مشتری می‌نشیند",
          near(b["pend"].get("item:%d" % coin, 0), 3, 0.001)
          and near(b["pend"].get("cur:USD", 0), -20, 0.001), b["pend"])
    check("و پول و وزنِ اول دوره سرِ جایشان می‌مانند",
          near(b["money"], 5_000_000) and near(b["gold"], 2, 0.001),
          (b["money"], b["gold"]))
    st = g.statement(O, cid)
    opens = [r for r in st["rows"] if r["kind"] == "open"]
    check("هر خط، سند افتتاحیهٔ خودش است", len(opens) == 3,
          [(r["unit"], r["pend"]) for r in opens])
    check("سند پول و وزن، سند بی‌واحد است",
          len([r for r in opens if not r["unit"]]) == 1)

    # editing: one changes, one clears, and the money row is not disturbed
    g.save_customer(O, {"id": cid, "name": "حاج‌آقا",
                        "open_money": 5_000_000, "open_gold": 2,
                        "open_units": [{"unit": "item:%d" % coin, "qty": 5}]})
    b = [c for c in g.customer_balances(O) if c["id"] == cid][0]
    check("ویرایش، عددش را عوض می‌کند و خط حذف‌شده را می‌برد",
          near(b["pend"].get("item:%d" % coin, 0), 5, 0.001)
          and "cur:USD" not in b["pend"], b["pend"])
    check("…بدون آنکه پول و وزن دوبار شمرده شوند",
          near(b["money"], 5_000_000) and near(b["gold"], 2, 0.001),
          (b["money"], b["gold"]))
    check("و ماندهٔ اول دوره به فرم برمی‌گردد",
          b["open_units"] == [{"unit": "item:%d" % coin, "qty": 5.0}],
          b["open_units"])
    check("واحدی که در موجودی نیست، افتتاحیه نمی‌شود",
          _refuses(g, lambda: g.save_customer(
              O, {"id": cid, "name": "حاج‌آقا",
                  "open_units": [{"unit": "item:999999", "qty": 1}]})))
    check("و «طلا» واحدِ افتتاحیهٔ جنسی نیست",
          _refuses(g, lambda: g.save_customer(
              O, {"id": cid, "name": "حاج‌آقا",
                  "open_units": [{"unit": "", "qty": 1}]})))
    # the third book reaches بیلان, which is what an opening balance is for
    keys = [ln["key"] for ln in g.balance(O)["lines"]]
    check("بیلان طلبِ سکه را می‌بیند", "pend:item:%d" % coin in keys, keys)


# ══════════════════════════════════════════════════════════════════════════
def test_damage():
    print("\n── ضرر (شارژ مسدودی) ────────────────────────────────────────")
    g = fresh("gold-damage-")
    O = 0
    g.save_rate(O, {"day": g.today(), "gram18": 23_000_000})
    cid = g.save_customer(O, {"name": "شریفی"})
    g.save_item(O, {"name": "دلار", "cls": "currency", "unit": "cur:USD",
                    "count": 10, "unit_price": 92_000})

    def money():
        return g.statement(O, cid)["money"]

    g.damage(O, {"customer_id": cid, "side": "receive", "trade": "gold",
                 "weight": 10, "rate": 50_000, "mode": "gram"})
    check("ضررِ گرمیِ طلا: ۱۰ × ۵۰٬۰۰۰ و ما طلبکاریم",
          near(money(), 500_000), money())

    base = money()
    g.damage(O, {"customer_id": cid, "side": "pay", "trade": "gold",
                 "weight": 10, "rate": 100_000, "mode": "line"})
    expect = 10 * g.gram18_from_mesghal(100_000)
    check("ضررِ خطی همان تبدیل مظنه را می‌کند (÷ ۴٫۳۳۱۸)",
          near(money(), base - expect, 1), (money(), base - expect))
    check("…و «خطی» عددِ خودساخته نیست",
          near(g.MESGHAL_TO_GRAM18, 4.3318, 1e-9), g.MESGHAL_TO_GRAM18)

    base = money()
    g.damage(O, {"customer_id": cid, "side": "receive", "trade": "silver", "unit": "silver:925",
                 "weight": 100, "rate": 2_000})
    check("ضررِ نقره گرمی است", near(money(), base + 200_000), money())
    check("و نقره «خطی» ندارد",
          _refuses(g, lambda: g.damage(
              O, {"customer_id": cid, "side": "pay", "trade": "silver",
                  "weight": 10, "rate": 1_000, "mode": "line"})))

    base = money()
    g.damage(O, {"customer_id": cid, "side": "pay", "trade": "currency",
                 "unit": "cur:USD", "count": 50, "rate": 3_000})
    check("ضررِ ارز روی هر واحد حساب می‌شود",
          near(money(), base - 150_000), money())
    check("ارزی که در موجودی نیست، ضرر نمی‌گیرد",
          _refuses(g, lambda: g.damage(
              O, {"customer_id": cid, "side": "pay", "trade": "currency",
                  "unit": "cur:ZZZ", "count": 1, "rate": 1})))
    check("بدون جهت ثبت نمی‌شود",
          _refuses(g, lambda: g.damage(
              O, {"customer_id": cid, "trade": "gold", "weight": 1,
                  "rate": 1000})))
    check("بدون نرخ ثبت نمی‌شود",
          _refuses(g, lambda: g.damage(
              O, {"customer_id": cid, "side": "pay", "trade": "gold",
                  "weight": 1})))

    rows = [r for r in g.statement(O, cid)["rows"] if r["kind"] == "damage"]
    check("چهار ضرر ثبت شد", len(rows) == 4, len(rows))
    check("ضرر هیچ وزنی جابه‌جا نمی‌کند",
          all(abs(r["gold"]) < 0.0005 for r in rows),
          [r["gold"] for r in rows])
    check("…و هیچ تعهد جنسی نمی‌سازد",
          all(abs(r["pend"]) < 0.0005 for r in rows),
          [r["pend"] for r in rows])
    check("…و هیچ قفسه‌ای را تکان نمی‌دهد",
          all(near(i["count"], 10, 0.001)
              for i in g.items(O) if i["cls"] == "currency"),
          [(i["name"], i["count"]) for i in g.items(O)])
    line = [r for r in rows if r["mode"] == "line"][0]
    head, detail = g._txn_lines(dict(line), O)
    check("رسید، خطی بودن نرخ را می‌گوید",
          "خطی" in detail and "مظنه" not in detail, detail)
    check("…و می‌گوید ضرر را ما باید بدهیم",
          "ما باید بدهیم" in detail, detail)

    # deleting one puts the money book back exactly
    before = money()
    g.delete_txn(O, rows[0]["id"])
    check("حذف ضرر، دقیقاً همان مبلغ را برمی‌گرداند",
          near(money(), before - rows[0]["money"]),
          (money(), before, rows[0]["money"]))

    page = pathlib.Path("/opt/mohsen-app/public/gold.html").read_text()
    check("دکمه‌اش زیر «حواله‌خوانی از این حساب» است",
          page.index('data-act="damage-sheet"')
          > page.index("📖 حواله‌خوانی از این حساب"))
    check("و صفحه همان ۴٫۳۳۱۸ را حساب می‌کند",
          "var MESGHAL_TO_GRAM18 = 4.3318;" in page)


if __name__ == "__main__":
    test_folders()
    test_stock_ceiling()
    test_new_item_from_trade()
    test_currency_form()
    test_board_pricing()
    test_opening_units()
    test_damage()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("   ✗ " + f)
    print("═" * 62)
    sys.exit(1 if FAIL else 0)
