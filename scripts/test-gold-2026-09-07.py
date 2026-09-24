#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عیار، ۱۶ شهریور ۱۴۰۵ — هفت خواستهٔ محسن، هرکدام جدا.

  ۱. گفتن به‌جای نوشتن، دیگر خودش نمی‌فرستد. A pause is not a full stop; the
     recogniser ends on ~1.5s of silence and used to send the half-sentence.
  ۲. «متوجه شدم» تنها راهِ بستنِ اعلام است — no ✕, no scrim, no flick, no
     Escape, and «back» leaves the card standing.
  ۳. «۳۲ قابلیت» یک بار شمرده می‌شود. The app's `PERKS` is the only list; the
     sales page is built from it (that half is asserted in test-gold-landing).
  ۴. عیارِ برداشتِ سکه. The shelf keeps the coin's real عیار; the entry keeps
     the one the deal was struck at, and the conversion uses it.
  ۵. تعدد نگین. A ring is a زمرد and eight برلیان, at two prices.
  ۶. مبلغ، دقیقاً همان مبلغ. ۵٬۰۰۰٬۰۰۰ at مظنه ۱۰۲٬۰۰۰٬۰۰۰ is ۰٫۲۱۲ گرم — and
     the total stays five million, not ۴٬۹۹۱٬۹۲۰.
  ۷. دستیار: خواندنِ معاملات، و «ثبت کن» که تا تأیید نکنی چیزی نمی‌نویسد.

The browser half needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-2026-09-07.py
"""
import json
import os
import pathlib
import re
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

PASS, FAIL = [], []
APP = pathlib.Path("/opt/mohsen-app/public/gold.html")


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def near(a, b, eps=1e-6):
    return abs(float(a) - float(b)) <= eps


def fresh():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-0907-")
    for mod in ("gold_shop", "gold_ai"):
        sys.modules.pop(mod, None)
    import gold_shop as g
    g.db()
    return g


def err(g, fn, *a, **kw):
    try:
        fn(*a, **kw)
        return None
    except g.GoldError as e:
        return str(e)


def item_of(g, iid):
    hits = [i for i in g.items(0) if i["id"] == iid]
    return hits[0] if hits else {}


# ── ۵. تعدد نگین ───────────────────────────────────────────────────────────
def test_stones():
    print("\n── تعدد نگین ─────────────────────────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "حاج رضا"})
    ring = g.save_item(0, {"name": "انگشتر", "cls": "gold",
                           "purity": 750, "weight": 20})
    zom = g.save_item(0, {"name": "زمرد", "cls": "gem", "code": "Z1",
                          "unit_price": 3_000_000, "measure_unit": "ct",
                          "opening_qty": 10, "opening_unit": "ct"})
    brl = g.save_item(0, {"name": "برلیان", "cls": "gem", "code": "B1",
                          "unit_price": 5_000_000, "measure_unit": "ct",
                          "opening_qty": 4, "opening_unit": "ct"})
    base = dict(kind="sell", customer_id=cid, trade="item", item_id=ring,
                weight=5, purity=750, rate=7_000_000,
                wage_kind="pct", wage_val=10)
    tid = g.add_txn(0, dict(base, gems=[
        {"item_id": zom, "qty": 2, "unit": "ct"},
        {"item_id": brl, "qty": 1, "unit": "ct"}]))
    row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    stones = g.read_gems(g.db(), tid)
    check("هر دو نگین ردیفِ خودشان را دارند", len(stones) == 2, stones)
    # 5g × 7m = 35m, +10% اجرت = 38.5m, + (2ct × 3m) + (1ct × 5m) = 49.5m
    check("مبلغِ فاکتور هر دو نگین را دارد", near(row["total"], 49_500_000),
          row["total"])
    check("ارزشِ نگین‌ها جمع می‌شود", near(row["gem_value"], 11_000_000),
          row["gem_value"])
    check("وزنِ نگین‌ها هم جمع می‌شود", near(row["gem_weight"], 0.6, 1e-4),
          row["gem_weight"])
    # ۲ قیراط = ۰٫۴ گرم، ۱ قیراط = ۰٫۲ گرم
    check("قفسهٔ زمرد ۰٫۴ گرم کم شد",
          near(item_of(g, zom)["weight"], 1.6, 1e-4), item_of(g, zom)["weight"])
    check("قفسهٔ برلیان ۰٫۲ گرم کم شد",
          near(item_of(g, brl)["weight"], 0.6, 1e-4), item_of(g, brl)["weight"])

    # Each stone's own page shows THIS stone's grams, never the row's total.
    hist = g.item_statement(0, brl)
    moved = [r["moved_weight"] for r in hist["rows"] if r["id"] == tid]
    check("تاریخچهٔ هر نگین فقط وزنِ خودش را می‌گوید",
          moved and near(moved[0], -0.2, 1e-4), moved)

    # …and the statement carries the list, so the app can draw it.
    st = g.statement(0, cid)
    line = [r for r in st["rows"] if r["id"] == tid][0]
    check("صورتحساب فهرستِ نگین‌ها را با خودش می‌آورد",
          len(line.get("gems") or []) == 2, line.get("gems"))

    same = err(g, g.add_txn, 0, dict(base, gems=[
        {"item_id": zom, "qty": 1, "unit": "ct"},
        {"item_id": zom, "qty": 1, "unit": "ct"}]))
    check("یک نگین دو بار در یک ثبت رد می‌شود", same and "دو بار" in same, same)

    g.update_txn(0, tid, dict(base, gems=[{"item_id": zom, "qty": 2,
                                           "unit": "ct"}]))
    check("با حذف یک نگین، قفسه‌اش برمی‌گردد",
          near(item_of(g, brl)["weight"], 0.8, 1e-4), item_of(g, brl)["weight"])
    check("و آن یکی سرِ جایش می‌ماند",
          near(item_of(g, zom)["weight"], 1.6, 1e-4), item_of(g, zom)["weight"])
    g.delete_txn(0, tid)
    check("با حذفِ ثبت، هر دو قفسه کامل می‌شوند",
          near(item_of(g, zom)["weight"], 2.0, 1e-4)
          and near(item_of(g, brl)["weight"], 0.8, 1e-4))
    left = g.db().execute("SELECT COUNT(*) c FROM gs_txn_gem").fetchone()["c"]
    check("و هیچ ردیفِ یتیمی نمی‌ماند", left == 0, left)

    # The old flat shape — the importer, the invoice reader, an older tab.
    t2 = g.add_txn(0, dict(base, gem_item_id=zom, gem_qty=1, gem_unit="ct"))
    check("شکلِ قدیمیِ تک‌نگین هنوز کار می‌کند",
          len(g.read_gems(g.db(), t2)) == 1, g.read_gems(g.db(), t2))


# ── ۴. عیارِ برداشتِ سکه ───────────────────────────────────────────────────
def test_coin_purity():
    print("\n── عیارِ برداشتِ سکه ─────────────────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "پارسیان‌فروش"})
    coin = g.save_item(0, {"name": "پارسیان ۱ گرمی", "cls": "coin",
                           "weight": 1.0, "purity": 750, "count": 0,
                           "unit_price": 8_000_000})
    unit = "item:%d" % coin
    tid = g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "trade": "coin",
                        "unit": unit, "item_id": coin, "count": 3,
                        "purity": 740})
    row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("عیارِ معامله روی ثبت می‌نشیند", near(row["purity"], 740),
          row["purity"])
    check("و عیارِ واقعیِ سکه کنارش", near(row["purity_real"], 750),
          row["purity_real"])
    shelf = item_of(g, coin)
    check("موجودی همان عیارِ واقعی می‌ماند", near(shelf["purity"], 750),
          shelf["purity"])
    check("و وزنِ هر دانه دست نمی‌خورد", near(shelf["weight"], 1.0),
          shelf["weight"])
    check("سکه هنوز با تعداد شمرده می‌شود", near(shelf["count"], 3),
          shelf["count"])

    high = err(g, g.add_txn, 0, {"kind": "gold_in", "customer_id": cid,
                                 "trade": "coin", "unit": unit,
                                 "item_id": coin, "count": 1, "purity": 760})
    check("عیارِ بالاتر از خودِ سکه رد می‌شود", high and "بیشتر است" in high,
          high)

    cv = g.convert_coin_to_gold(0, {"customer_id": cid, "unit": unit,
                                    "count": 2, "purity": 740})
    conv = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                               (cv,)).fetchone())
    # ۲ × ۱ گرم at 740 = 1.9733 → ۱٫۹۷۳، rounded ONCE on the total.
    check("تبدیل، عیارِ برداشت را می‌گیرد", near(abs(conv["gold"]), 1.973),
          conv["gold"])
    check("گِردکردن یک بار انجام می‌شود، نه دانه‌دانه",
          abs(abs(conv["gold"]) - 1.974) > 1e-9, conv["gold"])
    check("و عنوانش هم می‌گوید روی چه عیاری بوده",
          "عیار برداشت" in (conv["title"] or ""), conv["title"])

    cv2 = g.convert_coin_to_gold(0, {"customer_id": cid, "unit": unit,
                                     "count": 1})
    conv2 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                                (cv2,)).fetchone())
    check("بدون گفتنِ عیار، همان عیارِ خودِ سکه است",
          near(abs(conv2["gold"]), 1.0) and near(conv2["purity"], 750),
          (conv2["gold"], conv2["purity"]))

    high2 = err(g, g.convert_coin_to_gold, 0,
                {"customer_id": cid, "unit": unit, "count": 1, "purity": 900})
    check("تبدیل هم عیارِ بالاتر را نمی‌پذیرد", high2 and "بیشتر است" in high2,
          high2)


# ── ۷. دستیار: خواندنِ معاملات و «ثبت کن» ─────────────────────────────────
def test_assistant():
    print("\n── دستیار: معاملات ───────────────────────────────────────")
    g = fresh()
    import gold_ai
    cid = g.save_customer(0, {"name": "حاج رضا امیری"})
    ring = g.save_item(0, {"name": "النگو", "cls": "gold",
                           "purity": 750, "weight": 50})
    tid = g.add_txn(0, {"kind": "sell", "customer_id": cid, "trade": "item",
                        "item_id": ring, "weight": 5, "purity": 750,
                        "rate": 7_000_000, "wage_kind": "pct", "wage_val": 10,
                        "note": "سفارشِ خصوصیِ حاج رضا"})
    f = gold_ai.facts(0)
    rows = f.get("transactions") or []
    check("معاملات به دستیار داده می‌شوند", any(r["id"] == tid for r in rows),
          len(rows))
    mine = [r for r in rows if r["id"] == tid][0]
    check("و هر ردیف مبلغ و طرف حسابش را دارد",
          near(mine["amount"], 38_500_000) and mine["customer"] == "حاج رضا امیری",
          mine)
    blob = gold_ai._compact(f)
    check("یادداشتِ ثبت به مدل نمی‌رود", '"note"' not in blob)
    check("شمارهٔ تلفن هم نه", "phone" not in blob)
    shaped = gold_ai._figures(f)
    amt = shaped["transactions"][0]["amount"]
    check("مبلغِ معامله از پیش فارسی نوشته شده", isinstance(amt, str), amt)
    check("شناسهٔ معامله عدد می‌ماند",
          isinstance(shaped["transactions"][0]["id"], int))

    known = gold_ai._known_ids(f)
    check("شناسهٔ معامله برای لینک شناخته می‌شود", tid in known["txn"])

    d = gold_ai._draft(0, {"draft": {
        "op": "add", "kind": "sell", "trade": "item",
        "customer": "آقای حاج رضا امیری", "day": "2026-09-07",
        "weight": 3, "purity": 750, "rate": 7_100_000,
        "wage_kind": "pct", "wage_val": 8}}, known)
    check("پیش‌نویسِ ثبت ساخته می‌شود", bool(d) and d["ready"], d)
    check("و اسمِ مشتری به ردیفِ واقعی وصل می‌شود",
          d and d["fields"].get("customer_id") == cid, d)
    check("پیش‌نویس چیزی ننوشته است",
          g.db().execute("SELECT COUNT(*) c FROM gs_txn WHERE owner=0"
                         ).fetchone()["c"] == 2)

    check("ویرایشِ ثبتی که ندیده، رد می‌شود",
          gold_ai._draft(0, {"draft": {"op": "edit", "id": 99999,
                                       "kind": "sell"}}, known) is None)
    check("نوعِ ناشناخته پیش‌نویس نمی‌شود",
          gold_ai._draft(0, {"draft": {"op": "add", "kind": "transfer"}},
                         known) is None)
    check("سؤالِ ساده هیچ پیش‌نویسی ندارد",
          gold_ai._draft(0, {}, known) is None)
    unknown = gold_ai._draft(0, {"draft": {
        "op": "add", "kind": "money_in", "customer": "کسی که نیست",
        "total": 5_000_000}}, known)
    check("مشتریِ ناشناس، هشدار می‌شود نه ردیفِ تازه",
          unknown and not unknown["ready"] and not unknown["fields"].get(
              "customer_id"), unknown)
    check("و هیچ مشتریِ تازه‌ای ساخته نشد",
          g.db().execute("SELECT COUNT(*) c FROM gs_customer WHERE owner=0"
                         ).fetchone()["c"] == 1)
    edit = gold_ai._draft(0, {"draft": {"op": "edit", "id": tid,
                                        "kind": "sell", "weight": 4}}, known)
    check("ویرایشِ ثبتی که دیده، ساخته می‌شود",
          edit and edit["op"] == "edit" and edit["id"] == tid, edit)


# ── ۱ و ۳: قاعده‌هایی که در خودِ فایل هستند ────────────────────────────────
def test_source():
    print("\n── قاعده‌ها، در خودِ فایل ────────────────────────────────")
    # `pro_perks` reads `public/gold.html` under MOHSEN_BASE_DIR, and the
    # tests above have pointed that at a throwaway data directory. The rules
    # asserted here are about the REPO's files, so it points home first.
    os.environ["MOHSEN_BASE_DIR"] = "/opt/mohsen-app"
    for mod in ("gold_shop", "gold_ai"):
        sys.modules.pop(mod, None)
    src = APP.read_text(encoding="utf-8")
    speech = src[src.index("function aiMic("):src.index("function aiSyncMic(")]
    check("گفتن با صدا، خودش نمی‌فرستد", "aiAsk(" not in speech, "aiAsk in onend")
    check("و متن را داخل کادر می‌گذارد", "box.value = AI.draft" in speech)
    check("اعلام با کارتِ قفل باز می‌شود", "openLockedSheet(" in src)
    check("کارتِ قفل بسته نمی‌شود مگر با کلید",
          "if(SH.locked && !force) return;" in src)
    check("کشیدنِ کارتِ قفل هم کار نمی‌کند", "if(SH.locked) return;" in src)
    check("«برگشت» هم کارتِ قفل را نمی‌بندد",
          "if(SH.locked){ sheetPush(); return; }" in src)
    check("«متوجه شدم» تنها کلید است", "closeSheet(false, true)" in src)
    check("ضربدرِ کارتِ قفل اصلاً کشیده نمی‌شود",
          "#sheet.locked .grip .x{display:none}" in src)

    # ۳ — the app's list is the one list, and the site is built from it.
    import gold_shop
    perks = gold_shop.pro_perks()
    named = re.search(r"var PERKS = \[(.*?)\n\];", src, re.S).group(1)
    check("قابلیت‌ها از فایلِ اپ خوانده می‌شوند", len(perks) >= 30, len(perks))
    check("و شمارش با خودِ فهرست می‌خواند",
          len(perks) == named.count("\n  ['"), (len(perks),
                                                named.count("\n  ['")))
    land = pathlib.Path("/opt/mohsen-app/public/gold-landing.html").read_text(
        encoding="utf-8")
    check("صفحهٔ فروش فهرستِ دومی ندارد",
          "var FEATURES = (window.GOLD_PERKS" in land)
    js = gold_shop._perks_js().decode("utf-8")
    check("و متنی که به سایت می‌رود اعراب ندارد",
          not any(c in js for c in "ًٌٍَُِّْٰٓ"))
    check("و خط فاصلهٔ بلند هم ندارد", "—" not in js)
    got = json.loads(js[js.index("["):-1])
    check("همان تعداد، بدون تایپِ دستی", len(got) == len(perks), len(got))


# ── ۲ و ۶ و ۷: در مرورگرِ واقعی ────────────────────────────────────────────
def test_browser():
    print("\n── در مرورگرِ واقعی ──────────────────────────────────────")
    from _cdp_driver import HeadlessChromium
    from _test_server_harness import IsolatedServer
    import subprocess

    seed = (
        "import sys; sys.path.insert(0, '/opt/mohsen-app')\n"
        "import gold_shop\n"
        "sys.path.insert(0, '/opt/mohsen-app/scripts')\n"
        "import _gold_demo_fixture; _gold_demo_fixture.seed(0)\n"
        "gold_shop.save_item(0, {'name':'زمرد','cls':'gem','code':'Z1',"
        "'unit_price':3000000,'measure_unit':'ct','opening_qty':10,"
        "'opening_unit':'ct'})\n"
        "gold_shop.save_item(0, {'name':'برلیان','cls':'gem','code':'B1',"
        "'unit_price':5000000,'measure_unit':'ct','opening_qty':4,"
        "'opening_unit':'ct'})\n"
        "gold_shop.db().commit()\n"
        "print('seeded')\n")

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir),
                   GOLD_RATE_ONLINE="0")
        got = subprocess.run([sys.executable, "-c", seed],
                             cwd="/opt/mohsen-app", env=env,
                             capture_output=True, text=True)
        if "seeded" not in got.stdout:
            raise SystemExit("seed failed: " + (got.stderr or "")[-800:])
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})}).then(r=>r.json())"
            % (srv.username, srv.password), await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(2.4)

        def js(code):
            out = tab.eval_js(code)
            if isinstance(out, dict):
                out = (out.get("result") or {}).get("value")
            return out

        cid = int(js("(S.data.customers[0]||{}).id || 0") or 0)

        # ── ۶ «یک ریال کم و زیاد نباشه» ─────────────────────────────────
        js("txnSheet('buy', %d, null, 'melted', {cash:true})" % cid)
        tab.drain_events(1.6)
        js("var a=document.getElementById('t_amt'); a.value='5000000';"
           "a.dispatchEvent(new Event('input',{bubbles:true}));"
           "var m=document.getElementById('t_mes'); m.value='102000000';"
           "m.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.8)
        boxes = json.loads(js(
            "JSON.stringify({w:document.getElementById('t_w').value,"
            "total:document.getElementById('t_total').value,"
            "calc:(document.querySelector('#t_calc .tot .num')||{}).textContent})"))
        digits = str.maketrans("۰۱۲۳۴۵۶۷۸۹٬٫", "0123456789,.")
        check("وزن سه رقم اعشار است", boxes["w"] == "0.212", boxes)
        check("مبلغ نهایی همان مبلغِ واردشده است",
              boxes["total"].replace(",", "") == "5000000", boxes)
        check("و جمعِ روی صفحه هم همان است",
              boxes["calc"].translate(digits).replace(",", "") == "5000000",
              boxes)

        # …and the row that is actually written says the same number.
        js("document.getElementById('t_cust').value='%d';"
           "saveTxn();" % cid)
        tab.drain_events(2.0)
        saved = json.loads(js(
            "JSON.stringify((S.data.txns||[]).slice(0,1).map(function(t){"
            "return {total:t.total, weight:t.weight}}))"))
        check("و ثبتِ نهایی هم دقیقاً پنج میلیون است",
              saved and abs(float(saved[0]["total"]) - 5_000_000) < 0.5, saved)

        # ── ۲ کارتی که فقط با «متوجه شدم» بسته می‌شود ──────────────────
        js("openLockedSheet('<div class=\"sh-h\">اعلام</div>"
           "<button class=\"btn\" id=\"ackBtn\">متوجه شدم</button>')")
        tab.drain_events(1.0)
        check("ضربدرِ کارت دیده نمی‌شود",
              js("getComputedStyle(document.querySelector('#sheet .grip .x'))"
                 ".display") == "none")
        js("document.querySelector('#sheet .bd').click()")
        tab.drain_events(0.6)
        check("زدن روی پس‌زمینه کارت را نمی‌بندد",
              js("document.getElementById('sheet').classList.contains('shown')"))
        js("document.dispatchEvent(new KeyboardEvent('keydown',"
           "{key:'Escape',bubbles:true}))")
        tab.drain_events(0.6)
        check("Escape هم نمی‌بندد",
              js("document.getElementById('sheet').classList.contains('shown')"))
        js("history.back()")
        tab.drain_events(1.0)
        check("«برگشت» هم کارت را سرِ جایش می‌گذارد",
              js("document.getElementById('sheet').classList.contains('shown')"))
        js("closeSheet(false, true)")
        tab.drain_events(0.9)
        check("و «متوجه شدم» می‌بندد",
              not js("document.getElementById('sheet').classList.contains('shown')"))
        check("و قفل با کارت می‌رود، نه با اپ", js("!SH.locked"))

        # ── ۵ سه نگین روی یک ثبت ────────────────────────────────────────
        js("txnSheet('sell', %d, null, 'item', {})" % cid)
        tab.drain_events(1.6)
        js("var s=document.getElementById('t_hasgem'); s.value='1';"
           "s.dispatchEvent(new Event('change',{bubbles:true}));")
        tab.drain_events(0.7)
        js("gemAdd()")
        tab.drain_events(0.5)
        picked = json.loads(js(
            "JSON.stringify(Array.prototype.map.call("
            "document.querySelectorAll('#t_gemrows .gemrow .g-id'),"
            "function(s){return s.value}))"))
        check("دو ردیفِ نگین کشیده می‌شود", len(picked) == 2, picked)
        check("و ردیفِ دوم همان نگینِ اول نیست",
              len(set(picked)) == 2, picked)
        check("کادرِ مقدار خالی می‌ماند، نه صفر",
              js("document.querySelector('#t_gemrows .g-qty').value") == "",
              js("document.querySelector('#t_gemrows .g-qty').value"))
        js("gemDel(1)")
        tab.drain_events(0.5)
        check("حذفِ یک ردیف، فقط همان را می‌برد",
              js("document.querySelectorAll('#t_gemrows .gemrow').length") == 1)

        # ── ۷.۲ و ۷.۱ کارتِ خالی، و دکمهٔ پاک کردن ─────────────────────
        js("closeSheet(false,true)")
        tab.drain_events(0.8)
        js("S.view='ai'; AI.chat=[]; AI.offer=null; AI._shownCount=null;"
           "render()")
        tab.drain_events(1.2)
        check("کادرِ خالیِ گفتگو استیکرِ خودش را دارد",
              js("!!document.querySelector('.ai-thread .ai-hello svg')"))
        check("و دکمهٔ پاک کردن روی گفتگوی خالی نیست",
              not js("!!document.querySelector('[data-act=ai-clear]')"))
        js("AI.chat=[{question:'سلام',answer:'سلام',at:'',numbers:[],links:[],"
           "model:'',confidence:0}]; AI._shownCount=null; render()")
        tab.drain_events(1.0)
        check("با یک پیام، استیکر می‌رود",
              not js("!!document.querySelector('.ai-thread .ai-hello')"))
        wipe = json.loads(js(
            "(function(){var b=document.querySelector('[data-act=ai-clear]');"
            "if(!b) return JSON.stringify(null);"
            "var cs=getComputedStyle(b), h3=getComputedStyle(b.parentNode);"
            "return JSON.stringify({tag:b.tagName, size:parseFloat(cs.fontSize),"
            "head:parseFloat(h3.fontSize), border:cs.borderTopWidth,"
            "bd:cs.borderTopColor, bg:cs.backgroundColor, col:cs.color,"
            "svg:!!b.querySelector('svg')})})()"))
        check("«پاک کردن» یک دکمه است", wipe and wipe["tag"] == "BUTTON", wipe)
        check("و از تیترِ کنارش کوچک‌تر", wipe and wipe["size"] < wipe["head"],
              wipe)
        check("و توی کادرِ خودش نشسته",
              wipe and float(wipe["border"].replace("px", "")) > 0, wipe)
        red = lambda c: [int(x) for x in re.findall(r"\d+", c or "")[:3]]
        check("و کادرش قرمز است",
              wipe and red(wipe["bd"])[0] > red(wipe["bd"])[1] + 40
              and red(wipe["bd"])[0] > red(wipe["bd"])[2] + 40, wipe)

        # ── ۷.۳ کارتِ «ثبت کن» ─────────────────────────────────────────
        js("AI.offer={op:'add',id:0,kind_fa:'فروش',ready:true,warnings:[],"
           "customer_name:'حاج رضا',customer_typed:'حاج رضا',"
           "fields:{kind:'sell',trade:'item',customer_id:%d,day:'2026-09-07',"
           "weight:3,purity:750,rate:7100000,wage_kind:'pct',wage_val:8}};"
           "AI._shownCount=null; render()" % cid)
        tab.drain_events(1.0)
        check("کارتِ پیش‌نویس کشیده می‌شود",
              js("!!document.querySelector('.ai-draft')"))
        check("و می‌گوید هنوز چیزی ثبت نشده",
              "هنوز هیچ چیزی ثبت نشده" in (js(
                  "document.querySelector('.ai-draft').textContent") or ""))
        before = js("(S.data.txns||[]).length")
        js("document.querySelector('[data-act=ai-draft-save]').click()")
        tab.drain_events(2.4)
        after = js("(S.data.txns||[]).length")
        check("و با «ثبت کن» واقعاً ثبت می‌شود", after == before + 1,
              (before, after))
        check("و کارت بعدش می‌رود", not js("!!document.querySelector('.ai-draft')"))

        errs = js("(window.__err||[]).join(' | ')")
        check("هیچ خطای تازه‌ای در کنسول نیست", not errs, errs)


def main():
    test_stones()
    test_coin_purity()
    test_assistant()
    test_source()
    test_browser()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    if FAIL:
        for name in FAIL:
            print("   ✗ " + name)
        sys.exit(1)


if __name__ == "__main__":
    main()
