#!/usr/bin/env python3
"""TEST-ONLY: the invented gold shop that «عیار» used to offer as «داده نمونه».

The button, the `/api/gold/demo` route and `gold_shop.seed_demo` were removed
from the product on 2026-09-12 — Mohsen wanted no invented data anywhere a
shopkeeper can reach, and every ledger that had been filled with it was
cleaned by `scripts/gold-remove-demo-data.py`. The browser suites, the
screenshot tools and the landing-page photographs still need a full-looking
shop to point at, so the exact same seed lives on HERE, in `scripts/`, which
the Docker image never copies. Nothing in this file can run in production.

Every entry point refuses unless `MOHSEN_BASE_DIR` names a throwaway directory.
Importing `gold_shop` without it opens `data/gold-shop.sqlite` under the repo —
the LIVE ledger — which is exactly how a test once created an account among
real shopkeepers (see the note in `scripts/gold-admin-account.py`).

    from _gold_demo_fixture import seed_isolated, seed_tab
    seed_isolated(srv)            # the admin's ledger (owner 0) of an IsolatedServer
    seed_isolated(srv, owner=7)   # somebody else's
    seed_tab(srv, tab)            # whoever `tab` is signed in as, then repaint it
"""
import json
import math
import os
import pathlib
import subprocess
import sys
import time
from datetime import datetime, timedelta

HERE = pathlib.Path(__file__).resolve().parent
APP_ROOT = HERE.parent
_LIVE_ROOTS = ("/opt/mohsen-app", "/app")


def _guard_base(base):
    """Refuse anything that is not a throwaway base directory."""
    if not base:
        raise RuntimeError("refusing to seed: MOHSEN_BASE_DIR is not set, so "
                           "gold_shop would open the LIVE ledger")
    resolved = pathlib.Path(base).resolve()
    for live in _LIVE_ROOTS:
        live_path = pathlib.Path(live)
        if live_path.exists() and resolved == live_path.resolve():
            raise RuntimeError("refusing to seed the live base directory %s"
                               % resolved)
    return resolved


if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))


def _gold():
    _guard_base(os.environ.get("MOHSEN_BASE_DIR"))
    import gold_shop
    return gold_shop


def seed(owner):
    """The invented shop, written into `owner`'s ledger of a THROWAWAY base.

    Refuses a ledger that already holds anything, exactly as the old button
    did, so a fixture can never be poured over rows a test wrote itself."""
    g = _gold()
    if not g.is_empty(owner):
        raise g.GoldError("اول باید همه‌چیز پاک شود، بعد داده نمونه.")
    g.save_settings(owner, {"gram18": 7_450_000, "mesghal": 32_275_000,
                          "silver_gram": 95_000, "shop_name": "زرگری نمونه"})
    # Coin prices sit ABOVE the gold inside them on purpose — a coin trading
    # at its melt value would make the «حباب» panel look broken when it is in
    # fact the most interesting number on the screen.
    g.save_rate(owner, {"day": g.today(), "gram18": 7_450_000, "usd": 92_000,
                      "ounce": 2_640, "silver": 95_000,
                      "coins": {"emami": 79_500_000, "bahar": 76_200_000,
                                "nim": 42_800_000, "rob": 25_600_000,
                                "gerami": 11_900_000},
                      "currencies": {"USD": 92_000, "EUR": 99_500,
                                     "AED": 25_100}})

    banks = [
        g.save_bank(owner, {"name": "صندوق مغازه", "kind": "cash",
                          "opening": 45_000_000, "color": "#e8b93b"}),
        g.save_bank(owner, {"name": "ملت", "kind": "bank", "opening": 320_000_000,
                          "card": "6104-****-4417", "color": "#d24a43"}),
        g.save_bank(owner, {"name": "پاسارگاد", "kind": "bank",
                          "opening": 180_000_000, "card": "5022-****-9082",
                          "color": "#3f8ecc"}),
    ]
    custs = [
        g.save_customer(owner, {"name": "حاج رضایی", "kind": "بنکدار",
                              "phone": "0912-***-1180", "open_gold": -18.4}),
        g.save_customer(owner, {"name": "کارگاه ونک", "kind": "سازنده",
                              "phone": "0919-***-7702", "open_gold": 6.2}),
        g.save_customer(owner, {"name": "خانم موسوی", "kind": "مشتری",
                              "phone": "0935-***-4410"}),
        g.save_customer(owner, {"name": "طلای شریفی", "kind": "همکار",
                              "open_money": 22_000_000}),
        g.save_customer(owner, {"name": "آقای کریمی", "kind": "مشتری"}),
    ]
    ex = [g.save_cat(owner, {"side": "expense", "name": n, "icon": i,
                           "budget": b})
          for n, i, b in [("اجاره مغازه", "🏬", 90_000_000),
                          ("حقوق شاگرد", "🧑‍🔧", 60_000_000),
                          ("بیمه و مالیات", "📄", 0),
                          ("آب و برق و تلفن", "💡", 6_000_000),
                          ("پذیرایی و متفرقه", "☕", 4_000_000)]]
    inc = [g.save_cat(owner, {"side": "income", "name": n, "icon": i})
           for n, i in [("اجرت ساخت", "🔨"), ("تعمیرات", "🛠"),
                        ("فروش متفرقه", "🧾")]]
    stock = {}
    for it in [
        # `wage_pct` is what the piece COST in اجرت; the `sale_*` three are
        # what the shop lists it at, and every فروش and خروج of the row opens
        # with them. Both are on the demo rows so the difference is visible
        # the first time anybody taps a piece.
        {"name": "انگشتر طرح ایتالیایی", "cls": "gold", "purity": 750,
         "weight": 84.3, "wage_pct": 14, "code": "R-100",
         "sale_wage_val": 18, "sale_profit_pct": 7, "sale_vat_pct": 10},
        {"name": "النگو شش‌تایی", "cls": "gold", "purity": 750,
         "weight": 132.7, "wage_pct": 11, "code": "B-220",
         "sale_wage_val": 15, "sale_profit_pct": 7, "sale_vat_pct": 10},
        {"name": "زنجیر و آویز", "cls": "gold", "purity": 750, "weight": 61.5,
         "wage_pct": 16, "code": "N-041",
         "sale_wage_val": 21, "sale_profit_pct": 7, "sale_vat_pct": 10},
        {"name": "آبشده ۹۹۵", "cls": "melted", "purity": 995, "weight": 210.0,
         "tag": "۷۴۲۱", "lab": "آزمایشگاه بوعلی"},
        # Coins are entered once, by VARIETY, and described by the shop: the
        # weight of ONE of them is where its gold content comes from. Every
        # later trade in «ربع ۸۶» moves this exact pile and no other.
        {"name": "امامی ۸۶", "cls": "coin", "weight": 8.133, "purity": 900,
         "count": 12, "unit_price": 79_500_000},
        {"name": "نیم ۸۶", "cls": "coin", "weight": 4.0665, "purity": 900,
         "count": 7, "unit_price": 42_800_000},
        {"name": "ربع ۸۶", "cls": "coin", "weight": 2.0332, "purity": 900,
         "count": 9, "unit_price": 25_600_000},
        {"name": "ربع تاریخ پایین", "cls": "coin", "weight": 2.03,
         "purity": 900, "count": 4, "unit_price": 24_900_000},
        # نقره is the plain case for a اجرت that is not a percentage: a
        # ۲-گرمی sold at ۵۰۰ the gram carries ۱٬۵۰۰ of work, and ۱٬۵۰۰ is not
        # a percentage of anything.
        {"name": "سرویس نقره ۹۲۵", "cls": "silver", "unit": "silver:925", "purity": 925,
         "weight": 340.0, "sale_wage_kind": "gram", "sale_wage_val": 750},
        {"name": "دلار", "cls": "currency", "unit": "cur:USD", "count": 4_200,
         "unit_price": 92_000},
        {"name": "درهم", "cls": "currency", "unit": "cur:AED", "count": 9_500,
         "unit_price": 25_100},
    ]:
        stock[it["name"]] = g.save_item(owner, it)

    # The day's stamp quotes the shop's OWN coins, by row — which is what the
    # «نرخ امروز» form asks for now that there is no list of official mints.
    g.save_rate(owner, {"day": g.today(), "gram18": 7_450_000, "usd": 92_000,
                      "ounce": 2_640, "silver": 95_000,
                      "coins": {"item:%d" % stock["امامی ۸۶"]: 79_500_000,
                                "item:%d" % stock["نیم ۸۶"]: 42_800_000,
                                "item:%d" % stock["ربع ۸۶"]: 25_600_000,
                                "item:%d" % stock["ربع تاریخ پایین"]:
                                    24_900_000},
                      "currencies": {"USD": 92_000, "EUR": 99_500,
                                     "AED": 25_100}})

    # ── a month of quotes, so «تحلیل» has a market to draw ────────────────
    # One stamp is a price; thirty of them are a market, and every number on
    # the analysis screen — «۷ روز», «۳۰ روز», «حباب», «پول نقدت به وزن طلا» —
    # is a comparison that needs a yesterday to be true about. A shop that
    # syncs with TGJU has thirty of these by its second month; a demo with one
    # shows an empty trend and a screen full of «هنوز فقط یک نرخ ثبت کرده‌ای»,
    # which is a picture of the app failing rather than of the app.
    #
    # Deterministic on purpose. A demo that seeds a different chart every time
    # cannot be screenshotted for the sales page and cannot be asserted on.
    coin_keys = {"item:%d" % stock["امامی ۸۶"]: 79_500_000,
                 "item:%d" % stock["نیم ۸۶"]: 42_800_000,
                 "item:%d" % stock["ربع ۸۶"]: 25_600_000,
                 "item:%d" % stock["ربع تاریخ پایین"]: 24_900_000}
    hist_base = datetime.now()
    for back in range(30, 0, -1):
        near = 1 - back / 30.0                    # 0 a month ago … 1 today
        # A climb with two dips in it, landing on today's quote by arithmetic
        # rather than by luck: `near == 1` gives exactly 1.0 × the wave, and
        # the wave itself is zero at back == 0.
        wave = (math.sin(back / 4.2) * 0.011) + (math.sin(back / 11.0) * 0.019)
        k = (0.934 + 0.066 * near) * (1 + wave)
        g.save_rate(owner, {
            "day": (hist_base - timedelta(days=back)).strftime("%Y-%m-%d"),
            "gram18": g.rm(7_450_000 * k),
            "usd": g.rm(92_000 * (0.955 + 0.045 * near)),
            "ounce": g.r2(2_640 * (0.968 + 0.032 * near + wave / 2)),
            "silver": g.rm(95_000 * (k + wave / 3)),
            "coins": {c: g.rm(v * (k + 0.004 * math.sin(back / 6.0)))
                      for c, v in coin_keys.items()},
            "currencies": {"USD": g.rm(92_000 * (0.955 + 0.045 * near)),
                           "EUR": g.rm(99_500 * (0.961 + 0.039 * near)),
                           "AED": g.rm(25_100 * (0.955 + 0.045 * near))}})

    melted = stock["آبشده ۹۹۵"]
    rings = stock["انگشتر طرح ایتالیایی"]
    base = datetime.now()
    plan = [
        (0, "sell", custs[2], banks[1], 6.4, 750, 14, "سرویس عروس", rings),
        (0, "money_in", custs[2], banks[1], 0, 0, 0, "بیعانه", None),
        (1, "gold_in", custs[1], None, 22.5, 750, 0, "تحویل کار از کارگاه", rings),
        (2, "sell", custs[4], banks[2], 3.1, 750, 18, "دستبند", rings),
        (3, "money_out", custs[3], banks[1], 0, 0, 0, "تسویه همکار", None),
        (4, "gold_out", custs[0], None, 30.0, 750, 0, "تحویل آبشده", melted),
        (5, "sell", custs[2], banks[0], 11.8, 750, 12, "النگو",
         stock["النگو شش‌تایی"]),
        (7, "money_in", custs[0], banks[2], 0, 0, 0, "واریز", None),
    ]
    for back, kind, cid, bid, w, p, wage, title, item in plan:
        day = (base - timedelta(days=back)).strftime("%Y-%m-%d")
        amt = 0
        if kind in ("money_in", "money_out"):
            amt = [180_000_000, 95_000_000, 240_000_000][back % 3]
        g.add_txn(owner, {"kind": kind, "customer_id": cid, "bank_id": bid,
                        "day": day, "weight": w, "purity": p or 750,
                        "wage_kind": "pct", "wage_val": wage,
                        "profit_pct": 7 if kind == "sell" else 0,
                        "vat_pct": 10 if kind == "sell" else 0, "total": amt,
                        "item_id": item, "title": title,
                        # A demo shop must demonstrate the rule, not walk
                        # around it: every trade here moves a real piece.
                        "cash": item is None})
    # The four trades that leave an obligation behind instead of moving goods:
    # priced today, handed over whenever. This is most of the day in a shop.
    for back, kind, cid, trade, unit, cnt, w, price, title in [
        (0, "sell", custs[3], "coin", "item:%d" % stock["ربع ۸۶"], 3, 0,
         25_600_000, "فروش سه ربع ۸۶، تحویل نشده"),
        (1, "buy", custs[4], "currency", "cur:USD", 1_500, 0, 91_800,
         "خرید دلار"),
        (2, "sell", custs[0], "silver", "silver:925", 0, 500, 95_500,
         "فروش نقره"),
        (3, "buy", custs[1], "gold", "", 0, 25.5, 7_430_000,
         "خرید پولی، طلا نزد خودش ماند"),
    ]:
        day = (base - timedelta(days=back)).strftime("%Y-%m-%d")
        g.add_txn(owner, {
            "kind": kind, "trade": trade, "unit": unit, "customer_id": cid,
            "day": day, "count": cnt, "weight": w,
            "purity": 925 if trade == "silver" else 750,
            "unit_price": price if trade in ("coin", "currency") else 0,
            "rate": price if trade in ("gold", "silver") else 0,
            # These four are «پولی»: the price is agreed and the goods are
            # not handed over. That is most of a day in a shop, and it is
            # now said with one word instead of a delivery switch.
            "cash": True,
            "title": title})

    # ── the pot, and one trip to the furnace ───────────────────────────────
    # Three parcels of broken gold, each taken in BELOW what it assays at —
    # the سوپاپ اطمینان — and then the melt that says whether the valve was
    # set wide enough. Without these the ذوب tab opens empty, and an empty
    # screen cannot show anybody what the feature is for.
    for back, cid, w, real, deal, title in [
        (6, custs[4], 8.9, 750, 730, "طلای شکسته"),
        (4, custs[0], 41.2, 745, 735, "خرید طلای دست دوم"),
        (2, custs[2], 26.5, 750, 740, "شکستهٔ خانم موسوی"),
    ]:
        g.add_txn(owner, {
            "kind": "buy", "trade": "scrap", "customer_id": cid,
            "bank_id": banks[0],
            "day": (base - timedelta(days=back)).strftime("%Y-%m-%d"),
            "weight": w, "purity": deal, "purity_real": real,
            "rate": 7_430_000, "title": title})
    pot = [p for p in g.melt_pot(owner) if p["cls"] == "scrap"]
    if pot:
        g.save_melt(owner, {
            "day": (base - timedelta(days=1)).strftime("%Y-%m-%d"),
            "title": "ذوب شکسته‌های هفته",
            "lines": [{"item_id": pot[0]["id"], "weight": 50}],
            "out_weight": 49.72, "out_purity": 748, "fee_weight": 0.15,
            "tag": "۹۱۳", "lab": "آزمایشگاه بوعلی"})

    # Two months of them, not one week. The «روزهایت» chart draws a column per
    # day, and five entries in thirty days is a picture of an empty shop
    # rather than of the feature — the same reason the rate history above
    # exists. The big regular ones (rent, wages) repeat on their month day;
    # the small ones are the ordinary traffic a shop actually has.
    for back, cat, amt, title in [
        (0, ex[4], 850_000, "چای و شیرینی"), (2, ex[3], 4_100_000, "قبض برق"),
        (5, ex[0], 90_000_000, "اجاره مرداد"), (5, ex[1], 58_000_000, "حقوق"),
        (3, inc[0], 12_400_000, "اجرت ساخت سفارشی"),
        (6, inc[1], 3_200_000, "تعمیر بند ساعت"),
        (8, ex[4], 1_200_000, "ناهار کارگاه"),
        (9, inc[2], 5_600_000, "فروش قاب و جعبه"),
        (11, ex[4], 640_000, "پیک و کرایه"),
        (13, inc[0], 8_900_000, "اجرت انگشتر سفارشی"),
        (14, ex[2], 12_500_000, "بیمهٔ فصل"),
        (16, ex[4], 980_000, "لوازم مغازه"),
        (18, inc[1], 2_450_000, "تعمیر زنجیر"),
        (20, ex[3], 3_800_000, "قبض تلفن و اینترنت"),
        (22, inc[0], 15_700_000, "اجرت سرویس عروس"),
        (23, ex[4], 1_450_000, "پذیرایی مشتری"),
        (26, ex[1], 58_000_000, "حقوق ماه قبل"),
        (26, ex[0], 90_000_000, "اجاره ماه قبل"),
        (28, inc[2], 4_100_000, "فروش نقرهٔ متفرقه"),
    ]:
        day = (base - timedelta(days=back)).strftime("%Y-%m-%d")
        side = "expense" if cat in ex else "income"
        g.add_txn(owner, {"kind": side, "cat_id": cat, "bank_id": banks[0],
                        "day": day, "total": amt, "title": title})
    # A حواله of each kind: money moving between two customers without
    # touching a bank, and weight doing the same.
    g.transfer(owner, {"from_id": custs[4], "to_id": custs[3],
                     "amount": 60_000_000, "day": g.today(),
                     "note": "بابت حساب فی‌مابین"})
    g.transfer(owner, {"from_id": custs[1], "to_id": custs[0], "grams": 4.5,
                     "day": (base - timedelta(days=2)).strftime("%Y-%m-%d")})

    for d, dirn, amt, who in [(12, "in", 260_000_000, custs[0]),
                              (26, "in", 140_000_000, custs[3]),
                              (40, "out", 300_000_000, custs[1])]:
        g.save_cheque(owner, {
            "customer_id": who, "dir": dirn, "amount": amt,
            "due_day": (base + timedelta(days=d)).strftime("%Y-%m-%d"),
            "bank_name": "ملت", "serial": "۱۲۳%d" % d})
    # One account short by a realistic amount and one exactly right, so the
    # reconciliation screen shows both of its states on the first open.
    by_id = {b["id"]: b for b in g.bank_balances(owner)}
    g.close_day(owner, {"day": g.today(),
                      "banks": [{"id": banks[0],
                                 "real": by_id[banks[0]]["balance"] - 250_000,
                                 "note": "کسری خرد صندوق"},
                                {"id": banks[1],
                                 "real": by_id[banks[1]]["balance"]}]})

    # Four older بیلان stamps, so BOTH things the screen does have something
    # to work with on the very first open: the comparison needs one, and
    # «شکلِ مغازه» needs three before a line has a shape worth drawing. They
    # are invented like everything else here — written a few percent below
    # today so the shop reads as having GAINED weight, which is the point.
    now_b = g.balance(owner)
    conn = g.db()
    with g._DB_LOCK:
        for back, factor in ((90, 0.79), (60, 0.86), (30, 0.94), (12, 0.972)):
            day = (base - timedelta(days=back)).strftime("%Y-%m-%d")
            gold = g.r3(now_b["gold"] * factor)
            conn.execute(
                "INSERT INTO gs_balance(owner,day,gram18,gold,money,lines,"
                "note,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (owner, day, g.rm(now_b["gram18"] * factor), gold,
                 g.rm(gold * now_b["gram18"] * factor), "[]",
                 "بیلان نمونه", g.now_iso()))
        conn.commit()
    return g.state(owner)


# ── helpers for suites that drive an IsolatedServer ─────────────────────────

#: What the removed button did after its POST came back: take the fresh state
#: and paint it. `api('state')` adopts the answer into `S.data` by itself.
REFRESH_JS = ("(function(){return api('state').then(function(){"
              "if(typeof closeSheet==='function')closeSheet();render();});})()")


def seed_isolated(srv, owner=0, timeout=120):
    """Seed `owner`'s ledger inside an IsolatedServer's throwaway base.

    A separate process on purpose: the server is already running against that
    base, and both sides serialise their writes through the ledger's flock.
    """
    base = _guard_base(str(srv.tmp_dir))
    env = dict(os.environ, MOHSEN_BASE_DIR=str(base), GOLD_RATE_ONLINE="0",
               GOLD_REMINDER_OFF="1")
    proc = subprocess.run(
        [sys.executable, str(pathlib.Path(__file__).resolve()), str(int(owner))],
        cwd=str(APP_ROOT), env=env, capture_output=True, text=True,
        timeout=timeout)
    if proc.returncode:
        raise RuntimeError("demo fixture failed for owner %s:\n%s%s"
                           % (owner, proc.stdout, proc.stderr))
    return json.loads(proc.stdout.strip().splitlines()[-1])


def tab_owner(tab, timeout=20.0):
    """The ledger the page in `tab` is looking at, once it has loaded."""
    deadline = time.time() + timeout
    while True:
        owner = tab.eval_js("window.S && S.data && S.data.session"
                            " ? S.data.session.owner : null")
        if owner is not None:
            return int(owner)
        if time.time() > deadline:
            raise RuntimeError("the gold page in this tab never loaded a session")
        tab.drain_events(0.2)


def seed_tab(srv, tab, settle=0.3):
    """Seed whoever `tab` is signed in as, then repaint that page — what the
    removed «پر کردن با داده نمونه» button did, minus the button."""
    out = seed_isolated(srv, tab_owner(tab))
    tab.eval_js(REFRESH_JS, await_promise=True)
    tab.drain_events(settle)
    return out


if __name__ == "__main__":
    target = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    snap = seed(target)
    print(json.dumps({"ok": True, "owner": target,
                      "customers": len(snap.get("customers") or [])}))
