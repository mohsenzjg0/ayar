#!/usr/bin/env python3
"""«عیار» gold-shop module: ledger arithmetic, HTTP surface, and isolation.

Two things are worth testing here and everything else is decoration:

  1. The SIGNS. A dual-ledger system with a flipped sign still balances — it is
     just wrong about who owes whom, and it stays wrong quietly. Every kind of
     entry is asserted against both books here.
  2. The ISOLATION. This module is temporary by design, so the test proves it
     writes ONLY to its own database and that wiping it leaves the rest of the
     system's data byte-for-byte untouched.

Run: python3 scripts/test-gold-shop.py
"""
import json
import os
import pathlib
import re
import sys
import tempfile
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")
# In-process fixtures sign up in one step, the same switch every isolated
# server gets (see _test_server_harness); verification itself is pinned by
# scripts/test-ayar-email-verify.py.
os.environ["AYAR_EMAIL_VERIFY_OFF"] = "1"

from _test_server_harness import IsolatedServer, post_as   # noqa: E402
from _gold_demo_fixture import seed_isolated               # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (("  → " + str(detail))
                                                 if (detail and not cond) else ""))
    return bool(cond)


def near(a, b, tol=1.0):
    return abs(float(a) - float(b)) <= tol


# ══════════════════════════════════════════════════════════════════════════
# Part 1 — the arithmetic, straight against the module
# ══════════════════════════════════════════════════════════════════════════
def test_math():
    print("\n── حساب و کتاب ───────────────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-math-")
    import gold_shop as g

    check("عیار ۹۰۰ به ۷۵۰ تبدیل می‌شود", near(g.to750(10, 900), 12, 0.001),
          g.to750(10, 900))
    check("عیار ۷۵۰ خودش می‌ماند", near(g.to750(10, 750), 10, 0.001))
    check("مظنه به گرم ۱۸ عیار", near(g.gram18_from_mesghal(32_275_000),
                                      7_450_713, 5))
    check("گرم به مظنه برمی‌گردد",
          near(g.mesghal_from_gram18(g.gram18_from_mesghal(32_275_000)),
               32_275_000, 5))

    # The tax rule that generic software gets wrong.
    inv = g.invoice(10, 750, 7_450_000, "pct", 12, 7, 10)
    check("پول طلا = وزن × نرخ", near(inv["gold_value"], 74_500_000))
    check("اجرت درصدی روی پول طلا", near(inv["wage"], 8_940_000))
    check("سود روی طلا+اجرت", near(inv["profit"], 5_840_800))
    check("مالیات فقط روی اجرت و سود (نه روی طلا)",
          near(inv["vat"], (inv["wage"] + inv["profit"]) * 0.10),
          inv["vat"])
    check("مالیات شامل پول طلا نمی‌شود",
          inv["vat"] < inv["gold_value"] * 0.10, inv["vat"])
    check("جمع فاکتور = طلا+اجرت+سود+مالیات",
          near(inv["total"], inv["gold_value"] + inv["wage"] + inv["profit"]
               + inv["vat"]))

    per_gram = g.invoice(10, 750, 7_450_000, "gram", 500_000, 0, 0)
    check("اجرت گرمی", near(per_gram["wage"], 5_000_000))
    fixed = g.invoice(10, 750, 7_450_000, "fixed", 3_000_000, 0, 0)
    check("اجرت مقطوع", near(fixed["wage"], 3_000_000))

    b = g.coin_bubble("emami", 79_500_000, 7_450_000)
    check("حباب سکه = بازار − طلای داخلش",
          near(b["bubble"], 79_500_000 - b["intrinsic"]))
    check("طلای داخل امامی درست حساب می‌شود",
          near(b["intrinsic"], 8.133 * 0.9 * (7_450_000 / 0.75), 10),
          b["intrinsic"])

    # Persian digits off a phone keyboard must parse.
    check("ارقام فارسی خوانده می‌شوند", g._f("۱۲۳٬۴۵۶") == 123456,
          g._f("۱۲۳٬۴۵۶"))
    check("جداکننده هزارگان نادیده گرفته می‌شود", g._f("7,450,000") == 7450000)

    # TGJU puts literal markup inside `data-title`; the parser must reach the
    # price attribute after that embedded `>` instead of truncating the tag.
    tgju_html = """
      <tr data-market-row="geram18"
          data-title="<div class='tooltip-row'>live</div>"
          data-price="217,464,000"><td>gold</td></tr>
      <tr data-market-row="mesghal" data-price="941,950,000"></tr>
      <tr data-market-row="price_dollar_rl" data-price="2,006,000"></tr>
    """
    parsed = g._parse_tgju_prices(tgju_html)
    check("جدول واقعی TGJU با HTML داخل مشخصات خوانده می‌شود",
          parsed.get("geram18") == 217_464_000, parsed)
    check("اعتبارسنجی نسبت گرم و مثقال را می‌پذیرد",
          g._validate_tgju_prices(parsed).get("mesghal") == 941_950_000)

    # A deterministic injected quote proves conversion, source stamping and
    # conservative mapping of the shop's own coin names without touching the
    # network in the test suite.
    emami = g.save_item(0, {"name": "سکه امامی ۸۶", "cls": "coin",
                            "weight": 8.133, "purity": 900,
                            "coin_market": "emami"})
    old_quarter = g.save_item(0, {"name": "ربع تاریخ پایین", "cls": "coin",
                                  "weight": 2.033, "purity": 900,
                                  "unit_price": 40_000_000})
    g.save_settings(0, {"currency": "تومان"})
    quote = {
        "values": {"gram18": 217_464_000, "mesghal": 941_950_000,
                   "ounce": 4_603.43, "silver": 4_763_900,
                   "coin:emami": 2_160_100_000,
                   "coin:rob": 590_000_000,
                   "cur:USD": 2_006_000, "cur:EUR": 2_337_000},
        "fetched_at": "2026-08-28T14:00:00+00:00",
        "source_url": g.TGJU_URL, "missing": [], "stale": False,
    }
    original_get = g._get_tgju_quote
    original_flag = os.environ.get("GOLD_RATE_ONLINE")
    os.environ["GOLD_RATE_ONLINE"] = "1"
    try:
        g._get_tgju_quote = lambda force=False: quote
        live = g.refresh_online_rate(0, True)

        # The HTTP server is threaded and a browser can legitimately ask for
        # state twice while it is restoring a session.  All of those requests
        # share the module's one SQLite connection, so exercise both the rate
        # refresh and the complete state snapshot concurrently; without the
        # outer snapshot lock this surfaces as sqlite3.InterfaceError or a
        # malformed sqlite3.Row in any of the many nested readers.
        def rate_probe(i):
            try:
                status = g.refresh_online_rate(0, bool(i % 2))
                snapshot = g.state(0, limit=30, online_rate=status)
                return (status.get("ok") and snapshot.get("rates") and
                        snapshot["rates"][0].get("gram18") == 21_746_400)
            except Exception:
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            concurrent_rates = list(pool.map(rate_probe, range(64)))
    finally:
        g._get_tgju_quote = original_get
        if original_flag is None:
            os.environ.pop("GOLD_RATE_ONLINE", None)
        else:
            os.environ["GOLD_RATE_ONLINE"] = original_flag
    row = g.rates(0, 1)[0]
    check("نرخ TGJU در دفتر تومانی دقیقاً تقسیم بر ده می‌شود",
          row["gram18"] == 21_746_400 and row["currencies"]["USD"] == 200_600,
          (row["gram18"], row["currencies"]))
    check("انس جهانی با تبدیل ریال/تومان دست نمی‌خورد",
          near(row["ounce"], 4_603.43, 0.01), row["ounce"])
    check("منبع و زمان نرخ زنده روی اسنپ‌شات ثبت می‌شود",
          live["ok"] and row["source"] == "tgju"
          and row["source_at"] == quote["fetched_at"], row)
    check("سکه استاندارد خود مغازه نرخ زنده می‌گیرد",
          row["coins"].get("item:%d" % emami) == 216_010_000,
          row["coins"])
    check("ربع تاریخ پایین با ربع روز اشتباه گرفته نمی‌شود",
          "item:%d" % old_quarter not in row["coins"], row["coins"])
    check("درخواست‌های هم‌زمان وضعیت روی اتصال مشترک سالم می‌مانند",
          all(concurrent_rates), concurrent_rates)

    return g


# ══════════════════════════════════════════════════════════════════════════
# Part 2 — the signs, on a real ledger
# ══════════════════════════════════════════════════════════════════════════
def test_three_decimals():
    """«سیستم باید تا سه رقم اعشار را بشناسد و فقط تا همان حد حساب کند.»

    Mohsen's own example, and the reason it matters: the screen prints three
    decimals, so an amount computed from more of them is an amount nobody can
    arrive at from what is on the screen. ۱٫۱۱۱ گرم at ۲۰ میلیون is
    ۲۲٬۲۲۰٬۰۰۰ — not ۲۲٬۲۲۲٬۲۲۲, which is what an unrounded ۱٫۱۱۱۱۱۱ produces
    under a box that still says ۱٫۱۱۱.

    The other half of the rule is where it does NOT apply: a cost basis is
    subtracted from another cost basis, and rounding both to a milligram first
    moves the answer by a whole milligram. Those two live side by side here on
    purpose.
    """
    print("\n── سه رقم اعشار، نه بیشتر ────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-r3-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    check("تبدیل عیار روی سه رقم می‌ایستد",
          g.to750(1.111, 740) == 1.096, g.to750(1.111, 740))
    check("و نسخهٔ خام برای مبنای بهای تمام‌شده هنوز هست",
          abs(g.to750_exact(1.111, 740) - 1.09618666) < 1e-6,
          g.to750_exact(1.111, 740))

    inv = g.invoice(1.111, 750, 20_000_000, "pct", 0, 0, 0)
    check("۱٫۱۱۱ گرم عیار ۷۵۰ با نرخ ۲۰ میلیون دقیقاً ۲۲٬۲۲۰٬۰۰۰ است",
          inv["total"] == 22_220_000.0, inv["total"])
    inv740 = g.invoice(1.111, 740, 20_000_000, "pct", 0, 0, 0)
    check("و با عیار ۷۴۰، همان وزنی که چاپ می‌شود قیمت می‌خورد",
          inv740["w750"] == 1.096
          and inv740["total"] == 1.096 * 20_000_000,
          (inv740["w750"], inv740["total"]))

    cid = g.save_customer(0, {"name": "آزمون"})
    tid = g.add_txn(0, {"kind": "sell", "trade": "gold", "customer_id": cid,
                        "weight": 1.111, "purity": 740, "rate": 20_000_000,
                        "cash": 1, "delivered": 1})
    row = [t for t in g.txns(0) if t["id"] == tid][0]
    check("سطر ثبت‌شده هم همان عدد را دارد",
          row["total"] == 1.096 * 20_000_000, row["total"])

    # A chain of entries at awkward purities: the BOOK must never carry a
    # fourth decimal, because that is the number a person reads and settles.
    for w, p in ((3.337, 705), (0.99, 916), (12.345, 995), (7.77, 740)):
        g.add_txn(0, {"kind": "gold_in", "trade": "melted", "customer_id": cid,
                      "weight": w, "purity": p})
    gold = [c for c in g.customer_balances(0) if c["id"] == cid][0]["gold"]
    check("مانده وزنی مشتری بیش از سه رقم اعشار ندارد",
          round(gold, 3) == gold, gold)
    st = g.statement(0, cid)
    check("و هیچ ماندهٔ میانیِ صورتحساب هم ندارد",
          all(round(r["run_gold"], 3) == r["run_gold"] for r in st["rows"]),
          [r["run_gold"] for r in st["rows"]])
    check("هیچ سطری وزن ۷۵۰ با بیش از سه رقم ثبت نمی‌کند",
          all(round(_f_gold(r), 3) == _f_gold(r) for r in g.txns(0)),
          [r["gold"] for r in g.txns(0)])

    # …and the exception, which is the whole reason `to750_exact` exists.
    amir = g.save_customer(0, {"name": "امیر"})
    g.add_txn(0, {"kind": "gold_in", "trade": "scrap", "customer_id": amir,
                  "weight": 10, "purity": 740, "purity_real": 750})
    pot = [p for p in g.melt_pot(0) if p["cls"] == "scrap"][0]
    mid = g.save_melt(0, {"lines": [{"item_id": pot["id"], "weight": 10}],
                          "out_weight": 9.950, "out_purity": 747})
    melt = g.melts(0)[0]
    check("و سود ذوب هنوز ۰٫۰۴۴ است — مبنا گرد نشده",
          near(melt["profit"], 0.044, 0.0005), melt["profit"])
    g.delete_melt(0, mid)


def _f_gold(row):
    return float(row.get("gold") or 0)


def test_signs():
    print("\n── جهت هر ثبت در دو دفتر ────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-signs-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    g.save_settings(0, {"gram18": 7_000_000})
    bank = g.save_bank(0, {"name": "تست", "kind": "cash", "opening": 0})
    cid = g.save_customer(0, {"name": "آزمون"})
    # Since 2026-09-05 a خرید/فروش/ورود/خروج must name the piece that moved —
    # «بدون جابه‌جایی جنس» is what «پولی» is for. So the sign tests trade a
    # real shelf row, which is also what a shop does.
    shelf = g.save_item(0, {"name": "قفسهٔ آزمون", "cls": "gold",
                            "purity": 750, "weight": 500})

    def bal():
        c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
        return c["money"], c["gold"]

    def bankbal():
        return [x for x in g.bank_balances(0) if x["id"] == bank][0]["balance"]

    g.add_txn(0, {"kind": "sell", "customer_id": cid, "bank_id": bank,
               "item_id": shelf,
               "weight": 10, "purity": 750, "rate": 7_000_000,
               "wage_val": 0, "profit_pct": 0, "vat_pct": 0,
               "delivered": True})
    m, gd = bal()
    check("فروش → مشتری بدهکارِ ما می‌شود", near(m, 70_000_000), m)
    check("فروشِ تحویل‌شده دفتر وزنی را تکان نمی‌دهد", near(gd, 0, 0.001), gd)
    check("فروش نقدیِ ثبت‌شده روی بانک، پول را کم می‌کند (طلبِ باز)",
          near(bankbal(), -70_000_000), bankbal())

    g.add_txn(0, {"kind": "money_in", "customer_id": cid, "bank_id": bank,
               "total": 70_000_000})
    m, gd = bal()
    check("دریافت پول → حساب مشتری صفر می‌شود", near(m, 0), m)
    check("دریافت پول → پول به بانک می‌رود", near(bankbal(), 0), bankbal())

    g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "item_id": shelf,
               "weight": 10, "purity": 900})
    m, gd = bal()
    check("ورود جنس → ما به او طلا بدهکار می‌شویم", near(gd, -12, 0.001), gd)
    check("ورود جنس با عیار ۹۰۰ به ۷۵۰ تبدیل شد", near(gd, -12, 0.001))
    check("ورود جنس دفتر پولی را تکان نمی‌دهد", near(m, 0), m)

    g.add_txn(0, {"kind": "gold_out", "customer_id": cid, "item_id": shelf,
               "weight": 6, "purity": 750})
    m, gd = bal()
    check("خروج جنس → بدهی وزنی کم می‌شود", near(gd, -6, 0.001), gd)

    # «حساب کشویی»: six grams we owe, turned into money we owe.
    g.settle(0, {"customer_id": cid, "grams": -6, "rate": 7_000_000})
    m, gd = bal()
    check("تسویه → مانده وزنی صفر می‌شود", near(gd, 0, 0.001), gd)
    check("تسویه → همان وزن به پول تبدیل می‌شود",
          near(m, -42_000_000), m)

    g.add_txn(0, {"kind": "buy", "customer_id": cid, "item_id": shelf,
               "weight": 10, "purity": 750,
               "rate": 7_000_000, "wage_val": 0, "profit_pct": 0, "vat_pct": 0})
    m, _ = bal()
    check("خرید → ما به مشتری بدهکار می‌شویم", near(m, -112_000_000), m)

    cat = g.save_cat(0, {"side": "expense", "name": "اجاره"})
    g.add_txn(0, {"kind": "expense", "cat_id": cat, "bank_id": bank,
               "total": 5_000_000})
    check("هزینه از بانک کم می‌شود", near(bankbal(), -5_000_000), bankbal())
    inc = g.save_cat(0, {"side": "income", "name": "اجرت"})
    g.add_txn(0, {"kind": "income", "cat_id": inc, "bank_id": bank,
               "total": 8_000_000})
    check("درآمد به بانک اضافه می‌شود", near(bankbal(), 3_000_000), bankbal())
    check("هزینه و درآمد به حساب هیچ مشتری نمی‌چسبند", near(bal()[0], m))

    # Stock follows the goods.
    item = g.save_item(0, {"name": "انگشتر", "weight": 100, "purity": 750})
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": item,
                     "weight": 15, "purity": 750, "rate": 7_000_000})
    w = [i for i in g.items(0) if i["id"] == item][0]["weight"]
    check("فروش از موجودی کم می‌کند", near(w, 85, 0.001), w)
    g.delete_txn(0, tid)
    w = [i for i in g.items(0) if i["id"] == item][0]["weight"]
    check("حذف فروش موجودی را برمی‌گرداند", near(w, 100, 0.001), w)

    # Goods arriving on account are goods arriving: the shelf must move.
    melted = g.save_item(0, {"name": "آبشده", "weight": 50, "purity": 750})
    tin = g.add_txn(0, {"kind": "gold_in", "customer_id": cid,
                        "item_id": melted, "weight": 20, "purity": 750})
    w = [i for i in g.items(0) if i["id"] == melted][0]["weight"]
    check("ورود جنس به موجودی من اضافه می‌کند", near(w, 70, 0.001), w)
    g.add_txn(0, {"kind": "gold_out", "customer_id": cid, "item_id": melted,
                  "weight": 5, "purity": 750})
    w = [i for i in g.items(0) if i["id"] == melted][0]["weight"]
    check("خروج جنس از موجودی من کم می‌کند", near(w, 65, 0.001), w)
    g.delete_txn(0, tin)
    w = [i for i in g.items(0) if i["id"] == melted][0]["weight"]
    check("حذف ورود جنس موجودی را برمی‌گرداند", near(w, 45, 0.001), w)

    # Editing: the correction a shop makes twenty times a day.
    pay = g.add_txn(0, {"kind": "money_in", "customer_id": cid,
                        "bank_id": bank, "total": 10_000_000})
    before_bank = bankbal()
    g.update_txn(0, pay, {"kind": "money_in", "customer_id": cid,
                          "bank_id": bank, "total": 12_000_000})
    check("ویرایش مبلغ، بانک را درست جابه‌جا می‌کند",
          near(bankbal(), before_bank + 2_000_000), bankbal())
    bank2 = g.save_bank(0, {"name": "بانک دوم", "opening": 0})
    g.update_txn(0, pay, {"kind": "money_in", "customer_id": cid,
                          "bank_id": bank2, "total": 12_000_000})
    check("ویرایش حساب، پول را از بانک قبلی برمی‌دارد",
          near(bankbal(), before_bank - 10_000_000), bankbal())
    check("و به بانک تازه می‌گذارد",
          near([x for x in g.bank_balances(0) if x["id"] == bank2][0]["balance"],
               12_000_000))
    check("تعداد ثبت‌ها با ویرایش زیاد نمی‌شود",
          len([t for t in g.txns(0, 999) if t["id"] == pay]) == 1)

    # Editing a stock-moving entry must not leave the shelf drifting.
    w_before = [i for i in g.items(0) if i["id"] == melted][0]["weight"]
    ed = g.add_txn(0, {"kind": "gold_in", "customer_id": cid,
                       "item_id": melted, "weight": 10, "purity": 750})
    g.update_txn(0, ed, {"kind": "gold_in", "customer_id": cid,
                         "item_id": melted, "weight": 4, "purity": 750})
    w = [i for i in g.items(0) if i["id"] == melted][0]["weight"]
    check("ویرایش وزن، موجودی را دوباره حساب می‌کند",
          near(w, w_before + 4, 0.001), (w_before, w))

    # The exposure number.
    p = g.position(0)
    check("موقعیت باز = موجودی + طلبِ وزنی − بدهیِ وزنی",
          near(p["net_gold"],
               p["stock_gold"] + p["owed_to_us_gold"] - p["owed_by_us_gold"],
               0.001), p)

    # Nightly reconciliation must never rewrite the book.
    before = bankbal()
    res = g.close_day(0, {"day": g.today(),
                       "banks": [{"id": bank, "real": before - 250_000}]})
    check("بستن شب اختلاف را ثبت می‌کند",
          near(res["banks"][0]["diff"], -250_000), res)
    check("بستن شب دفتر را دست‌کاری نمی‌کند", near(bankbal(), before),
          bankbal())

    # A stamped rate must survive the rate changing later.
    day_rate = g.rate_for(0, g.today())
    g.save_rate(0, {"day": g.today(), "gram18": 9_999_999})
    old = [t for t in g.txns(0, 500) if t["kind"] == "buy"][0]
    check("نرخ روی فاکتور قدیمی فریز شده", near(old["rate"], 7_000_000),
          old["rate"])
    check("نرخ جدید فقط از این به بعد اثر دارد",
          near(g.rate_for(0, g.today()), 9_999_999) and day_rate == 7_000_000)

    return g


# ══════════════════════════════════════════════════════════════════════════
# Part 2b — the trades that leave an obligation behind, and the balance sheet
# ══════════════════════════════════════════════════════════════════════════
def test_trades():
    print("\n── خرید و فروش پولی، سکه، ارز و نقره ────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-trade-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    g.save_rate(0, {"day": g.today(), "gram18": 7_000_000, "silver": 100_000,
                    "coins": {"emami": 80_000_000},
                    "currencies": {"USD": 90_000}})
    cid = g.save_customer(0, {"name": "همکار"})
    # ورود و خروج جنس name a piece now — «جنس جابه‌جا شده» is the whole
    # meaning of those two kinds.
    shelf = g.save_item(0, {"name": "قفسهٔ طلا", "cls": "gold",
                            "purity": 750, "weight": 300})

    def bal():
        c = [x for x in g.customer_balances(0) if x["id"] == cid][0]
        return c["money"], c["gold"], c["pend"]

    # ── «خرید و فروش پولی»: the metal does not move, the books do ────────
    g.add_txn(0, {"kind": "sell", "trade": "gold", "customer_id": cid,
                  "weight": 10, "purity": 750, "rate": 7_000_000,
                  "cash": True})
    m, gd, pd = bal()
    check("فروش پولی → پولی بدهکار می‌شود", near(m, 70_000_000), m)
    check("فروش پولی → وزنی طلبکار می‌شود", near(gd, -10, 0.001), gd)
    g.add_txn(0, {"kind": "gold_out", "customer_id": cid, "item_id": shelf,
                  "weight": 10, "purity": 750})
    check("تحویلِ بعدی، حساب وزنی را صفر می‌کند", near(bal()[1], 0, 0.001),
          bal()[1])

    # A sale handed over on the spot must NOT leave a weight obligation.
    item = g.save_item(0, {"name": "انگشتر", "weight": 100, "purity": 750})
    g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": item,
                  "weight": 5, "purity": 750, "rate": 7_000_000})
    check("فروش با انتخاب جنس، تحویل‌شده حساب می‌شود", near(bal()[1], 0, 0.001),
          bal()[1])
    check("و از موجودی کم می‌کند",
          near([i for i in g.items(0) if i["id"] == item][0]["weight"], 95,
               0.001))

    # ── سکه: count × price, owed by the piece ────────────────────────────
    # «فروش پولی» — three coins priced and not handed over. Under the شش عمل
    # that is exactly what `cash` means, and it is the only way a promise can
    # exceed the shelf.
    before_money = bal()[0]
    g.add_txn(0, {"kind": "sell", "trade": "coin", "unit": "coin:emami",
                  "customer_id": cid, "count": 3, "unit_price": 80_000_000,
                  "cash": True})
    m, gd, pd = bal()
    check("فروش سکه → بابت سه سکه پول بدهکار می‌شود",
          near(m, before_money + 240_000_000), m)
    check("فروش سکه → سه سکه طلبکار می‌شود", near(pd.get("coin:emami"), -3,
                                                  0.001), pd)
    check("سکه وارد دفتر وزنیِ طلا نمی‌شود", near(gd, 0, 0.001), gd)
    coin = g.save_item(0, {"name": "امامی آزمون", "cls": "coin",
                           "weight": 8.133, "purity": 900, "count": 3,
                           "unit_price": 80_000_000, "coin_market": "emami"})
    g.add_txn(0, {"kind": "gold_out", "unit": "coin:emami", "customer_id": cid,
                  "item_id": coin, "count": 3})
    check("تحویل سکه، تعهدش را صفر می‌کند",
          not bal()[2].get("coin:emami"), bal()[2])
    check("و سه دانه از قفسهٔ سکه کم می‌شود",
          near([i for i in g.items(0) if i["id"] == coin][0]["count"], 0,
               0.001))

    # ── ارز ──────────────────────────────────────────────────────────────
    before_money = bal()[0]
    g.add_txn(0, {"kind": "buy", "trade": "currency", "unit": "cur:USD",
                  "customer_id": cid, "count": 1_000, "unit_price": 90_000,
                  "cash": True})
    m, gd, pd = bal()
    check("خرید ارز → ما پول بدهکار می‌شویم",
          near(m, before_money - 90_000_000), m)
    check("خرید ارز → او هزار دلار به ما بدهکار است",
          near(pd.get("cur:USD"), 1_000, 0.001), pd)

    # ── نقره: هر عیار دفتر و نرخ مستقل دارد ─────────────────────────────
    before_money = bal()[0]
    g.add_txn(0, {"kind": "sell", "trade": "silver", "unit": "silver:925",
                  "customer_id": cid, "weight": 500, "purity": 925,
                  "rate": 100_000, "cash": True})
    m, gd, pd = bal()
    check("نقره 925 در دفتر مستقل و با وزن واقعی می‌نشیند",
          near(pd.get("silver:925"), -500, 0.01), pd)
    check("قیمت نقره 925 روی وزن واقعی بسته می‌شود",
          near(m, before_money + 50_000_000), m)
    check("نقره وارد دفتر وزنیِ طلا نمی‌شود", near(gd, 0, 0.001), gd)

    # A unit obligation can also be settled into money instead of goods.
    g.settle(0, {"customer_id": cid, "unit": "silver:925"})
    check("تسویه نقره به پول، تعهدش را صفر می‌کند",
          not bal()[2].get("silver:925"), bal()[2])

    # ── انگ و آزمایشگاه ──────────────────────────────────────────────────
    ab = g.save_item(0, {"name": "آبشده", "cls": "melted", "purity": 995,
                         "weight": 100, "tag": "۹۹۱۲", "lab": "بوعلی"})
    row = [i for i in g.items(0) if i["id"] == ab][0]
    check("انگ و اسم آزمایشگاه روی آبشده می‌ماند",
          row["tag"] == "۹۹۱۲" and row["lab"] == "بوعلی", row)
    tid = g.add_txn(0, {"kind": "buy", "trade": "melted", "item_id": ab,
                        "customer_id": cid, "weight": 40,
                        "purity": 995, "rate": 7_000_000, "tag": "۸۸۰۱",
                        "lab": "شریف"})
    t = [x for x in g.txns(0, 900) if x["id"] == tid][0]
    check("انگ روی خریدِ آبشده هم ثبت می‌شود",
          t["tag"] == "۸۸۰۱" and t["lab"] == "شریف", t)

    # ── «امیر بهم آبشده داده» ────────────────────────────────────────────
    # The whole point of the mode: no trip to the inventory tab first. The
    # parcel names its own piece, and the name carries everything that tells
    # two bars apart — عیار، انگ، آزمایشگاه.
    amir = g.save_customer(0, {"name": "امیر آبشده‌ای"})
    g.add_txn(0, {"kind": "gold_in", "trade": "melted", "customer_id": amir,
                  "weight": 20, "purity": 995, "tag": "۷۴۲۱",
                  "lab": "آزمایشگاه مرکزی"})
    first_name = "آبشده ۹۹۵ • انگ ۷۴۲۱ • آزمایشگاه مرکزی"
    pile = [i for i in g.items(0)
            if i["cls"] == "melted" and i["name"] == first_name]
    check("آبشدهٔ مشتری پوشهٔ خودش را می‌سازد", len(pile) == 1,
          [i["name"] for i in g.items(0)])
    check("و وزنش روی همان پوشه می‌نشیند",
          pile and near(pile[0]["weight"], 20, 0.001),
          pile[0] if pile else None)
    check("انگ و آزمایشگاه روی پوشهٔ تازه می‌ماند",
          pile and pile[0]["lab"] == "آزمایشگاه مرکزی", pile[0] if pile else None)
    amir_bal = [c for c in g.customer_balances(0) if c["id"] == amir][0]
    check("و امیر به اندازهٔ معادلِ ۷۵۰ طلبکار وزنی می‌شود",
          near(amir_bal["gold"], -26.533, 0.01), amir_bal["gold"])

    # ── the bug Mohsen reported: عیار is not an identity ─────────────────
    # A second bar assayed at the same عیار by a DIFFERENT lab, with a
    # different انگ, is a different object. It used to be poured onto the
    # first one's row, and after that the two weights could never be told
    # apart again. Every parcel taken in is now its own piece.
    g.add_txn(0, {"kind": "buy", "trade": "melted", "customer_id": amir,
                  "weight": 10, "purity": 995, "rate": 7_000_000,
                  "tag": "۷۳", "lab": "خواجوی"})
    piles = {i["name"]: i["weight"] for i in g.items(0) if i["cls"] == "melted"}
    check("آبشدهٔ هم‌عیار با انگ و آزمایشگاه دیگر، قطعهٔ جداست",
          near(piles.get(first_name, 0), 20, 0.001)
          and near(piles.get("آبشده ۹۹۵ • انگ ۷۳ • خواجوی", 0), 10, 0.001),
          piles)
    # …and two parcels alike down to the انگ are still two parcels.
    g.add_txn(0, {"kind": "buy", "trade": "melted", "customer_id": amir,
                  "weight": 4, "purity": 995, "rate": 7_000_000,
                  "tag": "۷۳", "lab": "خواجوی"})
    piles = {i["name"]: i["weight"] for i in g.items(0) if i["cls"] == "melted"}
    check("حتی دو آبشدهٔ کاملاً شبیه هم، دو قطعه می‌مانند",
          near(piles.get("آبشده ۹۹۵ • انگ ۷۳ • خواجوی", 0), 10, 0.001)
          and near(piles.get("آبشده ۹۹۵ • انگ ۷۳ • خواجوی (۲)", 0), 4, 0.001),
          piles)
    # A bar with nothing written on it still says its عیار, and still stands
    # alone rather than joining the assayed ones.
    g.add_txn(0, {"kind": "buy", "trade": "melted", "customer_id": amir,
                  "weight": 10, "purity": 995, "rate": 7_000_000})
    g.add_txn(0, {"kind": "buy", "trade": "melted", "customer_id": amir,
                  "weight": 5, "purity": 940, "rate": 7_000_000})
    piles = {i["name"]: i["weight"] for i in g.items(0) if i["cls"] == "melted"}
    check("آبشدهٔ بی‌انگ هم روی قطعهٔ قبلی نمی‌نشیند",
          near(piles.get("آبشده ۹۹۵", 0), 10, 0.001), piles)
    check("عیار دیگر، پوشهٔ دیگر", near(piles.get("آبشده ۹۴۰", 0), 5, 0.001),
          piles)
    # Five parcels came in above, on top of the one declared by hand earlier.
    check("هر آبشده‌ای که آمد، ردیف خودش را دارد",
          len([i for i in g.items(0) if i["cls"] == "melted"]) == 6,
          [i["name"] for i in g.items(0) if i["cls"] == "melted"])
    # Picking a piece off the list is the ONE way two parcels share a row —
    # a decision, rather than an accident of matching numbers.
    onto = [i for i in g.items(0) if i["name"] == first_name][0]["id"]
    g.add_txn(0, {"kind": "buy", "trade": "melted", "customer_id": amir,
                  "weight": 7, "purity": 995, "rate": 7_000_000,
                  "item_id": onto})
    piles = {i["name"]: i["weight"] for i in g.items(0) if i["cls"] == "melted"}
    check("ولی اگر خودت قطعه‌ای را انتخاب کنی، روی همان می‌نشیند",
          near(piles.get(first_name, 0), 27, 0.001), piles)
    # Bought bullion is in the hand, so it owes no weight — only money.
    amir_bal = [c for c in g.customer_balances(0) if c["id"] == amir][0]
    check("خرید آبشده فقط پولی است، نه وزنی",
          near(amir_bal["gold"], -26.533, 0.01), amir_bal["gold"])

    over = False
    try:
        g.add_txn(0, {"kind": "sell", "trade": "melted", "customer_id": amir,
                      "weight": 500, "purity": 995, "rate": 7_000_000})
    except g.GoldError:
        over = True
    check("فروش بیشتر از پوشهٔ آبشده رد می‌شود", over)
    # The pile row is committed BEFORE the entry it belongs to, so a refused
    # outgoing entry must not leave an empty folder standing behind it.
    ghost = False
    try:
        g.add_txn(0, {"kind": "sell", "trade": "melted", "customer_id": amir,
                      "weight": 4, "purity": 333, "rate": 7_000_000})
    except g.GoldError:
        ghost = True
    check("فروش از پوشه‌ای که وجود ندارد رد می‌شود", ghost)
    check("و پوشهٔ خالی از خودش جا نمی‌گذارد",
          not [i for i in g.items(0) if i["name"] == "آبشده ۳۳۳"],
          [i["name"] for i in g.items(0)])
    # Metal going out with an انگ on it leaves THAT piece, not the first row
    # that happens to share its عیار.
    sold = g.add_txn(0, {"kind": "sell", "trade": "melted",
                         "customer_id": amir, "weight": 6, "purity": 995,
                         "rate": 7_000_000, "tag": "۷۴۲۱",
                         "lab": "آزمایشگاه مرکزی"})
    piles = {i["name"]: i["weight"] for i in g.items(0) if i["cls"] == "melted"}
    check("فروش آبشده از پوشه کم می‌کند",
          near(piles.get(first_name, 0), 21, 0.001), piles)
    check("و از قطعهٔ هم‌عیارِ دیگری برنمی‌دارد",
          near(piles.get("آبشده ۹۹۵ • انگ ۷۳ • خواجوی", 0), 10, 0.001), piles)
    g.delete_txn(0, sold)
    piles = {i["name"]: i["weight"] for i in g.items(0) if i["cls"] == "melted"}
    check("و حذفش وزن را برمی‌گرداند",
          near(piles.get(first_name, 0), 27, 0.001), piles)
    # A pile may also be named by hand, for a parcel kept apart.
    g.add_txn(0, {"kind": "gold_in", "trade": "melted", "customer_id": amir,
                  "weight": 3, "purity": 995, "pile": "آبشدهٔ کنارگذاشته"})
    piles = {i["name"]: i["weight"] for i in g.items(0) if i["cls"] == "melted"}
    check("پوشهٔ دستی هم ساخته می‌شود",
          near(piles.get("آبشدهٔ کنارگذاشته", 0), 3, 0.001), piles)

    # ── بیلان ────────────────────────────────────────────────────────────
    g.save_bank(0, {"name": "صندوق", "kind": "cash", "opening": 700_000_000})
    # A coin is described by the shop itself: a name, the weight of ONE of
    # them and its عیار. No base type, no انگ, no lab.
    g.save_item(0, {"name": "سکه امامی", "cls": "coin", "weight": 8.133,
                    "purity": 900, "count": 10, "unit_price": 80_000_000})
    g.save_item(0, {"name": "دلار", "cls": "currency", "unit": "cur:USD",
                    "count": 1_000, "unit_price": 90_000})
    b = g.balance(0)
    by = {x["key"]: x for x in b["lines"]}
    check("پول نقد به وزن طلا تبدیل می‌شود",
          near(by["cash"]["gold"], 700_000_000 / 7_000_000, 0.01), by.get("cash"))
    check("ارز به وزن طلا تبدیل می‌شود",
          near(by["currency"]["gold"], 90_000_000 / 7_000_000, 0.01),
          by.get("currency"))
    # ten emami: 8.133g of 900 → 9.7596 g750 each
    check("طلای داخل سکه جدا حساب می‌شود",
          near(by["coin_gold"]["gold"], 10 * 8.133 * 900 / 750, 0.01),
          by.get("coin_gold"))
    check("حباب سکه هم به وزن طلا تبدیل می‌شود",
          near(by["coin_bubble"]["gold"],
               (10 * 80_000_000 / 7_000_000) - (10 * 8.133 * 900 / 750), 0.01),
          by.get("coin_bubble"))
    # A new coin row must carry the weight its gold is computed from…
    try:
        g.save_item(0, {"name": "سکه ناشناس", "cls": "coin", "count": 2,
                        "unit_price": 80_000_000})
        bad = False
    except g.GoldError:
        bad = True
    check("سکهٔ بدون وزن ثبت نمی‌شود", bad)
    # …and the same name must never open a second pile.
    try:
        g.save_item(0, {"name": " سکه   امامي ", "cls": "coin", "count": 3,
                        "weight": 8.133, "purity": 900})
        twin = False
    except g.GoldError:
        twin = True
    check("اسم تکراری (حتی با املای دیگر) ردیف دوم نمی‌سازد", twin)
    # …but a row already in an older database has no whole value dumped into
    # the bubble line either.
    g.db().execute(
        "INSERT INTO gs_item(owner,name,cls,count,unit_price,purity,created_at)"
        " VALUES(0,'سکه قدیمی','coin',2,80000000,900,'x')")
    g.db().commit()
    b2 = {x["key"]: x for x in g.balance(0)["lines"]}
    check("سکهٔ بی‌نام، حباب جعلی نمی‌سازد",
          near(b2["coin_bubble"]["gold"], by["coin_bubble"]["gold"], 0.01)
          and near(b2["coin_other"]["gold"], 2 * 80_000_000 / 7_000_000, 0.01),
          b2.get("coin_other"))

    check("جمع بیلان برابر جمع خطوط است",
          near(b["gold"], sum(x["gold"] for x in b["lines"]), 0.01), b["gold"])
    check("ارزش ریالی بیلان = وزن × نرخ",
          near(b["money"], b["gold"] * b["gram18"], 10))

    snap = g.save_balance(0, {"note": "شروع"})
    check("بیلان ثبت می‌شود", bool(snap))
    snaps = g.balances(0)
    check("بیلانِ همین لحظه اختلاف صفر دارد",
          near(snaps[0]["diff_gold"], 0, 0.01), snaps[0]["diff_gold"])
    # Put another 70 grams on the shelf: the shop is now up by 70 grams.
    g.save_item(0, {"name": "شمش", "cls": "gold", "purity": 750, "weight": 70})
    snaps = g.balances(0)
    check("بعد از ۷۰ گرم بیشتر، سود طلاییِ ۷۰ گرم دیده می‌شود",
          near(snaps[0]["diff_gold"], 70, 0.05), snaps[0]["diff_gold"])
    check("درصد سود طلایی هم حساب می‌شود", snaps[0]["diff_pct"] > 0,
          snaps[0]["diff_pct"])

    # The reason the whole screen exists: a shop that holds only metal is
    # exactly as rich when the rate doubles, and a money statement says it
    # doubled. On a second, deliberately metal-only ledger so the cash in the
    # first one does not (correctly!) muddy the answer.
    g.save_rate(5, {"day": g.today(), "gram18": 7_000_000})
    g.save_item(5, {"name": "شمش", "cls": "gold", "purity": 750, "weight": 100})
    g.save_balance(5, {"note": "پایه"})
    g.save_rate(5, {"day": g.today(), "gram18": 14_000_000})
    only_gold = g.balances(5)[0]
    check("دو برابر شدن نرخ، برای مغازهٔ تماماً طلا سودِ طلایی نمی‌سازد",
          near(only_gold["diff_gold"], 0, 0.01), only_gold["diff_gold"])
    check("ولی همان شب در پول دو برابر نشان می‌دهد",
          near(only_gold["money_pct"], 100, 1), only_gold["money_pct"])

    # And when the shop holds cash, a rising gram genuinely costs it weight —
    # the number a money statement can never show.
    before = g.balances(0)[0]["diff_gold"]
    g.save_rate(0, {"day": g.today(), "gram18": 14_000_000,
                    "coins": {"emami": 160_000_000},
                    "currencies": {"USD": 180_000}, "silver": 200_000})
    check("گران شدن طلا، ارزشِ طلاییِ پول نقد را کم می‌کند",
          g.balances(0)[0]["diff_gold"] < before,
          (before, g.balances(0)[0]["diff_gold"]))

    # A row written by yesterday's build (no `trade`, no `delivered`) must
    # read back as the completed sale it was — otherwise opening it to fix a
    # typo would invent a weight debt out of nothing.
    old = g.add_txn(0, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                        "weight": 5,
                        "purity": 750, "rate": 7_000_000, "delivered": True})
    g.db().execute("UPDATE gs_txn SET trade='', delivered=0 WHERE id=?", (old,))
    g.db().commit()
    row = [t for t in g.txns(0, 900) if t["id"] == old][0]
    check("فروشِ قدیمی، «تحویل‌شده» خوانده می‌شود",
          row["delivered"] == 1 and row["trade"] == "item", row)
    before_gold = bal()[1]
    g.update_txn(0, old, {"kind": "sell", "customer_id": cid, "item_id": shelf,
                          "weight": 5,
                          "purity": 750, "rate": 7_000_000,
                          "delivered": row["delivered"], "trade": row["trade"]})
    check("ویرایشش هم بدهی وزنی نمی‌سازد", near(bal()[1], before_gold, 0.001),
          (before_gold, bal()[1]))

    # ── coins by VARIETY: entered once, moved by every later trade ───────
    rob86 = g.save_item(0, {"name": "ربع ۸۶", "cls": "coin",
                            "weight": 2.0332, "purity": 900, "count": 10,
                            "unit_price": 25_600_000, "coin_market": "rob"})
    rob89 = g.save_item(0, {"name": "ربع تاریخ پایین", "cls": "coin",
                            "weight": 2.03, "purity": 900, "count": 5,
                            "unit_price": 24_900_000, "coin_market": ""})

    def coins_left(iid):
        return [i for i in g.items(0) if i["id"] == iid][0]["count"]

    g.add_txn(0, {"kind": "sell", "trade": "coin", "unit": "item:%d" % rob86,
                  "customer_id": cid, "count": 3, "unit_price": 25_600_000,
                  "delivered": True})
    check("فروش ربع ۸۶ از موجودی ربع ۸۶ کم می‌کند",
          near(coins_left(rob86), 7, 0.001), coins_left(rob86))
    check("و به ربع ۸۹ دست نمی‌زند", near(coins_left(rob89), 5, 0.001),
          coins_left(rob89))
    check("بدون انتخاب دستیِ جنس هم درست وصل شد",
          [t for t in g.txns(0, 900) if t["unit"] == "item:%d" % rob86][0]
          ["item_id"] == rob86)
    # …and an undelivered one must NOT touch the pile, only the obligation.
    g.add_txn(0, {"kind": "sell", "trade": "coin", "unit": "item:%d" % rob86,
                  "customer_id": cid, "count": 2, "unit_price": 25_600_000,
                  "cash": True})
    check("فروش تحویل‌نشده هنوز از موجودی کم نمی‌کند",
          near(coins_left(rob86), 7, 0.001), coins_left(rob86))
    check("ولی طرف را دو عدد طلبکار می‌کند",
          near(bal()[2].get("item:%d" % rob86), -2, 0.001), bal()[2])
    g.add_txn(0, {"kind": "gold_out", "unit": "item:%d" % rob86,
                  "customer_id": cid, "count": 2})
    check("تحویلِ بعدی، هم تعهد و هم موجودی را می‌بندد",
          not bal()[2].get("item:%d" % rob86)
          and near(coins_left(rob86), 5, 0.001),
          (bal()[2], coins_left(rob86)))
    check("سکهٔ بی‌نگاشت از طلای داخلش قیمت می‌گیرد",
          near([i for i in g.items(0) if i["id"] == rob89][0]["live_price"],
               g.to750(2.03, 900) * g.rate_for(0, g.today()), 1))

    # ── حواله: balance moving between two customers ──────────────────────
    ali = g.save_customer(0, {"name": "علی", "open_money": 5_000})
    mmd = g.save_customer(0, {"name": "محمد", "open_money": -2_000})

    def who(x):
        return [c for c in g.customer_balances(0) if c["id"] == x][0]

    g.transfer(0, {"from_id": ali, "to_id": mmd, "amount": 2_000})
    check("حواله، بدهیِ علی را کم می‌کند", near(who(ali)["money"], 3_000),
          who(ali)["money"])
    check("و محمد را تسویه می‌کند", near(who(mmd)["money"], 0),
          who(mmd)["money"])
    check("حواله به هیچ بانکی دست نمی‌زند",
          all(t["bank_id"] is None for t in g.txns(0, 900)
              if t["kind"] == "transfer"))
    check("حواله در هر دو صورتحساب دیده می‌شود",
          any(r["kind"] == "transfer" for r in g.statement(0, ali)["rows"])
          and any(r["kind"] == "transfer" for r in g.statement(0, mmd)["rows"]))
    check("هر طرف، طرف مقابلش را می‌بیند",
          [t for t in g.txns(0, 900)
           if t["kind"] == "transfer" and t["customer_id"] == ali
           ][0]["peer_name"] == "محمد")

    # The weight version — علی is owed 5, محمد owes 2.
    g.save_customer(0, {"id": ali, "name": "علی", "open_money": 5_000,
                        "open_gold": -5})
    g.save_customer(0, {"id": mmd, "name": "محمد", "open_money": -2_000,
                        "open_gold": 2})
    g.transfer(0, {"from_id": mmd, "to_id": ali, "grams": 2})
    check("حوالهٔ وزنی، محمد را بی‌حساب می‌کند",
          near(who(mmd)["gold"], 0, 0.001), who(mmd)["gold"])
    check("و علی ۳ گرم طلبکار می‌ماند", near(who(ali)["gold"], -3, 0.001),
          who(ali)["gold"])

    # Two rows that only balance together: the shop's own position must not
    # move by a single gram because two customers squared up with each other.
    pos_before = g.position(0)["net_gold"]
    g.transfer(0, {"from_id": ali, "to_id": mmd, "grams": 1})
    check("حواله موقعیت خودِ مغازه را تکان نمی‌دهد",
          near(g.position(0)["net_gold"], pos_before, 0.001),
          (pos_before, g.position(0)["net_gold"]))

    tr = [t for t in g.txns(0, 900) if t["kind"] == "transfer"][0]
    g.delete_txn(0, tr["id"])
    check("حذف یک طرف حواله، طرف دیگرش را هم می‌برد",
          not any(t["link"] == tr["link"] for t in g.txns(0, 900)), tr["link"])
    check("و بعد از حذف هم مغازه سرجایش است",
          near(g.position(0)["net_gold"], pos_before, 0.001))

    # The cash box: one tap, and never a second one.
    first = g.ensure_cash_box(0)
    check("صندوق نقد دوباره ساخته نمی‌شود", g.ensure_cash_box(0) == first)

    # ── «بیشتر از موجودی نفروش» ──────────────────────────────────────────
    left = coins_left(rob86)
    try:
        g.add_txn(0, {"kind": "sell", "trade": "coin",
                      "unit": "item:%d" % rob86, "customer_id": cid,
                      "count": left + 3, "unit_price": 25_600_000,
                      "delivered": True})
        over = False
    except g.GoldError:
        over = True
    check("تحویلِ بیشتر از موجودی سکه رد می‌شود", over)
    check("و موجودی بعد از رد شدن دست‌نخورده می‌ماند",
          near(coins_left(rob86), left, 0.001), coins_left(rob86))
    # …and the refusal says how to write the deal instead, because selling
    # short IS a deal: it is a promise, and a promise moves no coin.
    try:
        g.add_txn(0, {"kind": "sell", "trade": "coin",
                      "unit": "item:%d" % rob86, "customer_id": cid,
                      "count": left + 3, "unit_price": 25_600_000,
                      "delivered": True})
    except g.GoldError as e:
        over_msg = str(e)
    check("و راه درستش را نشان می‌دهد", "فروش پولی" in over_msg, over_msg)
    # An undelivered sale never touches the pile, and beyond the pile is
    # exactly where a coin sale is allowed to go — «سه تا دارم، پنج تا
    # فروختم» is an ordinary morning, not a mistake.
    g.add_txn(0, {"kind": "sell", "trade": "coin", "unit": "item:%d" % rob86,
                  "customer_id": cid, "count": left, "unit_price": 25_600_000,
                  "cash": True})
    try:
        g.add_txn(0, {"kind": "sell", "trade": "coin",
                      "unit": "item:%d" % rob86, "customer_id": cid,
                      "count": 1, "unit_price": 25_600_000, "cash": True})
        twice = True
    except g.GoldError:
        twice = False
    check("ولی فروشِ تحویل‌نشدهٔ بیشتر از موجودی سکه ثبت می‌شود", twice)
    check("و قفسهٔ سکه از این تعهدها تکان نمی‌خورد",
          near(coins_left(rob86), left, 0.001), coins_left(rob86))
    # «پولی» means the metal stays put — but only for a TRADE. A delivery
    # written in the same mode (which is what the phone always sends for
    # ورود و خروج جنس) is the metal actually moving.
    ab3 = g.save_item(0, {"name": "آبشدهٔ تحویلی", "cls": "melted",
                          "purity": 995, "weight": 100})
    g.add_txn(0, {"kind": "gold_out", "trade": "gold", "customer_id": cid,
                  "item_id": ab3, "weight": 25, "purity": 995})
    check("خروج جنسِ «پولی» هم از قفسه کم می‌کند",
          near([i for i in g.items(0) if i["id"] == ab3][0]["weight"], 75,
               0.001),
          [i for i in g.items(0) if i["id"] == ab3][0]["weight"])
    # …and «پولی» now OVERRIDES a piece that happens to be named: the whole
    # point of the two buttons is that خرید پولی / فروش پولی move nothing.
    g.add_txn(0, {"kind": "sell", "trade": "gold", "customer_id": cid,
                  "item_id": ab3, "weight": 10, "purity": 995,
                  "rate": 7_000_000, "cash": True})
    check("ولی فروشِ پولی به قفسه دست نمی‌زند",
          near([i for i in g.items(0) if i["id"] == ab3][0]["weight"], 75,
               0.001))

    ab2 = g.save_item(0, {"name": "آبشدهٔ قطعه دو", "cls": "melted",
                          "purity": 995, "weight": 30})
    try:
        g.add_txn(0, {"kind": "gold_out", "customer_id": cid, "item_id": ab2,
                      "weight": 40, "purity": 995})
        heavy = False
    except g.GoldError:
        heavy = True
    check("خروج بیشتر از وزن یک قطعه آبشده رد می‌شود", heavy)
    g.add_txn(0, {"kind": "gold_out", "customer_id": cid, "item_id": ab2,
                  "weight": 12, "purity": 995})
    check("ولی خروج بخشی از همان قطعه، باقی‌اش را نگه می‌دارد",
          near([i for i in g.items(0) if i["id"] == ab2][0]["weight"], 18,
               0.001))

    # ── two piles with one name, poured back together ────────────────────
    twin = g.db()
    twin.execute("INSERT INTO gs_item(owner,name,cls,count,weight,purity,"
                 "unit_price,created_at) VALUES(0,'ربع ۸۶','coin',4,2.0332,"
                 "900,25000000,'x')")
    twin.commit()
    dup = [i for i in g.items(0) if i["name"] == "ربع ۸۶"]
    check("دو ردیف هم‌نام در دفترِ قدیمی دیده می‌شوند", len(dup) == 2, len(dup))
    g.merge_item(0, rob86, [i["id"] for i in dup if i["id"] != rob86][0])
    merged = [i for i in g.items(0) if i["name"] == "ربع ۸۶"]
    check("ادغام، یک کاسه‌شان می‌کند", len(merged) == 1)
    check("و تعدادها روی هم می‌آیند", near(merged[0]["count"], left + 4, 0.001),
          merged[0]["count"])
    check("ولی وزن یک دانه سکه دو برابر نمی‌شود",
          near(merged[0]["weight"], 2.0332, 0.001), merged[0]["weight"])

    # ── حواله between a customer, a folder and a bank ────────────────────
    amir = g.save_customer(0, {"name": "امیر", "open_money": 200})
    shop = g.save_cat(0, {"side": "expense", "name": "خرید از مغازهٔ امیر"})
    rent = g.save_cat(0, {"side": "income", "name": "اجارهٔ منزل"})
    melli = g.save_bank(0, {"name": "ملی", "opening": 0})

    def cat_total(x):
        return [c for c in g.cats(0) if c["id"] == x][0]["total"]

    def bank_of(x):
        return [b for b in g.bank_balances(0) if b["id"] == x][0]["balance"]

    g.transfer(0, {"from": {"kind": "cust", "id": amir},
                   "to": {"kind": "cat", "id": shop}, "amount": 200})
    check("حواله از مشتری به پوشهٔ هزینه، طلبش را صفر می‌کند",
          near(who(amir)["money"], 0, 0.01), who(amir)["money"])
    check("و همان مبلغ در پوشهٔ هزینه می‌نشیند",
          near(cat_total(shop), 200, 0.01), cat_total(shop))
    check("و هیچ بانکی جابه‌جا نمی‌شود", near(bank_of(melli), 0, 0.01))

    g.transfer(0, {"from": {"kind": "cat", "id": rent},
                   "to": {"kind": "bank", "id": melli}, "amount": 30_000_000})
    check("حواله از پوشهٔ درآمد به بانک، بانک را بالا می‌برد",
          near(bank_of(melli), 30_000_000, 1), bank_of(melli))
    check("و درآمد اجاره ثبت می‌شود", near(cat_total(rent), 30_000_000, 1),
          cat_total(rent))
    check("و هیچ مشتری‌ای بی‌دلیل طلبکار نمی‌شود",
          near(who(amir)["money"], 0, 0.01), who(amir)["money"])

    before_bank = bank_of(melli)
    g.transfer(0, {"from": {"kind": "bank", "id": melli},
                   "to": {"kind": "cust", "id": amir}, "amount": 1_000_000})
    check("حواله از بانک، از بانک کم می‌کند",
          near(bank_of(melli), before_bank - 1_000_000, 1), bank_of(melli))
    check("و طرف مقابل همان‌قدر بدهکار می‌شود",
          near(who(amir)["money"], 1_000_000, 1), who(amir)["money"])
    try:
        g.transfer(0, {"from": {"kind": "bank", "id": melli},
                       "to": {"kind": "cat", "id": shop}, "grams": 5})
        weighty = False
    except g.GoldError:
        weighty = True
    check("حوالهٔ وزنی به بانک و پوشه راه ندارد", weighty)

    # ── تحلیل: what the trades came to ───────────────────────────────────
    g.save_rate(0, {"day": g.today(), "gram18": 10_000_000})
    ana_cust = g.save_customer(0, {"name": "طرفِ معامله"})
    g.add_txn(0, {"kind": "buy", "trade": "gold", "customer_id": ana_cust,
                  "weight": 10, "purity": 750, "rate": 8_000_000,
                  "total": 80_000_000, "cash": True})
    g.add_txn(0, {"kind": "sell", "trade": "gold", "customer_id": ana_cust,
                  "weight": 4, "purity": 750, "rate": 9_000_000,
                  "total": 36_000_000, "cash": True})
    ana = g.analysis(0)
    gold_book = [b for b in ana["books"] if b["key"] == "gold"][0]
    check("تحلیل، سود محقق‌شدهٔ معامله را حساب می‌کند",
          gold_book["realized"] > 0, gold_book["realized"])
    check("و سود روی کاغذِ باقیمانده را جدا نگه می‌دارد",
          gold_book["unrealized"] != 0, gold_book["unrealized"])
    check("تحلیل فقط طلا نیست",
          {b["kind"] for b in ana["books"]} >= {"gold", "coin"},
          {b["kind"] for b in ana["books"]})
    check("سهم هر بازار از سرمایه حساب می‌شود",
          any(m["key"] == "cash" for m in ana["mix"]) and ana["assets"] > 0)
    check("بازار سکه هم رصد می‌شود",
          any(m["kind"] == "coin" for m in ana["market"]), ana["market"])
    return g


def test_read_transfer():
    """«حواله‌خوانی» — the same pair of rows as an ordinary حواله, opposite
    arrow. علی holds a balance WITH the shop and hands part of it to محمد:
    both sides are customers, and — unlike حواله, which forces a money/gold
    toggle — money and weight can move in the same call.
    """
    print("\n── حواله‌خوانی ───────────────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-read-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    ali = g.save_customer(0, {"name": "علی", "open_gold": -10})
    mmd = g.save_customer(0, {"name": "محمد"})

    def who(x):
        return [c for c in g.customer_balances(0) if c["id"] == x][0]

    pos_before = g.position(0)["net_gold"]
    g.transfer(0, {"from": {"kind": "cust", "id": ali},
                   "to": {"kind": "cust", "id": mmd},
                   "grams": 2, "mode": "read"})
    check("حواله‌خوانی حساب دهنده را سبک‌تر می‌کند",
          near(who(ali)["gold"], -8, 0.001), who(ali)["gold"])
    check("و حساب گیرنده را همان‌قدر سنگین‌تر",
          near(who(mmd)["gold"], -2, 0.001), who(mmd)["gold"])
    check("موقعیت خودِ مغازه تکان نمی‌خورد",
          near(g.position(0)["net_gold"], pos_before, 0.001),
          (pos_before, g.position(0)["net_gold"]))
    rows = [t for t in g.txns(0, 900) if t["kind"] == "transfer"]
    check("هر دو نیمه mode='read' دارند",
          len(rows) == 2 and all(t.get("mode") == "read" for t in rows), rows)

    # پول و وزن با هم، در یک فراخوان — چیزی که حواله معمولی اجازه نمی‌دهد. یک
    # جفت مشتریِ تازه، تا اثر دو تراکنشِ بالا قاطیِ این محاسبه نشود.
    hd = g.save_customer(0, {"name": "حسین", "open_money": -5_000, "open_gold": -8})
    rz = g.save_customer(0, {"name": "رضا"})
    g.transfer(0, {"from": {"kind": "cust", "id": hd},
                   "to": {"kind": "cust", "id": rz},
                   "amount": 1_000, "grams": 1, "mode": "read"})
    check("پول و وزن با هم، روی همان حواله‌خوانی — طرفِ دهنده",
          near(who(hd)["money"], -4_000)
          and near(who(hd)["gold"], -7, 0.001), who(hd))
    check("...و طرفِ گیرنده هر دو را می‌گیرد",
          near(who(rz)["money"], -1_000)
          and near(who(rz)["gold"], -1, 0.001), who(rz))

    # حذف یک نیمه، هر دو را می‌برد — همان قرارداد حواله.
    link = [t for t in g.txns(0, 900)
            if t["kind"] == "transfer" and t["customer_id"] == hd][0]["link"]
    one = [t for t in g.txns(0, 900)
           if t["kind"] == "transfer" and t["link"] == link][0]
    g.delete_txn(0, one["id"])
    check("حذف یک نیمهٔ حواله‌خوانی، نیمهٔ دیگرش را هم می‌برد",
          not any(t["link"] == link for t in g.txns(0, 900)), link)

    # سرِ بانک یا پوشه در حالت خوانی راه ندارد — فقط دو مشتری.
    bid = g.save_bank(0, {"name": "بانک ملی"})
    threw = False
    try:
        g.transfer(0, {"from": {"kind": "cust", "id": ali},
                       "to": {"kind": "bank", "id": bid},
                       "amount": 1_000, "mode": "read"})
    except g.GoldError:
        threw = True
    check("حواله‌خوانی به بانک رد می‌شود", threw)

    os.environ.pop("MOHSEN_BASE_DIR", None)
    sys.modules.pop("gold_shop", None)


# ══════════════════════════════════════════════════════════════════════════
# Part 3 — the HTTP surface and the isolation promise
# ══════════════════════════════════════════════════════════════════════════
def test_overhaul():
    """The 2026-08-25 pass: emptied shelves, تخفیف, سود on a delivery, ranges.

    Every one of these is a rule about what the ledger MEANS, not about what a
    screen looks like, which is why they belong here rather than in the browser
    suite: a shelf that quietly keeps a bar nobody owns, or a write-off filed
    as the wrong kind of money, is wrong whether or not anything is painted.
    """
    print("\n── بازنگری: موجودی، تخفیف، سود خروج و بازهٔ تاریخ ────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-over-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    g.save_rate(0, {"day": g.today(), "gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "امیر"})
    # دریافت و پرداخت پول name the account they went through now.
    till = g.ensure_cash_box(0)

    def item(iid):
        return [i for i in g.items(0) if i["id"] == iid][0]

    def shelf():
        return [i["name"] for i in g.items(0) if not i["archived"]]

    # ── an emptied piece leaves the shelf, and comes back if undone ──────
    pile = g.add_txn(0, {"kind": "gold_in", "trade": "melted",
                         "customer_id": cid, "weight": 40, "purity": 995,
                         "tag": "۲۵", "lab": "خواجوی"})
    row = [i for i in g.items(0) if i["cls"] == "melted"][0]
    check("آبشدهٔ ورودی خودش پوشه می‌سازد", row["name"].startswith("آبشده ۹۹۵"),
          row["name"])
    check("و بدون اینکه اسمی بگذاری، توی موجودی هست", row["name"] in shelf())
    half = g.add_txn(0, {"kind": "gold_out", "trade": "melted",
                         "customer_id": cid, "weight": 15, "purity": 995,
                         "item_id": row["id"]})
    check("خروجِ نصفه، پوشه را نگه می‌دارد", row["name"] in shelf(), shelf())
    rest = g.add_txn(0, {"kind": "gold_out", "trade": "melted",
                         "customer_id": cid, "weight": 25, "purity": 995,
                         "item_id": row["id"]})
    check("ولی وقتی کلش خارج شد، از موجودی پاک می‌شود",
          row["name"] not in shelf(), shelf())
    check("و اسمش هم دیگر جایی را اشغال نمی‌کند",
          not [i for i in g.items(0)
               if not i["archived"] and i["cls"] == "melted"])
    # …and the row itself survives, which is the whole reason it is a hide.
    g.delete_txn(0, rest)
    check("اگر آن خروج را حذف کنی، خودش و وزنش برمی‌گردند",
          row["name"] in shelf() and near(item(row["id"])["weight"], 25, .001),
          item(row["id"])["weight"])

    # A finished piece behaves the same way; a coin variety must NOT.
    ring = g.save_item(0, {"name": "انگشتر تکی", "cls": "gold", "weight": 8,
                           "purity": 750})
    coin = g.save_item(0, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.03,
                           "purity": 900, "count": 1,
                           "unit_price": 25_000_000})
    g.add_txn(0, {"kind": "gold_out", "customer_id": cid, "weight": 8,
                  "purity": 750, "item_id": ring})
    check("کار ساختهٔ تمام‌شده هم از موجودی می‌رود",
          "انگشتر تکی" not in shelf(), shelf())
    g.add_txn(0, {"kind": "gold_out", "trade": "coin", "customer_id": cid,
                  "unit": "item:%d" % coin, "count": 1, "delivered": 1})
    check("ولی نوعِ سکه با صفر شدن تعداد نمی‌رود — «ربع ۸۶» باز هم ربع ۸۶ است",
          "ربع ۸۶" in shelf(), shelf())

    # A released name can be used again — by a NEW parcel at the same عیار.
    g.add_txn(0, {"kind": "gold_in", "trade": "melted", "customer_id": cid,
                  "weight": 12, "purity": 995, "tag": "۲۵", "lab": "خواجوی"})
    piles = [i for i in g.items(0) if i["cls"] == "melted" and not i["archived"]]
    check("پوشهٔ خالی‌شده اسمش را آزاد می‌کند، نه اینکه راه را ببندد",
          len(piles) == 2, [p["name"] for p in piles])

    # ── سود روی «خروج جنس»: درصدی روی وزن، تومانی روی پول ────────────────
    c2 = g.save_customer(0, {"name": "سودی"})
    shelf_row = g.save_item(0, {"name": "کار ساخته", "cls": "gold",
                                "weight": 100, "purity": 750})
    g.add_txn(0, {"kind": "gold_out", "customer_id": c2, "weight": 10,
                  "purity": 750, "item_id": shelf_row, "profit_pct": 3})
    st = g.statement(0, c2)
    check("۱۰ گرم با ۳٪ سود، ۱۰٫۳۰۰ گرم روی حساب مشتری می‌آورد",
          near(st["gold"], 10.3, 0.001), st["gold"])
    check("ولی از موجودی فقط همان ۱۰ گرم کم می‌شود",
          near(item(shelf_row)["weight"], 90, 0.001),
          item(shelf_row)["weight"])
    g.add_txn(0, {"kind": "gold_out", "customer_id": c2, "weight": 5,
                  "purity": 750, "item_id": shelf_row,
                  "profit_amt": 1_000_000})
    st = g.statement(0, c2)
    check("سود تومانی روی بدهی تومانی‌اش می‌نشیند",
          near(st["money"], 1_000_000), st["money"])
    check("و درصد سود روی خود ردیف ذخیره می‌شود، تا ویرایش حدس نزند",
          near([r for r in st["rows"] if r["profit_pct"]][0]["profit_pct"], 3),
          [r["profit_pct"] for r in st["rows"]])

    # ── تخفیف: هر دو دفتر، هر کدام به سمت خودش ──────────────────────────
    c3 = g.save_customer(0, {"name": "تخفیفی"})
    g.add_txn(0, {"kind": "money_out", "customer_id": c3, "bank_id": till,
                  "total": 5_000_000})
    g.add_txn(0, {"kind": "gold_in", "customer_id": c3, "weight": 2,
                  "purity": 750, "item_id": shelf_row})
    st = g.statement(0, c3)
    check("پیش از تخفیف: پولی بدهکار و وزنی طلبکار",
          near(st["money"], 5_000_000) and near(st["gold"], -2, .001),
          (st["money"], st["gold"]))
    g.discount(0, {"customer_id": c3})
    st = g.statement(0, c3)
    check("تخفیف، هر دو دفترش را صفر می‌کند",
          near(st["money"], 0) and near(st["gold"], 0, .001),
          (st["money"], st["gold"]))
    d = g.discounts(0)
    check("تخفیفی که دادم، به ضررم بوده", near(d["given_money"], 5_000_000),
          d["given_money"])
    check("تخفیفی که گرفتم، به نفعم بوده", near(d["taken_gold"], 2, .001),
          d["taken_gold"])
    check("و برایندشان یک عدد است", near(d["net_money"], -5_000_000),
          d["net_money"])
    folders = {c["name"]: c for c in g.cats(0)}
    check("تخفیف دادن، در هزینه‌ها می‌نشیند",
          near(folders["تخفیف‌هایی که دادم"]["total"], 5_000_000), folders)
    check("و طرفِ مقابلش پوشهٔ درآمد است",
          folders["تخفیف‌هایی که گرفتم"]["side"] == "income")
    # The two sides are never netted into one folder.
    check("دو سمتِ تخفیف با هم قاطی نمی‌شوند",
          folders["تخفیف‌هایی که دادم"]["side"] == "expense")
    try:
        g.discount(0, {"customer_id": c3})
        check("مانده‌ی صفر، تخفیف نمی‌گیرد", False, "پذیرفت")
    except g.GoldError:
        check("مانده‌ی صفر، تخفیف نمی‌گیرد", True)

    # ── تاریخچهٔ بانک و پوشه، و بازهٔ تاریخ ──────────────────────────────
    bank = g.save_bank(0, {"name": "ملت", "opening": 100_000_000})
    old = (datetime.now() - timedelta(days=40)).strftime("%Y-%m-%d")
    g.add_txn(0, {"kind": "money_in", "customer_id": cid, "bank_id": bank,
                  "total": 30_000_000, "day": old})
    g.add_txn(0, {"kind": "money_out", "customer_id": cid, "bank_id": bank,
                  "total": 10_000_000, "day": g.today()})
    bs = g.bank_statement(0, bank)
    check("بانک هم مثل مشتری، تاریخچهٔ تک‌تک اعمال دارد", len(bs["rows"]) == 2,
          bs["rows"])
    check("آنچه آمده و آنچه رفته، جدا شمرده می‌شود",
          near(bs["in_sum"], 30_000_000) and near(bs["out_sum"], 10_000_000),
          (bs["in_sum"], bs["out_sum"]))
    check("و مانده‌اش با همان عددی می‌خواند که در فهرست بانک‌ها بود",
          near(bs["balance"],
               [b for b in g.bank_balances(0) if b["id"] == bank][0]["balance"]))
    ranged = g.bank_statement(0, bank, frm=g.today())
    check("بازهٔ تاریخ، فقط همان بازه را نشان می‌دهد",
          len(ranged["rows"]) == 1 and ranged["total_rows"] == 2,
          len(ranged["rows"]))
    check("ولی مانده همان مانده‌ی امروز می‌ماند، نه مانده‌ی بازه",
          near(ranged["balance"], bs["balance"]), ranged["balance"])

    cat = g.save_cat(0, {"side": "income", "name": "اجارهٔ مغازه"})
    g.add_txn(0, {"kind": "income", "cat_id": cat, "bank_id": bank,
                  "total": 20_000_000, "day": g.today()})
    cs = g.cat_statement(0, cat)
    check("پوشهٔ درآمد هم تاریخچهٔ خودش را دارد", len(cs["rows"]) == 1)
    check("و مبلغش با ذاتِ خودش گزارش می‌شود، نه با علامت دفتری",
          near(cs["rows"][0]["moved"], 20_000_000)
          and cs["rows"][0]["money"] < 0,
          (cs["rows"][0]["moved"], cs["rows"][0]["money"]))
    check("و هر ردیفش می‌داند از کدام سمت است",
          cs["rows"][0]["cat_side"] == "income")

    st_all = g.statement(0, cid)
    st_new = g.statement(0, cid, frm=g.today())
    check("گردش مشتری هم بازه می‌گیرد",
          st_new["total_rows"] == st_all["total_rows"]
          and st_new["shown"] < st_all["shown"],
          (st_new["shown"], st_all["shown"]))
    check("و مانده‌اش با بازه عوض نمی‌شود",
          near(st_new["money"], st_all["money"]))
    check("بایگانی کارها هم از اول تا آخر می‌آید",
          len(g.txns(0, limit=3000)) >= 10, len(g.txns(0, limit=3000)))
    check("و با دو تاریخ محدود می‌شود",
          len(g.txns(0, limit=3000, frm=old, to=old)) == 1,
          len(g.txns(0, limit=3000, frm=old, to=old)))

    # ── حباب سکه جزو دارایی است ─────────────────────────────────────────
    b = g.balance(0)
    bub = [l for l in b["lines"] if l["key"] == "coin_bubble"]
    if bub:
        check("حباب سکه در بیلان، سمت دارایی نوشته می‌شود",
              bub[0]["group"] == "asset", bub[0])
        check("و در جمع کل هم حساب شده",
              near(b["assets"], sum(l["gold"] for l in b["lines"]
                                    if l["group"] == "asset"), 0.01))


def test_item_history():
    """«این جنس از کی آمد و به کی رفت» — one shelf row's own statement.

    The number to be suspicious of is the running stock. It is walked BACKWARD
    from what is on the shelf right now, because the shelf can also be typed
    into by hand on the item form — so a total added forward from the ledger
    would end at a figure that disagrees with the row it is printed under, and
    it would disagree quietly.
    """
    print("\n── تاریخچهٔ ورود و خروج یک جنس ───────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-hist-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    g.save_rate(0, {"day": g.today(), "gram18": 7_000_000})
    amir = g.save_customer(0, {"name": "امیر"})
    kazem = g.save_customer(0, {"name": "کاظمی"})

    coin = g.save_item(0, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.03,
                           "purity": 900, "count": 0, "unit_price": 25_000_000})
    unit = "item:%d" % coin

    # bought ten from امیر, sold three to کاظمی, and promised two more that
    # have not been handed over.
    g.add_txn(0, {"kind": "buy", "customer_id": amir, "trade": "coin",
                  "unit": unit, "count": 10, "unit_price": 25_000_000,
                  "delivered": 1, "day": "2026-08-01"})
    g.add_txn(0, {"kind": "sell", "customer_id": kazem, "trade": "coin",
                  "unit": unit, "count": 3, "unit_price": 26_000_000,
                  "delivered": 1, "day": "2026-08-10"})
    owed = g.add_txn(0, {"kind": "sell", "customer_id": kazem, "trade": "coin",
                         "unit": unit, "count": 2, "unit_price": 26_500_000,
                         "day": "2026-08-20", "cash": True})

    h = g.item_statement(0, coin)
    rows = h["rows"]                       # newest first, like every card here
    check("هر سه ثبتِ این سکه در تاریخچه هست", len(rows) == 3, len(rows))
    check("و از این‌که شمردنی است خبر دارد", h["counted"])
    check("طرف حساب هر سطر معلوم است",
          [r["customer_name"] for r in rows] == ["کاظمی", "کاظمی", "امیر"],
          [r["customer_name"] for r in rows])

    shelf = [i for i in g.items(0) if i["id"] == coin][0]
    check("قفسه بعد از خرید ۱۰ و فروش ۳، هفت تاست",
          near(shelf["count"], 7), shelf["count"])
    check("و تازه‌ترین سطرِ تاریخچه با همان عدد تمام می‌شود",
          near(rows[0]["run"], 7), rows[0]["run"])
    check("سطر خرید، ورودی مثبت است", near(rows[2]["moved"], 10),
          rows[2]["moved"])
    check("سطر فروش، خروجی منفی است", near(rows[1]["moved"], -3),
          rows[1]["moved"])
    check("و مانده‌ی بعد از خرید، ۱۰ بوده", near(rows[2]["run"], 10),
          rows[2]["run"])

    # The most interesting line on the page: a sale that has not been handed
    # over moved NO coin, and the pile must not read as short because of it.
    check("فروشِ تحویل‌نشده قفسه را تکان نمی‌دهد", near(rows[0]["moved"], 0),
          rows[0]["moved"])
    check("ولی تعهدش روی همان سطر پیداست", near(rows[0]["pend"], -2),
          rows[0]["pend"])

    check("جمع ورودی و خروجی بازه جدا گزارش می‌شود",
          near(h["in_sum"], 10) and near(h["out_sum"], 3),
          (h["in_sum"], h["out_sum"]))
    check("و اول دوره صفر بوده", near(h["opening"], 0), h["opening"])

    # A range narrows what is SHOWN and never what is counted — the same rule
    # every other history in this app follows.
    only = g.item_statement(0, coin, frm="2026-08-05", to="2026-08-15")
    check("بازهٔ تاریخ سطرها را کم می‌کند", len(only["rows"]) == 1,
          len(only["rows"]))
    check("ولی مانده‌ی همان سطر، مانده‌ی واقعی‌اش می‌ماند",
          near(only["rows"][0]["run"], 7), only["rows"][0]["run"])
    check("و کل سطرها را هم گزارش می‌کند", only["total_rows"] == 3,
          only["total_rows"])

    # An آبشده is weighed, not counted, and its history has to answer «از کی
    # خریدم و به کی فروختم» about a pile that may already be gone.
    g.add_txn(0, {"kind": "buy", "customer_id": amir, "trade": "melted",
                  "weight": 40, "purity": 995, "rate": 7_000_000,
                  "day": "2026-08-02"})
    bar = [i for i in g.items(0) if i["cls"] == "melted"][0]
    g.add_txn(0, {"kind": "sell", "customer_id": kazem, "trade": "melted",
                  "item_id": bar["id"], "weight": 40, "purity": 995,
                  "rate": 7_100_000, "delivered": 1, "day": "2026-08-12"})
    hb = g.item_statement(0, bar["id"])
    check("آبشده وزنی است، نه شمردنی", not hb["counted"])
    check("و می‌گوید از کی آمد و به کی رفت",
          [r["customer_name"] for r in hb["rows"]] == ["کاظمی", "امیر"],
          [r["customer_name"] for r in hb["rows"]])
    check("پیله‌ای که خالی شده، تاریخچه‌اش سر جایش است",
          hb["item"]["archived"] == 1 and len(hb["rows"]) == 2,
          (hb["item"]["archived"], len(hb["rows"])))
    check("و آخرین مانده‌اش صفر است", near(hb["rows"][0]["run"], 0, 0.001),
          hb["rows"][0]["run"])

    # Never across ledgers, like every other read in this module.
    try:
        g.item_statement(1, coin)
        check("جنسِ دفترِ دیگری خوانده نمی‌شود", False, "no error")
    except g.GoldError:
        check("جنسِ دفترِ دیگری خوانده نمی‌شود", True)


def test_inventory_archive():
    print("\n── بایگانیِ موجودیِ صفر ─────────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-archive-")
    for m in list(sys.modules):
        if m == "gold_shop": del sys.modules[m]
    import gold_shop as g
    old_flag = g.release_on
    g.release_on = lambda key, session=None: key == "inventory_archive"
    try:
        cid = g.save_customer(0, {"name":"مهران"})
        fid = g.save_folder(0, {"name":"کارخانه اصفهان", "purpose":"archive", "item_cls":"gold"})
        iid = g.save_item(0, {"name":"انگشتر تمام‌شده", "cls":"gold", "weight":0})
        before = dict(g.db().execute("SELECT * FROM gs_item WHERE id=?", (iid,)).fetchone())
        tx_before = g.db().execute("SELECT COUNT(*) FROM gs_txn").fetchone()[0]
        g.archive_item(0, iid, fid)
        after = dict(g.db().execute("SELECT * FROM gs_item WHERE id=?", (iid,)).fetchone())
        check("بایگانی فقط متادیتای جنس را عوض می‌کند",
              all(before[k] == after[k] for k in before if k not in ("archived", "archive_folder_id")), after)
        check("بایگانی تراکنش تازه نمی‌نویسد", g.db().execute("SELECT COUNT(*) FROM gs_txn").fetchone()[0] == tx_before)
        g.restore_item(0, iid)
        check("بازگردانی پوشهٔ فعال را نگه می‌دارد و بایگانی را پاک می‌کند",
              dict(g.db().execute("SELECT * FROM gs_item WHERE id=?", (iid,)).fetchone())["archive_folder_id"] is None)
        for amount in (1, -1):
            g.save_item(0, {"id":iid,"name":"انگشتر تمام‌شده","cls":"gold","weight":amount})
            try: g.archive_item(0, iid, fid); ok=False
            except g.GoldError: ok=True
            check("موجودی %s بایگانی نمی‌شود" % amount, ok)
        g.save_item(0, {"id":iid,"name":"انگشتر تمام‌شده","cls":"gold","weight":0})
        g.add_txn(0, {"kind":"gold_in","customer_id":cid,"trade":"gold","item_id":iid,"weight":1,"purity":750})
        try: g.delete_item(0, iid); deleted=False
        except g.GoldError: deleted=True
        check("حذف سخت، سابقهٔ جنس را جدا نمی‌کند", deleted and g.item_statement(0,iid)["rows"])
        # The two operations share the stock lock: archive either wins while
        # zero, or inbound wins and the row is visibly restored — never hidden stock.
        g.add_txn(0, {"kind":"gold_out","customer_id":cid,"trade":"gold","item_id":iid,"weight":1,"purity":750})
        def race(fn):
            try: return fn()
            except g.GoldError: return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(race, [lambda: g.archive_item(0,iid,fid),
                                 lambda: g.add_txn(0,{"kind":"gold_in","customer_id":cid,"trade":"gold","item_id":iid,"weight":1,"purity":750})]))
        row=dict(g.db().execute("SELECT * FROM gs_item WHERE id=?",(iid,)).fetchone())
        check("رقابت بایگانی و ورود، موجودیِ پنهان نمی‌سازد", row["weight"] > 0 and not row["archived"], row)
        # Every archive shelf uses the same metadata-only contract. Exercise
        # all three separately with a real receipt/history-bearing row.
        for cls, name in (("gold", "ساختهٔ صفر"), ("scrap", "شکستهٔ صفر"),
                          ("melted", "آبشدهٔ صفر")):
            x = g.save_item(0, {"name":name, "cls":cls, "weight":1,
                                "purity":750, "tag":"A" if cls=="melted" else "",
                                "lab":"آزمایش" if cls=="melted" else ""})
            t = g.add_txn(0, {"kind":"gold_out", "customer_id":cid, "trade":cls,
                              "item_id":x, "weight":1, "purity":750})
            af = g.save_folder(0, {"name":"بایگانی "+cls, "purpose":"archive", "item_cls":cls})
            numeric = dict(g.db().execute("SELECT weight,count,real750,cost750,purity,unit_price FROM gs_item WHERE id=?",(x,)).fetchone())
            ledger = (g.customer_balances(0), g.report(0),
                      dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",(t,)).fetchone()),
                      g.item_statement(0,x))
            g.archive_item(0,x,af); g.restore_item(0,x)
            same = (numeric == dict(g.db().execute("SELECT weight,count,real750,cost750,purity,unit_price FROM gs_item WHERE id=?",(x,)).fetchone())
                    and ledger == (g.customer_balances(0), g.report(0),
                                   dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",(t,)).fetchone()),
                                   g.item_statement(0,x)))
            check("%s: بایگانی/بازگردانی به سند، گزارش، رسید و عددها دست نمی‌زند" % cls, same)
    finally:
        g.release_on = old_flag


def _raw(url, method="GET"):
    """A request that does NOT follow redirects — the point of the check."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    op = urllib.request.build_opener(NoRedirect)
    try:
        with op.open(urllib.request.Request(url, method=method)) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def test_http():
    print("\n── مسیرها و جدا بودن از بقیهٔ سیستم ──────────────────────────")
    os.environ.pop("MOHSEN_BASE_DIR", None)
    with IsolatedServer() as srv:
        # Public, on purpose: a manifest fetched without cookies must not 302.
        st, hdr, body = _raw(srv.base_url + "/apps/gold/gold.webmanifest")
        check("مانیفست بدون لاگین باز است", st == 200, st)
        try:
            man = json.loads(body)
        except ValueError:
            man = {}
        check("مانیفست معتبر است و اسکوپ خودش را دارد",
              man.get("scope") == "/apps/gold/", man.get("scope"))
        st, _, ico = _raw(srv.base_url + "/apps/gold/icon-192.png")
        check("آیکون بدون لاگین ساخته و سرو می‌شود",
              st == 200 and ico[:8] == b"\x89PNG\r\n\x1a\n", st)
        st, _, fav = _raw(srv.base_url + "/apps/gold/icon-32.png")
        check("فَوآیکونِ کوچک هم PNG واقعی است",
              st == 200 and fav[:8] == b"\x89PNG\r\n\x1a\n", st)
        st, _, mark = _raw(srv.base_url + "/apps/gold/mark.png")
        check("نشان شفاف رسمی برای رابط سرو می‌شود",
              st == 200 and mark[:8] == b"\x89PNG\r\n\x1a\n", st)

        # Everything else is behind the same gate as the rest of the admin.
        st, hdr, _ = _raw(srv.base_url + "/apps/gold/")
        check("صفحه بدون لاگین به لاگین می‌رود",
              st == 302 and "/login" in (hdr.get("Location") or ""),
              (st, hdr.get("Location")))
        st, _, _ = _raw(srv.base_url + "/api/gold/state")
        check("API بدون لاگین ۴۰۱ می‌دهد", st == 401, st)
        st, _, _ = _raw(srv.base_url + "/api/gold/wipe", method="POST")
        check("پاک‌کردن بدون لاگین ممکن نیست", st in (401, 403), st)

        srv.login()
        j = srv.get("/api/gold/state")
        check("بعد از لاگین state می‌آید", j.get("ok") and "position" in j["state"])
        check("اول کار خالی است", j["state"]["empty"] is True)

        # «داده نمونه» is gone from the product: no route, no rows.
        j = srv.post("/api/gold/demo", {})
        check("مسیر داده نمونه دیگر وجود ندارد", not j.get("ok"), j)
        check("دفتر خالی خالی ماند",
              srv.get("/api/gold/state")["state"]["empty"] is True)
        # The same invented shop, from the test-only fixture.
        seed_isolated(srv, 0)
        s = srv.get("/api/gold/state")["state"]
        check("مشتری‌های نمونه آمدند", len(s["customers"]) >= 5, len(s["customers"]))
        check("بانک‌های نمونه آمدند", len(s["banks"]) >= 3)
        check("ستون هزینه و درآمد هر دو هست",
              any(c["side"] == "expense" for c in s["cats"])
              and any(c["side"] == "income" for c in s["cats"]))
        check("موجودی نمونه آمد", len(s["items"]) >= 5)
        check("چک‌ها آمدند", len(s["cheques"]) >= 3)
        check("نرخ امروز ثبت شد", s["settings"]["gram18"] > 0)
        check("نقره در وزن طلا حساب نشده",
              all(i["w750"] == 0 for i in s["items"] if i["cls"] == "silver"))
        check("سکه در وزن طلا حساب نشده",
              all(i["w750"] == 0 for i in s["items"] if i["cls"] == "coin"))

        cid = s["customers"][0]["id"]
        stx = srv.get("/api/gold/statement?customer=%d" % cid)
        check("صورتحساب مشتری باز می‌شود", stx.get("ok"))
        if stx.get("rows"):
            check("هر سطر مانده دونده دارد",
                  "run_money" in stx["rows"][0] and "run_gold" in stx["rows"][0])

        j = srv.post("/api/gold/txn", {"kind": "sell", "customer_id": cid,
                                       "weight": 5, "purity": 750,
                                       "rate": 7_000_000, "wage_val": 10,
                                       "profit_pct": 7, "vat_pct": 10,
                                       "cash": True})
        check("ثبت فروش از روی HTTP کار می‌کند", j.get("ok"), j.get("error"))
        j = srv.post("/api/gold/txn", {"kind": "sell"})
        check("فروش بدون مشتری رد می‌شود", not j.get("ok"), j)
        j = srv.post("/api/gold/txn", {"kind": "چیز عجیب"})
        check("نوع ناشناخته رد می‌شود", not j.get("ok"))
        n_before = len(srv.get("/api/gold/state")["state"]["customers"])
        j = srv.post("/api/gold/demo", {})
        check("مسیر داده نمونه روی دفتر پر هم چیزی نمی‌نویسد",
              not j.get("ok") and len(srv.get("/api/gold/state")["state"]
                                     ["customers"]) == n_before, j)

        # ── the isolation promise ────────────────────────────────────────
        gold_db = srv.tmp_dir / "data" / "gold-shop.sqlite"
        main_db = srv.tmp_dir / "data" / "mohsen.sqlite"
        check("پایگاه دادهٔ جدا ساخته شد", gold_db.exists())
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % main_db, uri=True)
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        con.close()
        check("هیچ جدولی به mohsen.sqlite اضافه نشده",
              not any(n.startswith("gs_") for n in names),
              [n for n in names if n.startswith("gs_")])

        main_before = main_db.stat().st_size if main_db.exists() else 0
        j = srv.post("/api/gold/wipe", {})
        check("پاک‌کردن کامل جواب می‌دهد", j.get("ok"), j.get("error"))
        check("بعد از پاک‌کردن دوباره خالی است", j["state"]["empty"] is True)
        main_after = main_db.stat().st_size if main_db.exists() else 0
        check("پاک‌کردن به پایگاه دادهٔ اصلی دست نزد",
              main_before == main_after, (main_before, main_after))
        j = srv.get("/api/gold/state")
        check("اپ بعد از پاک‌کردن هنوز باز می‌شود", j.get("ok"))
        j = srv.post("/api/gold/demo", {})
        check("بعد از پاک‌کردن هم داده نمونه‌ای ساخته نمی‌شود",
              not j.get("ok")
              and srv.get("/api/gold/state")["state"]["empty"] is True, j)


def _sess(srv, cookie):
    """A second client with its OWN cookie jar — the point is that it is not
    the admin's session and cannot borrow anything from it."""
    import http.cookiejar
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    return op


def test_accounts():
    print("\n── حساب کاربری جدا و دفتر جدا ────────────────────────────────")
    os.environ.pop("MOHSEN_BASE_DIR", None)
    with IsolatedServer() as srv:
        # The shopkeeper's login screen is public; the app behind it is not.
        st, hdr, body = _raw(srv.base_url + "/apps/gold/login")
        page = body.decode("utf-8")
        check("صفحه ورود عیار بدون لاگین باز است", st == 200, st)
        check("صفحه ورود، رمز مدیر را نمی‌خواهد",
              "ساخت حساب" in page and "رمزم را فراموش کردم" in page)
        check("ثبت‌نام دیگر کد دعوت نمی‌خواهد", "کد دعوت" not in page)
        st, hdr, _ = _raw(srv.base_url + "/apps/gold/")
        check("اپ، مهمان را به ورودِ خودش می‌فرستد (نه لاگین مدیر)",
              st == 302 and hdr.get("Location") == "/apps/gold/login",
              hdr.get("Location"))

        srv.login()          # admin
        j = srv.get("/api/gold/state")
        check("مدیر وارد می‌شود", j.get("ok"))
        check("مدیر بخش کاربران را می‌بیند", "admin" in j["state"])
        check("نشست مدیر علامت admin دارد",
              j["state"]["session"].get("admin") is True)

        # A brand-new client, as if it were the other person's phone.
        import http.cookiejar
        jar = http.cookiejar.CookieJar()
        shop = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))

        def sp(path, body):
            return _post_as(shop, srv, path, body)

        def sg(path):
            try:
                with shop.open(srv.base_url + path) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                return {"ok": False, "error": "HTTP %s" % e.code}

        check("گوشی دوم بدون ورود چیزی نمی‌بیند",
              not sg("/api/gold/state").get("ok"))

        # ── signup is open, and what it asks for is what makes an account
        #    recoverable ────────────────────────────────────────────────
        base = {"username": "zargar", "email": "zargar@shop.ir",
                "phone": "۰۹۱۲۳۴۵۶۷۸۹", "password": "mohsen-gold-1404"}
        j = sp("/api/gold/auth/signup", dict(base, password="short"))
        check("رمز کوتاه رد می‌شود", not j.get("ok"), j)
        j = sp("/api/gold/auth/signup", dict(base, email=""))
        check("بدون ایمیل حساب ساخته نمی‌شود", not j.get("ok"), j)
        j = sp("/api/gold/auth/signup", dict(base, phone=""))
        check("بدون شماره حساب ساخته نمی‌شود", not j.get("ok"), j)
        j = sp("/api/gold/auth/signup", dict(base, email="not-an-email"))
        check("ایمیل بی‌ربط رد می‌شود", not j.get("ok"), j)
        j = sp("/api/gold/auth/signup", base)
        check("هرکسی می‌تواند حساب بسازد", j.get("ok"), j)
        j = sp("/api/gold/auth/signup", dict(base, username="digari"))
        check("با ایمیل تکراری حساب دوم ساخته نمی‌شود", not j.get("ok"), j)

        j = sg("/api/gold/state")
        check("بعد از ساخت حساب، خودش وارد است", j.get("ok"))
        sess = j["state"]["session"]
        check("دفترش خالی است (نه دفتر مدیر)", j["state"]["empty"] is True)
        check("نشستش علامت admin ندارد", sess.get("admin") is False)
        check("بخش کاربران را نمی‌بیند", "admin" not in j["state"])
        check("نسخه‌اش دمو است", sess["plan"]["plan"] == "demo", sess["plan"])
        check("دمو ۳۰ روز اعتبار دارد", sess["plan"]["days_left"] == 30,
              sess["plan"])
        check("دمو قفل نیست", sess["plan"]["locked"] is False)
        # Persian digits typed into the phone box must not become a second person.
        check("شماره به شکل استاندارد ذخیره شد",
              sess["plan"]["phone"] == "09123456789", sess["plan"])

        j = sp("/api/gold/admin/user/create", {"username": "x", "password": "y"})
        check("کاربر عادی نمی‌تواند حساب بسازد", not j.get("ok"), j)
        j = sp("/api/gold/admin/user/delete", {"id": 1})
        check("کاربر عادی نمی‌تواند حساب کسی را پاک کند", not j.get("ok"))
        j = sp("/api/gold/admin/view", {"id": 0})
        check("کاربر عادی نمی‌تواند دفتر کسی را باز کند", not j.get("ok"))

        # ── login by email or phone (username rejected) ──────────
        j = sp("/api/gold/auth/login",
               {"username": "zargar", "password": "mohsen-gold-1404"})
        check("ورود با نام کاربری رد می‌شود", not j.get("ok") and "شماره موبایل یا ایمیل" in (j.get("error") or ""), j)

        for ident, label in (("ZARGAR@SHOP.IR", "ایمیل"),
                             ("09123456789", "شماره")):
            j = sp("/api/gold/auth/login",
                   {"username": ident, "password": "mohsen-gold-1404"})
            check("ورود با %s کار می‌کند" % label, j.get("ok"), (ident, j))

        # The isolation that the whole answer rests on.
        seed_isolated(srv, sg("/api/gold/state")["state"]["session"]["owner"])
        his = sg("/api/gold/state")["state"]
        mine = srv.get("/api/gold/state")["state"]
        check("دفتر او پر شد", len(his["customers"]) >= 5)
        check("دفتر مدیر دست‌نخورده ماند", len(mine["customers"]) == 0,
              len(mine["customers"]))
        srv.post("/api/gold/customer", {"name": "مشتری مدیر"})
        his2 = sg("/api/gold/state")["state"]
        check("مشتری مدیر در دفتر او پیدا نمی‌شود",
              not any(c["name"] == "مشتری مدیر" for c in his2["customers"]))

        # Reaching for another owner's row by id must find nothing.
        his_cust = his["customers"][0]["id"]
        try:
            j = srv.get("/api/gold/statement?customer=%d" % his_cust)
        except urllib.error.HTTPError as e:
            j = {"ok": False, "status": e.code}
        check("مدیر با شناسه، صورتحساب او را نمی‌تواند بخواند",
              not j.get("ok"), j)
        j = srv.post("/api/gold/delete/customer", {"id": his_cust})
        after = sg("/api/gold/state")["state"]
        check("حذف با شناسهٔ دفتر دیگری هیچ اثری ندارد",
              len(after["customers"]) == len(his["customers"]),
              (len(after["customers"]), len(his["customers"])))

        # ── the demo running out ────────────────────────────────────────
        uid = [u for u in srv.get("/api/gold/state")["state"]["admin"]["users"]
               if u["username"] == "zargar"][0]["id"]
        _expire(srv, uid)
        j = sg("/api/gold/state")
        check("دموی تمام‌شده هنوز دفترش را می‌بیند",
              j.get("ok") and len(j["state"]["customers"]) >= 5,
              j.get("error"))
        check("و می‌داند که تمام شده",
              j["state"]["session"]["plan"]["expired"] is True)
        j = sp("/api/gold/customer", {"name": "بعد از انقضا"})
        check("دموی تمام‌شده دیگر نمی‌تواند ثبت کند", not j.get("ok"), j)
        check("و دلیلش را با کد می‌گوید", j.get("gate") == "expired", j)
        j = sg("/api/gold/state")
        check("هیچ‌چیزی از دفترش پاک نشد", len(j["state"]["customers"]) >= 5)

        # The admin unlocks it, and the pen comes back.
        j = srv.post("/api/gold/admin/user/plan",
                     {"id": uid, "plan": "pro", "days": 0})
        check("مدیر او را حرفه‌ای می‌کند", j.get("ok"), j)
        j = sg("/api/gold/state")
        check("حرفه‌ای بدون انقضاست",
              j["state"]["session"]["plan"]["forever"] is True)
        j = sp("/api/gold/customer", {"name": "بعد از حرفه‌ای"})
        check("حالا دوباره می‌تواند ثبت کند", j.get("ok"), j)

        # ── the contact gate, for an account made before it existed ──────
        j = srv.post("/api/gold/admin/user/update", {"id": uid, "email": "",
                                                     "phone": ""})
        check("مدیر می‌تواند مشخصاتش را پاک کند", j.get("ok"), j)
        j = sp("/api/gold/customer", {"name": "بدون ایمیل"})
        check("کاربر بی‌ایمیل نمی‌تواند کار کند", not j.get("ok"), j)
        check("و دلیلش «ایمیل نداری» است", j.get("gate") == "contact", j)
        j = sg("/api/gold/state")
        check("ولی دفترش را هنوز می‌بیند", j.get("ok"))
        check("و اپ می‌داند باید چه بپرسد",
              j["state"]["session"]["plan"]["lock_reason"] == "contact")
        j = sp("/api/gold/auth/contact", {"email": "bad", "phone": "0912…"})
        check("مشخصات بی‌ربط پذیرفته نمی‌شود", not j.get("ok"), j)
        j = sp("/api/gold/auth/contact",
               {"email": "zargar@shop.ir", "phone": "09123456789"})
        # With `account_security` on (this is the test site, every update is
        # on) an email is only ever set through a code that reached it.
        check("ایمیل بدون کد تأیید ثبت نمی‌شود", not j.get("ok") and "کد" in (j.get("error") or ""), j)
        code_j = sp("/api/gold/auth/code", {"purpose": "email", "email": "zargar@shop.ir"})
        check("کد تأیید به ایمیل تازه فرستاده می‌شود", code_j.get("ok") and code_j["code"]["ticket"], code_j)
        live = [r for r in srv.get("/api/gold/state")["state"]["admin"]["resets"]
                if r["ticket"] == code_j["code"]["ticket"]]
        j = sp("/api/gold/auth/contact",
               {"email": "zargar@shop.ir", "phone": "09123456789",
                "ticket": code_j["code"]["ticket"], "code": live[0]["code"] if live else ""})
        check("با ثبت ایمیل و شماره، در باز می‌شود", j.get("ok"), j)
        j = sp("/api/gold/customer", {"name": "بعد از ثبت ایمیل"})
        check("و بلافاصله می‌تواند ثبت کند", j.get("ok"), j)

        # ── «رمزم را فراموش کردم» ───────────────────────────────────────
        nobody = sp("/api/gold/auth/forgot", {"ident": "kes-nist@nowhere.io"})
        check("برای حساب ناموجود هم همان جواب می‌آید",
              nobody.get("ok") and nobody.get("ticket")
              and not nobody.get("dest"), nobody)
        j = sp("/api/gold/auth/forgot",
               {"ident": "zargar@shop.ir", "channel": "email"})
        ticket = j.get("ticket")
        check("درخواست بازیابی پذیرفته شد", j.get("ok") and ticket, j)
        # The resend cooldown is SERVER state and it is two minutes, not the
        # code's ten-minute life. The full contract lives in
        # scripts/test-gold-password-recovery.py; this is the canary.
        check("و مهلت ارسال دوبارهٔ ۱۲۰ ثانیه‌ای را اعلام می‌کند",
              j.get("cooldown") == 120 and 119 <= j.get("resend_in", 0) <= 120
              and j.get("resend_at", 0) > j.get("server_now", 0), j)
        check("و اعتبار کد جدا از آن شمرده می‌شود",
              j.get("expires_at", 0) - j.get("resend_at", 0) > 400, j)
        soon = sp("/api/gold/auth/forgot",
                  {"ident": "zargar@shop.ir", "channel": "email"})
        check("درخواست زودهنگام، کد دومی نمی‌سازد",
              soon.get("issued") is False and soon.get("ticket") == ticket,
              soon)
        # Not even a MASKED destination comes back. «h***@shop.ir» still says
        # this account exists and which provider it uses, so the two answers
        # are asserted to be identical in shape — that is the whole property.
        check("جواب حساب واقعی از جواب حساب ناموجود جدا نیست",
              not j.get("dest")
              and set(j) == set(nobody) and j.get("channel") == "email",
              (j, nobody))
        resets = srv.get("/api/gold/state")["state"]["admin"]["resets"]
        check("مدیر کد را در کنسول می‌بیند", len(resets) == 1, resets)
        code = resets[0]["code"]
        check("کد شش‌رقمی است", len(code) == 6 and code.isdigit(), code)
        j = sp("/api/gold/auth/reset",
               {"ticket": ticket, "code": "000000", "password": "brand-new-99"})
        check("کد اشتباه رد می‌شود", not j.get("ok"), j)
        j = sp("/api/gold/auth/reset",
               {"ticket": ticket, "code": code, "password": "short"})
        check("رمز کوتاه در بازیابی هم رد می‌شود", not j.get("ok"), j)
        j = sp("/api/gold/auth/reset",
               {"ticket": ticket, "code": code, "password": "brand-new-99"})
        check("با کد درست، رمز عوض می‌شود", j.get("ok"), j)
        j = sp("/api/gold/auth/reset",
               {"ticket": ticket, "code": code, "password": "again-again-9"})
        check("همان کد بار دوم کار نمی‌کند", not j.get("ok"), j)
        j = sp("/api/gold/auth/login",
               {"username": "zargar@shop.ir", "password": "mohsen-gold-1404"})
        check("رمز قدیمی بعد از بازیابی نمی‌خورد", not j.get("ok"))
        j = sp("/api/gold/auth/login",
               {"username": "zargar@shop.ir", "password": "brand-new-99"})
        check("رمز بازیابی‌شده کار می‌کند", j.get("ok"), j)
        check("کد مصرف‌شده از کنسول مدیر می‌رود",
              not srv.get("/api/gold/state")["state"]["admin"]["resets"])

        # A wrong login must not reveal whether the name exists.
        a = sp("/api/gold/auth/login", {"username": "zargar@shop.ir", "password": "x"})
        b = sp("/api/gold/auth/login", {"username": "nobody@shop.ir", "password": "x"})
        check("پیام خطای ورود، وجود یا نبود کاربر را لو نمی‌دهد",
              a.get("error") == b.get("error"), (a, b))

        # ── «احاطهٔ کامل»: the admin steps into someone else's ledger ────
        j = srv.post("/api/gold/admin/view", {"id": uid})
        check("مدیر وارد دفتر او می‌شود", j.get("ok"), j)
        seen = j["state"]["session"]
        check("و اپ می‌داند در دفتر کیست",
              (seen.get("viewing") or {}).get("username") == "zargar", seen)
        check("و همان دفتر را می‌بیند، نه دفتر خودش",
              any(c["name"] == "بعد از ثبت ایمیل"
                  for c in j["state"]["customers"]),
              [c["name"] for c in j["state"]["customers"]][:6])
        check("کنسول مدیریت را هم از دست نمی‌دهد", "admin" in j["state"])
        j = srv.post("/api/gold/customer", {"name": "نوشتهٔ مدیر در دفتر او"})
        check("مدیر می‌تواند در دفتر او بنویسد", j.get("ok"), j)
        check("و نوشته در دفتر خود او می‌نشیند",
              any(c["name"] == "نوشتهٔ مدیر در دفتر او"
                  for c in sg("/api/gold/state")["state"]["customers"]))
        j = srv.post("/api/gold/admin/view", {"id": 0})
        check("مدیر برمی‌گردد به دفتر خودش",
              j.get("ok") and not j["state"]["session"].get("viewing"), j)
        check("و دفتر خودش همان است که بود",
              any(c["name"] == "مشتری مدیر"
                  for c in j["state"]["customers"]),
              [c["name"] for c in j["state"]["customers"]])

        # ── the rest of the admin's controls ────────────────────────────
        j = srv.post("/api/gold/admin/user/password",
                     {"id": uid, "password": "set-by-the-admin-1"})
        check("مدیر می‌تواند رمز بگذارد", j.get("ok"), j)
        j = sp("/api/gold/auth/login",
               {"username": "zargar@shop.ir", "password": "set-by-the-admin-1"})
        check("رمزی که مدیر گذاشت کار می‌کند", j.get("ok"), j)
        j = srv.post("/api/gold/admin/user/create",
                     {"username": "shagerd", "password": "another-one-99",
                      "email": "sh@shop.ir", "plan": "demo", "days": 7})
        new_id = j.get("id")
        check("مدیر حساب تازه می‌سازد", j.get("ok") and new_id, j)
        made = [u for u in j["state"]["admin"]["users"] if u["id"] == new_id][0]
        check("و نسخه و مهلتش همانی است که گفت",
              made["plan"] == "demo" and made["days_left"] == 7, made)
        check("حسابی که شماره ندارد، «مشخصات ناقص» علامت می‌خورد",
              made["needs_contact"] is True, made)

        j = srv.post("/api/gold/admin/user/wipe", {"id": uid})
        check("مدیر دفتر یک کاربر را پاک می‌کند", j.get("ok"), j)
        after = sg("/api/gold/state")
        check("دفترش خالی شد ولی حسابش ماند",
              after.get("ok") and after["state"]["empty"] is True, after)

        srv.post("/api/gold/admin/user/active", {"id": uid, "active": False})
        check("حساب غیرفعال، دیگر وارد نمی‌شود",
              not sg("/api/gold/state").get("ok"))
        j = sp("/api/gold/auth/login",
               {"username": "zargar@shop.ir", "password": "set-by-the-admin-1"})
        check("و به کاربر گفته می‌شود که مدیر بسته است",
              not j.get("ok") and "مدیر" in (j.get("error") or ""), j)
        srv.post("/api/gold/admin/user/delete", {"id": uid})
        users = srv.get("/api/gold/state")["state"]["admin"]["users"]
        check("مدیر می‌تواند حساب را کامل حذف کند",
              not any(u["username"] == "zargar" for u in users))


def _expire(srv, uid):
    """Push an account's plan into the past, the way thirty days would.

    Reached through the admin's own route rather than by editing the file: a
    test that writes SQL is testing SQL, and the thing under test here is the
    rule the route enforces.
    """
    srv.post("/api/gold/admin/user/plan",
             {"id": uid, "plan": "demo", "until": "2020-01-01"})


def test_migration():
    """A database written by the pre-ownership build must survive the upgrade.

    The module was live for a few hours without per-user ledgers, so this is
    not hypothetical: those rows are the admin's, and they must all land on
    owner 0 with nothing lost and nothing leaked into a new user's ledger.
    """
    print("\n── مهاجرت از نسخهٔ قبل از «دفتر جدا» ─────────────────────────")
    import sqlite3
    base = tempfile.mkdtemp(prefix="gold-mig-")
    os.makedirs(os.path.join(base, "data"))
    con = sqlite3.connect(os.path.join(base, "data", "gold-shop.sqlite"))
    con.executescript("""
    CREATE TABLE gs_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE gs_customer (id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL, kind TEXT DEFAULT 'مشتری', phone TEXT DEFAULT '',
      note TEXT DEFAULT '', color TEXT DEFAULT '', open_money REAL DEFAULT 0,
      open_gold REAL DEFAULT 0, credit_limit REAL DEFAULT 0,
      archived INTEGER DEFAULT 0, created_at TEXT NOT NULL);
    CREATE TABLE gs_rate (day TEXT PRIMARY KEY, mesghal REAL DEFAULT 0,
      gram18 REAL DEFAULT 0, ounce REAL DEFAULT 0, usd REAL DEFAULT 0,
      coins TEXT DEFAULT '{}', saved_at TEXT NOT NULL);
    INSERT INTO gs_meta VALUES('gram18','7450000');
    INSERT INTO gs_customer(name,created_at) VALUES('مشتری قدیمی','x');
    INSERT INTO gs_rate VALUES('2026-08-18',0,7450000,0,0,'{}','x');
    """)
    con.commit()
    con.close()

    os.environ["MOHSEN_BASE_DIR"] = base
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    st = g.state(0)
    check("مشتری قدیمی به دفتر مدیر رسید",
          [c["name"] for c in st["customers"]] == ["مشتری قدیمی"],
          st["customers"])
    check("تنظیمات قدیمی سر جایش ماند", st["settings"]["gram18"] == 7450000)
    check("نرخ قدیمی سر جایش ماند",
          [r["day"] for r in st["rates"]] == ["2026-08-18"])
    uid = g.signup({"username": "newguy", "password": "password123",
                    "email": "new@guy.ir", "phone": "09120000000"})
    check("کاربر تازه دفتر خالی می‌گیرد", g.is_empty(uid))
    check("کاربر تازه مشتری مدیر را نمی‌بیند",
          len(g.customer_balances(uid)) == 0)
    check("کاربر تازه، دموی ۳۰ روزه می‌گیرد",
          g.plan_state(g.user_row(uid))["days_left"] == 30)
    os.environ.pop("MOHSEN_BASE_DIR", None)


def test_grandfathering():
    """An account that existed BEFORE plans existed must not be locked out.

    Those people were invited by hand, one at a time, and were already keeping
    a real ledger. Dropping them into a thirty-day trial that started the day
    of the upgrade would take a working shop's pen away for no reason anybody
    could explain, so the migration puts every pre-existing account straight on
    the unlimited plan.
    """
    print("\n── حساب‌های قبل از «دمو و حرفه‌ای» ───────────────────────────")
    import sqlite3
    base = tempfile.mkdtemp(prefix="gold-plan-")
    os.makedirs(os.path.join(base, "data"))
    con = sqlite3.connect(os.path.join(base, "data", "gold-shop.sqlite"))
    con.executescript("""
    CREATE TABLE gs_user (id INTEGER PRIMARY KEY AUTOINCREMENT,
      username TEXT NOT NULL UNIQUE COLLATE NOCASE, salt TEXT NOT NULL,
      hash TEXT NOT NULL, iters INTEGER NOT NULL, display TEXT DEFAULT '',
      active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
      last_login TEXT DEFAULT '');
    INSERT INTO gs_user(username,salt,hash,iters,created_at)
      VALUES('ghadimi','aa','bb',1000,'2026-08-19T10:00:00+03:30');
    """)
    con.commit()
    con.close()

    os.environ["MOHSEN_BASE_DIR"] = base
    sys.modules.pop("gold_shop", None)
    import gold_shop as g

    old = g.user_row(1)
    st = g.plan_state(old)
    check("حساب قدیمی حرفه‌ای شد، نه دمو", st["plan"] == "pro", st)
    check("و انقضا ندارد", st["forever"] is True, st)
    check("ولی چون ایمیل ندارد، هنوز باید بپرسیم",
          st["lock_reason"] == "contact", st)
    try:
        g.assert_writable({"admin": False, "plan": st})
        check("حساب قدیمیِ بی‌ایمیل جلویش گرفته می‌شود", False)
    except g.GoldGate as e:
        check("حساب قدیمیِ بی‌ایمیل جلویش گرفته می‌شود", e.code == "contact", e)
    g.set_contact(1, {"email": "g@h.ir", "phone": "09120001122"})
    st = g.plan_state(g.user_row(1))
    check("و با ثبت مشخصات، بدون هیچ مهلتی کارش را ادامه می‌دهد",
          st["locked"] is False and st["forever"] is True, st)
    os.environ.pop("MOHSEN_BASE_DIR", None)
    sys.modules.pop("gold_shop", None)


def test_page_served():
    print("\n── صفحهٔ اپ ─────────────────────────────────────────────────")
    with IsolatedServer() as srv:
        srv.login()
        with srv.opener.open(srv.base_url + "/apps/gold/") as r:
            html = r.read().decode("utf-8")
        check("صفحه سرو می‌شود", len(html) > 20000, len(html))
        check("راست‌چین است", 'dir="rtl"' in html)
        check("مانیفست خودش را لینک کرده",
              "/apps/gold/gold.webmanifest" in html)
        check("به قلم سیستم وصل است", "/fonts/Vazirmatn.woff2" in html)
        # The shell is ONE file: it paints without waiting on a second
        # request. It used to make a single exception for the shared PWA
        # registrar, and that exception is gone — the shop answers on two
        # domains now and has to register its worker under whichever scope it
        # was opened by, which the shared script's fixed list cannot express.
        # Inlining it removed the last blocking request as well.
        check("استایل همچنان داخل خود صفحه است",
              'rel="stylesheet"' not in html)
        # Four inline <script> tags: theme before the first paint, PWA install
        # prompting, worker registration, and the app itself. None may be
        # fetched over the network.
        check("هیچ اسکریپت بیرونی‌ای نمانده",
              html.count("<script") == 4
              and not re.findall(r"<script\b[^>]*\bsrc\s*=", html, re.I),
              "%d script, %d external" %
              (html.count("<script"),
               len(re.findall(r"<script\b[^>]*\bsrc\s*=", html, re.I))))
        check("تم قبل از اولین نقاشی صفحه اعمال می‌شود",
              html.index("goldTheme") < html.index("<style"), None)
        check("وضعیت نرخ زنده و بروزرسانی فوری روی صفحه هستند",
              "rateLiveBar" in html and 'data-act="refresh-rate"' in html)
        check("ورود دستی فقط پشتیبان اضطراری مانده",
              "ورود دستی اضطراری" in html and "manual-rate" in html)
        check("سرویس‌ورکر زیر دامنهٔ خودش سرو می‌شود",
              srv.opener.open(
                  srv.base_url + "/apps/gold/service-worker.js"
              ).headers.get("Content-Type", "").startswith("text/javascript"))


def test_melt():
    """دو عیار و ذوبکاری — Mohsen's own worked example, to the third decimal.

    «ما یک گردنبند ۷۵۰ از مشتری تحویل گرفتیم به وزن ۱۰ گرم. من میام با عیار
    ۷۴۰ میخرم، یعنی باید تو طلب مشتری من به جای ۱۰ گرم باشه ۹/۸۶۶. …ذوب
    کردیم، تیکه‌ی ما در اومد ۹/۹۵۰ گرم با عیار ۷۴۷ … پس اینجا ما عملا ۰/۰۴۴
    گرم از ذوب این طلا سود کردیم.»

    Every number below is his. The point of pinning them is that this feature
    is a difference between two nearly equal weights: an error that would be
    invisible anywhere else in the app — a basis rounded one step too early, a
    reversal that recomputes a share instead of restoring it — moves the answer
    by a whole unit of the thing being measured.
    """
    print("\n── دو عیار و ذوبکاری ─────────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-melt-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    amir = g.save_customer(0, {"name": "امیر"})

    # ── the purchase: ten grams of 750, taken at 740 ────────────────────────
    tid = g.add_txn(0, {"kind": "gold_in", "trade": "scrap",
                        "customer_id": amir, "weight": 10,
                        "purity": 740, "purity_real": 750})
    row = [t for t in g.txns(0) if t["id"] == tid][0]
    check("طلب مشتری روی عیار برداشت می‌نشیند، نه وزن خام",
          near(row["gold"], -9.867, 0.001), row["gold"])

    pot = [p for p in g.melt_pot(0) if p["cls"] == "scrap"][0]
    check("پوشهٔ شکسته وزن خام را نگه می‌دارد", near(pot["weight"], 10, 0.001))
    check("و عیار واقعی را جدا می‌داند", near(pot["avg_purity"], 750, 0.01))
    check("و می‌داند روی چه عیاری برداشته شده",
          near(pot["cost_purity"], 740, 0.01))
    check("سوپاپ اطمینان حساب می‌شود", near(pot["margin"], 0.133, 0.001))

    # ── the melt: 9.950 out at 747 ──────────────────────────────────────────
    mid = g.save_melt(0, {"lines": [{"item_id": pot["id"], "weight": 10}],
                          "out_weight": 9.950, "out_purity": 747})
    m = g.melts(0)[0]
    check("خرجِ ذوب همان چیزی است که پولش داده شده",
          near(m["in_cost"], 9.867, 0.001), m["in_cost"])
    check("خروجی به معادل ۷۵۰ ترجمه می‌شود",
          near(m["out750"], 9.910, 0.001), m["out750"])
    check("کسر وزن کوره", near(m["loss_weight"], 0.050, 0.001))
    check("کسر عیار نسبت به تخمین، جدا گزارش می‌شود",
          near(m["real_diff"], -0.090, 0.001), m["real_diff"])
    check("سود ذوب دقیقاً ۰٫۰۴۴ گرم است — عددِ خودِ محسن",
          near(m["profit"], 0.044, 0.0005), m["profit"])

    # ── the bar carries the cost basis forward ──────────────────────────────
    bar = [i for i in g.items(0) if i["cls"] == "melted"][0]
    check("آبشدهٔ درآمده هم می‌داند چقدر برایمان آب خورده",
          near(bar["cost750"], 9.867, 0.001), bar.get("cost750"))

    # ── and it all reverses, exactly ────────────────────────────────────────
    g.delete_melt(0, mid)
    pot = [p for p in g.melt_pot(0) if p["cls"] == "scrap"][0]
    check("برگرداندن ذوب، وزن را به پوشه‌اش برمی‌گرداند",
          near(pot["weight"], 10, 0.0005))
    check("و خرجش را هم دقیقاً برمی‌گرداند",
          near(pot["cost750"], 9.86667, 0.0005), pot["cost750"])

    # A sale out of a MIXED pot draws a proportional share, and undoing that
    # sale must put back what it took — not a share of a pot that has since
    # moved. This is the drift that would silently flatter every later melt.
    g.add_txn(0, {"kind": "gold_in", "trade": "scrap", "customer_id": amir,
                  "weight": 20, "purity": 730, "purity_real": 740})
    before = [p for p in g.melt_pot(0) if p["cls"] == "scrap"][0]
    out = g.add_txn(0, {"kind": "gold_out", "trade": "scrap",
                        "customer_id": amir, "weight": 12, "purity": 750,
                        "item_id": before["id"]})
    g.delete_txn(0, out)
    after = [p for p in g.melt_pot(0) if p["cls"] == "scrap"][0]
    check("خروج از پوشهٔ مخلوط و حذفش، هیچ چیز را جابه‌جا نمی‌کند",
          near(after["cost750"], before["cost750"], 0.0005)
          and near(after["real750"], before["real750"], 0.0005),
          "%s vs %s" % (after["cost750"], before["cost750"]))

    # ── the guards ──────────────────────────────────────────────────────────
    try:
        g.add_txn(0, {"kind": "gold_in", "trade": "scrap",
                      "customer_id": amir, "weight": 5,
                      "purity": 750, "purity_real": 740})
        check("عیار واقعیِ کمتر از عیار خرید رد می‌شود", False)
    except g.GoldError:
        check("عیار واقعیِ کمتر از عیار خرید رد می‌شود", True)

    try:
        g.save_melt(0, {"lines": [{"item_id": after["id"], "weight": 9999}],
                        "out_weight": 9000, "out_purity": 750})
        check("بیشتر از موجودیِ پوشه توی کوره نمی‌رود", False)
    except g.GoldError:
        check("بیشتر از موجودیِ پوشه توی کوره نمی‌رود", True)

    # A hand-edited shelf row must drag its basis with it, or the next melt
    # reports profit that never happened and nothing on screen looks wrong.
    p = [x for x in g.melt_pot(0) if x["cls"] == "scrap"][0]
    g.save_item(0, {"id": p["id"], "name": p["name"], "cls": "scrap",
                    "weight": p["weight"] * 2, "purity": p["avg_purity"]})
    p2 = [x for x in g.melt_pot(0) if x["cls"] == "scrap"][0]
    check("ویرایش دستیِ وزن، خرج و عیار را هم با خودش می‌برد",
          near(p2["cost_purity"], p["cost_purity"], 0.05),
          "%s vs %s" % (p2["cost_purity"], p["cost_purity"]))

    # An entry written before this feature existed says nothing about a real
    # عیار, and must go on meaning exactly what it always meant.
    tray = g.save_item(0, {"name": "قفسهٔ ورودی", "cls": "gold",
                           "purity": 750, "weight": 0})
    old = g.add_txn(0, {"kind": "gold_in", "trade": "gold",
                        "customer_id": amir, "item_id": tray,
                        "weight": 10, "purity": 750})
    orow = [t for t in g.txns(0) if t["id"] == old][0]
    check("ثبت تک‌عیاری همان‌طور می‌ماند که بود",
          near(orow["gold"], -10.0, 0.001), orow["gold"])

    # ── the two the browser found ───────────────────────────────────────────
    # The season card and the list under it are the same subtraction; rounding
    # the totals before taking it made them print different numbers on one
    # screen. This is the third place that trap appeared, so it is pinned.
    p3 = [x for x in g.melt_pot(0) if x["cls"] == "scrap"][0]
    g.save_melt(0, {"lines": [{"item_id": p3["id"], "weight": 10}],
                    "out_weight": 9.950, "out_purity": 747})
    one = [m for m in g.melts(0)][0]
    rep = g.melt_report(0, 180)
    check("کارت فصل با ردیف زیرش یک عدد می‌گوید",
          near(rep["profit"], one["profit"], 0.0005),
          "%s vs %s" % (rep["profit"], one["profit"]))

    # ── هزینهٔ ذوبکاری ──────────────────────────────────────────────────────
    # Paid in metal: the melter keeps grams off the bar, so what reaches the
    # shelf is the difference — and the profit has to be judged on THAT, or
    # every melt reports a gram the shop never received.
    p4 = [x for x in g.melt_pot(0) if x["cls"] == "scrap"][0]
    fee_in = min(20.0, p4["weight"])
    before_bars = {i["id"] for i in g.items(0) if i["cls"] == "melted"}
    fid = g.save_melt(0, {"lines": [{"item_id": p4["id"], "weight": fee_in}],
                          "out_weight": 20.0, "out_purity": 750,
                          "fee_weight": 0.2, "pile": "آبشدهٔ ذوبکاری"})
    fm = [m for m in g.melts(0) if m["id"] == fid][0]
    check("وزن رسیده به موجودی، هزینهٔ ذوبکاری را کم دارد",
          near(fm["net_weight"], 19.8, 0.0005), fm["net_weight"])
    check("وزن خامِ از کوره دست‌نخورده می‌ماند",
          near(fm["out_weight"], 20.0, 0.0005), fm["out_weight"])
    check("سود ذوب روی همان چیزی حساب می‌شود که گرفتیم",
          near(fm["profit"], fm["net750"] - fm["in_cost"], 0.0005),
          "%s vs %s" % (fm["profit"], fm["net750"] - fm["in_cost"]))
    check("کسر عیار نسبت به تخمین، هزینهٔ ذوبکاری تویش نیست",
          near(fm["real_diff"], fm["out750"] - fm["in_real"], 0.0005))
    bar_f = [i for i in g.items(0)
             if i["cls"] == "melted" and i["id"] not in before_bars][0]
    check("آبشدهٔ روی شلف هم همان وزن خالص است",
          near(bar_f["weight"], 19.8, 0.0005), bar_f["weight"])
    check("و توی همان پوشه‌ای نشست که خواسته بودیم",
          bar_f["name"] == "آبشدهٔ ذوبکاری", bar_f["name"])
    rep_f = g.melt_report(0, 180)
    check("گزارش فصل هم هزینهٔ ذوبکاری را می‌بیند",
          near(rep_f["fee_weight"], 0.2, 0.0005), rep_f["fee_weight"])

    # Undoing it must take the NET off the bar. Taking the gross off would
    # leave the pile short by exactly the melter's fee, forever.
    g.delete_melt(0, fid)
    check("برگرداندنِ ذوبِ کارمزددار، آبشده را کاملاً برمی‌دارد",
          not [i for i in g.items(0)
               if i["id"] == bar_f["id"] and not i["archived"]],
          [i for i in g.items(0) if i["id"] == bar_f["id"]])

    try:
        g.save_melt(0, {"lines": [{"item_id": p4["id"], "weight": 1}],
                        "out_weight": 5, "out_purity": 750, "fee_weight": 9})
        check("هزینهٔ ذوبکاریِ بزرگ‌تر از خود آبشده رد می‌شود", False)
    except g.GoldError:
        check("هزینهٔ ذوبکاریِ بزرگ‌تر از خود آبشده رد می‌شود", True)

    # ── سکه هم ذوب می‌شود ───────────────────────────────────────────────────
    # «هر چیزی که توی موجودی‌هام هست را ممکن است یک روزی بخواهم ذوب کنم.» A
    # coin is COUNTED, and its `weight` column is the weight of ONE of them —
    # so the melt must take دانه off the count and never a gram off that
    # column, or the row starts lying about the next coin.
    coin = g.save_item(0, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.032,
                           "purity": 900, "count": 5, "unit_price": 90_000_000})
    cand = [x for x in g.melt_pot(0) if x["id"] == coin][0]
    check("سکه توی فهرست ذوب می‌آید", cand["cls"] == "coin")
    check("و وزن کل کیسه را می‌گوید، نه وزن یک دانه",
          near(cand["weight"], 5 * 2.032, 0.0005), cand["weight"])
    check("ولی وزن یک دانه را هم جدا نگه می‌دارد",
          near(cand["unit_weight"], 2.032, 0.0005), cand["unit_weight"])

    cid_m = g.save_melt(0, {"lines": [{"item_id": coin, "count": 2}],
                            "out_weight": 4.0, "out_purity": 900})
    cm = [m for m in g.melts(0) if m["id"] == cid_m][0]
    check("دو دانه سکه یعنی وزن دو دانه رفت توی بوته",
          near(cm["in_weight"], 4.064, 0.0005), cm["in_weight"])
    check("خرجش عیارِ خود سکه است، نه صفر",
          near(cm["in_cost"], 4.064 * 900 / 750.0, 0.0005), cm["in_cost"])
    crow = [i for i in g.items(0) if i["id"] == coin][0]
    check("از تعداد سکه کم شد", near(crow["count"], 3, 0.0005), crow["count"])
    check("و وزن یک دانه دست‌نخورده ماند",
          near(crow["weight"], 2.032, 0.0005), crow["weight"])

    g.delete_melt(0, cid_m)
    crow = [i for i in g.items(0) if i["id"] == coin][0]
    check("برگرداندنش، دانه‌ها را برمی‌گرداند نه گرم‌ها",
          near(crow["count"], 5, 0.0005) and near(crow["weight"], 2.032, 0.0005),
          "%s دانه، هر دانه %s" % (crow["count"], crow["weight"]))

    try:
        g.save_melt(0, {"lines": [{"item_id": coin, "count": 99}],
                        "out_weight": 100, "out_purity": 900})
        check("بیشتر از تعداد سکه‌ها توی کوره نمی‌رود", False)
    except g.GoldError:
        check("بیشتر از تعداد سکه‌ها توی کوره نمی‌رود", True)

    # A shelf that is not gold has no business in a gold melt: its عیار
    # arithmetic would be arithmetic about nothing.
    dollars = g.save_item(0, {"name": "دلار", "cls": "currency", "count": 100,
                              "unit_price": 900_000})
    check("ارز اصلاً توی فهرست ذوب نمی‌آید",
          not [x for x in g.melt_pot(0) if x["id"] == dollars])
    try:
        g.save_melt(0, {"lines": [{"item_id": dollars, "count": 1}],
                        "out_weight": 1, "out_purity": 750})
        check("و اگر کسی زورش کند، رد می‌شود", False)
    except g.GoldError:
        check("و اگر کسی زورش کند، رد می‌شود", True)

    # ── the shelf is not named after the furnace ────────────────────────────
    # «کلاً لازم نیست توی موجودی چیزی به نام قوطی ذوب باشد.» Broken gold is
    # stock: it may be sold on exactly as it is, and it goes to a furnace only
    # when Mohsen says so — in the ذوب tab, off any shelf he likes.
    check("پوشهٔ پیش‌فرضِ شکسته دیگر «قوطی ذوب» نیست",
          g.SCRAP_POT == "طلای شکسته", g.SCRAP_POT)
    check("و هیچ ردیفی توی موجودی این اسم را ندارد",
          not [i for i in g.items(0) if i["name"] == "قوطی ذوب"])

    # A table added later and left out of the wipe list survives it, and its
    # rows then point at customers and shelves that no longer exist.
    g.wipe_all(0)
    check("پاک‌کردن دفتر، ذوب‌ها را هم می‌برد", not g.melts(0), g.melts(0))
    check("و گزارش فصل هم صفر می‌شود", g.melt_report(0, 180)["count"] == 0)


def test_trial_length():
    """The free trial is a setting, not a constant.

    Mohsen sets it in the admin console and every self-service signup opens on
    it. Three things have to agree or the door tells a lie: the promo line on
    the login page, the expiry the new row is written with, and the answer the
    signup call gives back.
    """
    print("\n── مدت نسخهٔ دمو ─────────────────────────────────────────────")
    os.environ.pop("MOHSEN_BASE_DIR", None)
    with IsolatedServer() as srv:
        page = _raw(srv.base_url + "/apps/gold/login")[2].decode("utf-8")
        check("صفحهٔ ورود، پیش‌فرض ۳۰ روز را تزریق می‌کند",
              "window.GOLD_TRIAL_DAYS = 30;" in page)

        srv.login()
        st = srv.get("/api/gold/state")["state"]
        check("کنسول مدیر مدت فعلی را می‌داند",
              st["admin"]["signup_days"] == 30, st["admin"].get("signup_days"))

        j = srv.post("/api/gold/admin/signup-days", {"days": 7})
        check("مدیر مدت را عوض می‌کند", j.get("signup_days") == 7, j)
        check("و در وضعیتِ برگشتی هم همان است",
              j["state"]["admin"]["signup_days"] == 7)

        for bad in (0, -3, 4000, "سلام"):
            j = srv.post("/api/gold/admin/signup-days", {"days": bad})
            check("مدت بی‌معنی «%s» رد می‌شود" % bad, not j.get("ok"), j)

        page = _raw(srv.base_url + "/apps/gold/login")[2].decode("utf-8")
        check("صفحهٔ ورود همان عدد تازه را تبلیغ می‌کند",
              "window.GOLD_TRIAL_DAYS = 7;" in page
              and "window.GOLD_TRIAL_DAYS = 30;" not in page)

        # A brand-new client, as if it were somebody else's phone.
        jar = __import__("http.cookiejar", fromlist=["cookiejar"]).CookieJar()
        shop = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))
        req = urllib.request.Request(
            srv.base_url + "/api/gold/auth/signup",
            data=json.dumps({"username": "tazevared",
                             "password": "mohsen-gold-1404",
                             "email": "taze@shop.ir",
                             "phone": "09121110000"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with shop.open(req) as r:
            j = json.loads(r.read())
        check("ثبت‌نام تازه همان مدت را می‌گیرد", j.get("days") == 7, j)
        with shop.open(srv.base_url + "/api/gold/state") as r:
            mine = json.loads(r.read())["state"]
        check("و ساعتش هم روی همان کوک شده",
              mine["session"]["plan"]["days_left"] == 7,
              mine["session"]["plan"])
        # The countdown bar draws `days_left / days_total`. Hard-coding thirty
        # there made day one of a seven-day trial look nearly over.
        check("و طولِ کلِ دوره را هم می‌داند",
              mine["session"]["plan"]["days_total"] == 7,
              mine["session"]["plan"].get("days_total"))
        # The one thing this must NOT do: reach into anybody's books.
        check("کاربر عادی به این تنظیم دست ندارد",
              not _post_as(shop, srv, "/api/gold/admin/signup-days",
                           {"days": 365}).get("ok"))
        srv.login()
        check("و مقدارش هم عوض نشده",
              srv.get("/api/gold/state")["state"]["admin"]["signup_days"] == 7)


def _post_as(opener, srv, path, body):
    """POST as somebody else's phone — its own jar, its own CSRF token."""
    return post_as(opener, srv.base_url, path, body)


def test_goods():
    """کالا: a phone is not gold and not a dollar.

    Mohsen: «کالا نه طلاست نه دلار… و قیمتاشون هر روز عوض میشه و باید بتونم
    هروقت دلم خواست تغییر بدم چون برای بیلان مهم هست». So a کالا row carries
    no `unit` at all: nothing prices it but the shop, and بیلان has to count
    whatever price is on the row TODAY.
    """
    print("\n── کالا ─────────────────────────────────────────────────────")
    os.environ.pop("MOHSEN_BASE_DIR", None)
    base = tempfile.mkdtemp(prefix="gold-goods-")
    os.makedirs(os.path.join(base, "data"))
    os.environ["MOHSEN_BASE_DIR"] = base
    sys.modules.pop("gold_shop", None)
    import gold_shop as g

    g.save_settings(0, {"gram18": 7_450_000})
    g.save_rate(0, {"day": g.today(), "gram18": 7_450_000})
    iid = g.save_item(0, {"name": "گوشی سامسونگ", "cls": "stone",
                          "count": 3, "unit_price": 40_000_000})
    row = [i for i in g.items(0) if i["id"] == iid][0]
    check("کالا بدون «دقیقاً چیست» ذخیره می‌شود", row["unit"] == "", row["unit"])
    check("ارزشش تعداد × قیمت خودش است",
          near(row["value"], 120_000_000), row["value"])
    check("و بی‌واحد بودن، موجودیِ قابل فروش را صفر نمی‌کند",
          near(row["free"], 3, 0.001), row["free"])
    check("وزن طلایی هم برایش ساخته نمی‌شود", row["w750"] == 0, row["w750"])
    line = [l for l in g.balance(0)["lines"] if l["key"] == "stone"]
    check("بیلان همین عدد را می‌شمارد",
          line and near(line[0]["money"], 120_000_000), line)

    # The whole point of the price field: it is edited, often.
    g.save_item(0, {"id": iid, "name": "گوشی سامسونگ", "cls": "stone",
                    "count": 3, "unit_price": 45_000_000})
    line = [l for l in g.balance(0)["lines"] if l["key"] == "stone"][0]
    check("قیمت تازه، همان لحظه در بیلان می‌نشیند",
          near(line["money"], 135_000_000), line)

    os.environ.pop("MOHSEN_BASE_DIR", None)
    sys.modules.pop("gold_shop", None)


def test_opening_doc():
    """Registration is a document, and it is the first history row."""
    print("\n── افتتاحیهٔ مشتری ──────────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-open-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g

    zero = g.save_customer(0, {"name": "__ayar_test_zero"})
    st = g.statement(0, zero)
    check("مشتری صفر هم افتتاحیه دارد",
          len(st["rows"]) == 1 and st["rows"][0]["kind"] == "open",
          st["rows"])
    check("و افتتاحیهٔ صفر مانده را تکان نمی‌دهد",
          near(st["money"], 0) and near(st["gold"], 0, 0.001),
          (st["money"], st["gold"]))

    debtor = g.save_customer(0, {"name": "__ayar_test_debtor",
                                 "open_money": 12_000_000, "open_gold": 4.5})
    st = g.statement(0, debtor)
    check("طلبکار/بدهکار: افتتاحیه اولین رکورد است",
          st["rows"] and st["rows"][-1]["kind"] == "open",
          [r["kind"] for r in st["rows"]])
    check("و مبلغ افتتاحیه روی همان سند است",
          near(st["rows"][-1]["money"], 12_000_000) and
          near(st["rows"][-1]["gold"], 4.5, 0.001),
          (st["rows"][-1].get("money"), st["rows"][-1].get("gold")))
    check("ماندهٔ مشتری همان افتتاحیه است، دوبار شمرده نمی‌شود",
          near(st["money"], 12_000_000) and near(st["gold"], 4.5, 0.001),
          (st["money"], st["gold"]))
    bal = [c for c in g.customer_balances(0) if c["id"] == debtor][0]
    check("کارت مشتری هم همان مانده را می‌گوید",
          near(bal["money"], 12_000_000) and near(bal["gold"], 4.5, 0.001),
          (bal["money"], bal["gold"]))

    creditor = g.save_customer(0, {"name": "__ayar_test_creditor",
                                   "open_money": -8_000_000, "open_gold": -2})
    st = g.statement(0, creditor)
    check("طلبکار: علامت منفی روی افتتاحیه می‌ماند",
          near(st["rows"][-1]["money"], -8_000_000) and
          near(st["rows"][-1]["gold"], -2, 0.001),
          (st["rows"][-1].get("money"), st["rows"][-1].get("gold")))

    g.save_customer(0, {"id": debtor, "name": "__ayar_test_debtor",
                        "open_money": 1_000_000, "open_gold": 1})
    st = g.statement(0, debtor)
    opens = [r for r in st["rows"] if r["kind"] == "open"]
    check("ویرایش مانده، افتتاحیهٔ تازه نمی‌سازد",
          len(opens) == 1, [r["id"] for r in opens])
    check("ولی مبلغ همان سند عوض می‌شود",
          near(opens[0]["money"], 1_000_000) and near(opens[0]["gold"], 1, 0.001),
          (opens[0]["money"], opens[0]["gold"]))
    check("و مانده دوبار شمرده نمی‌شود",
          near(st["money"], 1_000_000) and near(st["gold"], 1, 0.001),
          (st["money"], st["gold"]))

    # «در بخش تاریخچه اولین ثبت باشه برای مشتری». Only provable once there is
    # a second row: with one row, first and last are the same assertion.
    # `statement` hands the page NEWEST first, so the oldest row — the one a
    # statement opens with — is the last of the list.
    g.add_txn(0, {"kind": "money_in", "customer_id": debtor,
                  "bank_id": g.ensure_cash_box(0),
                  "total": 400_000, "title": "قسط"})
    st = g.statement(0, debtor)
    check("افتتاحیه سرِ تاریخچه می‌ماند، حتی وقتی ثبت تازه آمد",
          len(st["rows"]) == 2 and st["rows"][-1]["kind"] == "open",
          [r["kind"] for r in st["rows"]])
    check("و ماندهٔ دونده از همان افتتاحیه شروع می‌شود",
          near(st["rows"][-1]["run_money"], 1_000_000),
          st["rows"][-1].get("run_money"))

    # The افتتاحیه is the customer's, not the history's: removing it from the
    # list would leave the amount on the customer row with nothing saying so.
    try:
        g.delete_txn(0, st["rows"][-1]["id"])
        gone = True
    except g.GoldError:
        gone = False
    check("افتتاحیه از تاریخچه پاک نمی‌شود", not gone,
          [r["kind"] for r in g.statement(0, debtor)["rows"]])
    # …while an ordinary row beside it still deletes normally, so the guard
    # is about this ONE kind and has not quietly frozen the whole history.
    g.delete_txn(0, st["rows"][0]["id"])
    check("ولی ردیف عادیِ کنارش عادی حذف می‌شود",
          [r["kind"] for r in g.statement(0, debtor)["rows"]] == ["open"],
          [r["kind"] for r in g.statement(0, debtor)["rows"]])

    # …but the customer going takes it, like every other row of theirs.
    g.delete_customer(0, creditor)
    check("با حذف مشتری، افتتاحیه‌اش هم می‌رود",
          not any(c["id"] == creditor for c in g.customer_balances(0)))

    check("تتر مثل بقیهٔ ارزها در فهرست است",
          g.CURRENCIES.get("USDT") == "تتر" and
          g.TGJU_MARKETS.get("cur:USDT") == "crypto-tether-irr",
          g.CURRENCIES)
    # The app builds «کدام ارز» and the موجودی shelves from the state, not
    # from a list of its own — so this is what actually puts تتر on screen.
    state = g.state(0)
    check("و از همان‌جا به «کدام ارز» و موجودی می‌رسد",
          (state.get("currencies") or {}).get("USDT") == "تتر",
          list((state.get("currencies") or {}).keys()))

    # Same reason test_goods does it: the module holds an open handle to the
    # temp ledger above, and whatever runs next must not inherit it.
    sys.modules.pop("gold_shop", None)


def test_pro_pitch():
    """Every tab of the app must be named on the «عیار حرفه‌ای» card.

    Mohsen: «هر آپشنی که اضافه می‌کنیم باید حتماً در آپشن‌های عیار حرفه‌ای ذکر
    بشه». A hand-written sales list rots the moment the app grows — سرمایه‌گذار
    shipped and the card never mentioned it — so the rule is enforced here
    rather than remembered: a perk may name the tab it stands for, and this
    fails the build for any tab no perk names.
    """
    print("\n── فهرست «عیار حرفه‌ای» ──────────────────────────────────────")
    import re
    html = pathlib.Path("/opt/mohsen-app/public/gold.html").read_text(
        encoding="utf-8")
    tabs = re.search(r"var TABS = \[(.*?)\];", html, re.S).group(1)
    keys = re.findall(r"\['([a-z]+)',", tabs)
    perks = re.search(r"var PERKS = \[(.*?)\n\];", html, re.S).group(1)
    named = set(re.findall(r"'([a-z]+)'\]", perks))
    check("همهٔ تب‌ها پیدا شدند", len(keys) >= 8, keys)
    for k in keys:
        check("تب «%s» در فهرست حرفه‌ای هست" % k, k in named, sorted(named))
    # The two things that were wrong on the card, in the shape that made them
    # wrong: a typed count, and a perk that is not a feature.
    check("تعداد بخش‌ها شمرده می‌شود، نه تایپ",
          "gr(TABS.length) + ' بخش کامل" in html)
    check("«تم شب و روز» دیگر به عنوان قابلیت فروخته نمی‌شود",
          "'تم شب و روز'" not in perks)
    check("«با مدیر تماس بگیر» دیگر لمسِ بی‌جواب نیست",
          'data-act="soon"' in html and "soonBand(" in html)
    check("عنوان فروش «عیار پرو» است",
          'عیار پرو؛ همراهِ فردای کسب‌وکارت' in html)
    check("داک بیلان را به‌جای ذوب نشان می‌دهد",
          "NAV_PRIMARY = ['home','cust','stock','bal']" in html)


def test_no_demo_data():
    """«داده نمونه» is gone from every door a shopkeeper can reach.

    Mohsen, 2026-09-12: «این بخش به شکل کامل حذف بشه … نمی‌خوام دیگه وجود
    داشته باشه». An invented shop written into somebody's real books is a mess
    only its owner can clean up, and ten ledgers had one. The seed survives
    ONLY as `scripts/_gold_demo_fixture.py`, which the image never copies.
    """
    print("\n── «داده نمونه» حذف شده ────────────────────────────────────────")
    import ast
    root = pathlib.Path(__file__).resolve().parent.parent
    html = (root / "public" / "gold.html").read_text(encoding="utf-8")
    check("دکمهٔ داده نمونه در صفحه نیست",
          'data-act="demo"' not in html and "push('demo'" not in html
          and "پر کردن با داده نمونه" not in html)
    check("دفتر خالی اولین ردیف واقعی را پیشنهاد می‌دهد",
          'class="card firststep"' in html and 'data-act="cust-sheet">+ اولین مشتری' in html)
    tree = ast.parse((root / "gold_shop.py").read_text(encoding="utf-8"))
    check("تابع seed_demo در ماژول نیست",
          not any(isinstance(n, ast.FunctionDef) and n.name == "seed_demo"
                  for n in tree.body))
    routes = [n for n in tree.body if isinstance(n, ast.Assign)
              and any(getattr(t, "id", "") == "_POST_ROUTES" for t in n.targets)]
    keys = [k.value for k in routes[0].value.keys] if routes else []
    check("مسیر demo در فهرست نوشتن نیست", routes and "demo" not in keys
          and "wipe" in keys, keys)
    # Inside a release image there is no Dockerfile to read — and no fixture
    # either, which is the very thing this asserts from the checkout.
    if (root / "Dockerfile").exists():
        docker = (root / "Dockerfile").read_text()
        check("فیکسچر نمونه به ایمیج نمی‌رود",
              "_gold_demo_fixture" not in docker
              and not any(line.startswith("COPY scripts")
                          for line in docker.splitlines()))


# ══════════════════════════════════════════════════════════════════════════
# The 2026-09-24 audit: each finding it proved, pinned so it stays fixed
# ══════════════════════════════════════════════════════════════════════════
def _raises(fn, *a):
    import gold_shop as g
    try:
        fn(*a)
    except g.GoldError:
        return True
    return False


def test_audit_fixes():
    print("\n── یافته‌های بازبینی ۲۰۲۶-۰۹-۲۴ ─────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-audit-")
    for m in list(sys.modules):
        if m in ("gold_shop", "gold_ai"):
            del sys.modules[m]
    import gold_shop as g

    # ── ریال: نیم از صفر دور می‌شود، مثل money() روی صفحه ──────────────────
    check("سود ۵۳۰٬۵۱۲٫۵ همان ۵۳۰٬۵۱۳ صفحه است",
          g.rm(530_512.5) == 530_513, g.rm(530_512.5))
    check("منفیِ نیم هم مثل صفحه از صفر دور می‌شود",
          g.rm(-530_512.5) == -530_513, g.rm(-530_512.5))
    check("زیر نیم پایین می‌رود", g.rm(2.49) == 2 and g.rm(-2.49) == -2)
    check("صفرِ منفی ساخته نمی‌شود", str(g.rm(-0.3)) == "0.0", g.rm(-0.3))
    check("فاکتور نمونهٔ بازبینی: سود یک ریال با فرم فرق ندارد",
          g.rm((7_050_000 + 7_050_000 * 0.075) * 0.07) == 530_513)

    g.save_settings(0, {"gram18": 7_000_000})
    bank = g.save_bank(0, {"name": "صندوق", "kind": "cash", "opening": 0})

    def who(x):
        return [c for c in g.customer_balances(0) if c["id"] == x][0]

    # ── حواله فقط با هر دو طرفش ────────────────────────────────────────────
    a = g.save_customer(0, {"name": "الف", "open_money": 5_000})
    b = g.save_customer(0, {"name": "ب", "open_money": -2_000})
    g.transfer(0, {"from_id": a, "to_id": b, "amount": 1_000})
    half = [t for t in g.txns(0, 900) if t["kind"] == "transfer"][0]
    check("یک طرف حواله از سرور هم ویرایش نمی‌شود",
          _raises(g.update_txn, 0, half["id"],
                  {"kind": "transfer", "customer_id": half["customer_id"],
                   "total": 5_000}))
    check("و دو طرفش جفت می‌مانند",
          near(who(a)["money"], 4_000) and near(who(b)["money"], -1_000),
          (who(a)["money"], who(b)["money"]))

    # ── ذخیرهٔ ناقص مشتری، ماندهٔ اول دوره را پاک نمی‌کند ──────────────────
    c = g.save_customer(0, {"name": "پ", "open_money": 8_000_000,
                            "open_gold": 2})
    g.save_customer(0, {"id": c, "name": "پ", "phone": "09120000000"})
    check("فرمی که مانده را نفرستاده، ماندهٔ پولی را نگه می‌دارد",
          near(who(c)["money"], 8_000_000), who(c)["money"])
    check("و ماندهٔ وزنی را هم", near(who(c)["gold"], 2, 0.001), who(c)["gold"])
    g.save_customer(0, {"id": c, "name": "پ", "open_money": 0, "open_gold": 0})
    check("صفرِ فرستاده‌شده هنوز یعنی صفر",
          near(who(c)["money"], 0) and near(who(c)["gold"], 0, 0.001))
    other = g.save_customer(2, {"name": "مشتری دفتر دیگر"})
    check("ویرایش مشتریِ دفتر دیگر رد می‌شود",
          _raises(g.save_customer, 0, {"id": other, "name": "دزدی"}))

    # ── جنسِ حذف‌شده و چکِ با مشتری نامعتبر ────────────────────────────────
    check("ویرایش جنسی که نیست، پیام است نه خطای ۵۰۰",
          _raises(g.save_item, 0, {"id": 999_999, "name": "گم", "cls": "gold",
                                   "purity": 750, "weight": 1}))
    check("چک با مشتریِ دفتر دیگر رد می‌شود",
          _raises(g.save_cheque, 0, {"amount": 1_000, "customer_id": other}))
    check("چک با مشتری خودِ دفتر ثبت می‌شود",
          bool(g.save_cheque(0, {"amount": 1_000, "customer_id": a})))

    # ── تسویه وزن: جهت از مانده، نه از علامتِ خانه ─────────────────────────
    d = g.save_customer(0, {"name": "ت", "open_gold": -3})
    g.settle(0, {"customer_id": d, "grams": 2, "rate": 7_000_000})
    check("طلبکارِ ۳ گرمی با «۲» (بی‌منفی) ۱ گرم طلبکار می‌ماند",
          near(who(d)["gold"], -1, 0.001), who(d)["gold"])
    check("و آن ۲ گرم پولِ طلبِ او می‌شود",
          near(who(d)["money"], -14_000_000), who(d)["money"])
    e = g.save_customer(0, {"name": "ث", "open_gold": 1})
    check("بیشتر از مانده تسویه نمی‌شود",
          _raises(g.settle, 0, {"customer_id": e, "grams": 50,
                                "rate": 7_000_000}))
    check("و مانده دست نخورده می‌ماند", near(who(e)["gold"], 1, 0.001))
    g.settle(0, {"customer_id": e, "rate": 7_000_000})
    check("بی‌عدد یعنی همهٔ مانده", near(who(e)["gold"], 0, 0.001)
          and near(who(e)["money"], 7_000_000), (who(e)["gold"], who(e)["money"]))
    check("مانده صفر: چیزی برای تسویه نیست",
          _raises(g.settle, 0, {"customer_id": e, "grams": 1,
                                "rate": 7_000_000}))

    # ── پاک کردن دفتر: نگین‌ها و عیار AI هم ────────────────────────────────
    conn = g.db()
    check("پاک کردن دفترِ بی‌AI خطا نمی‌دهد",
          g.wipe_all(5).get("wiped") is True)
    import gold_ai
    gold_ai._ready()
    for owner in (0, 2):
        conn.execute("INSERT INTO gs_txn_gem(owner, txn_id, qty) "
                     "VALUES(?, 1, 1)", (owner,))
        conn.execute("INSERT INTO gs_ai_chat(owner, at, question) "
                     "VALUES(?, '2026-09-24', 'سؤال')", (owner,))
        conn.execute("INSERT INTO gs_ai_doc(owner, kind, day, created_at) "
                     "VALUES(?, 'brief', '2026-09-24', '2026-09-24')", (owner,))
    conn.commit()
    g.wipe_all(0)

    def count(table, owner):
        return conn.execute("SELECT COUNT(*) FROM %s WHERE owner=?" % table,
                            (owner,)).fetchone()[0]

    check("پاک کردن دفتر نگین‌های فاکتورها را هم می‌برد",
          count("gs_txn_gem", 0) == 0)
    check("و گفتگو و «نبض دفتر» عیار AI را",
          count("gs_ai_chat", 0) == 0 and count("gs_ai_doc", 0) == 0)
    check("و به دفتر دیگری دست نمی‌زند",
          count("gs_txn_gem", 2) == 1 and count("gs_ai_chat", 2) == 1
          and count("gs_ai_doc", 2) == 1)


if __name__ == "__main__":
    test_math()
    test_three_decimals()
    test_signs()
    test_trades()
    test_read_transfer()
    test_overhaul()
    test_melt()
    test_item_history()
    test_inventory_archive()
    test_http()
    test_accounts()
    test_migration()
    test_grandfathering()
    test_page_served()
    test_trial_length()
    test_goods()
    test_opening_doc()
    test_pro_pitch()
    test_no_demo_data()
    test_audit_fixes()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("   ✗ " + f)
    print("═" * 62)
    sys.exit(1 if FAIL else 0)
