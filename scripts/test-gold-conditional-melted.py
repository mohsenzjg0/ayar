#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عیار، ۱۷ شهریور ۱۴۰۵ — پنج خواستهٔ محسن دربارهٔ آبشده، جنس و مبلغ.

  ۱. «حذف گزینهٔ نگین از بخش آبشده.» A bar has no stone: whatever the stone
     was set in went into the pot long before the row was written.
  ۲. «آبشدهٔ شرطی.» A parcel back from the lab whose assay has not arrived is
     carried at a provisional ۷۵۰, keeps its انگ and its آزمایشگاه as its only
     identity, and sits in a column of its own in موجودی so it is not
     forgotten. It arrives through two doors: a trade, and the ذوب tab.
  ۳. «جنسی که خروج زدیم، موقع ویرایش دیگر نمی‌آید.» An emptied piece is hidden
     from موجودی — rightly — but reopening the entry that emptied it must
     still show it, or a one-percent correction moves somebody else's shelf.
  ۴. «مبلغ کل یعنی همان مبلغ.» ۵٬۰۰۰٬۰۰۰ at مظنه ۱۰۲٬۰۰۰٬۰۰۰ is ۰٫۲۱۲ گرم, and
     ۰٫۲۱۲ گرم back at that rate is ۴٬۹۹۱٬۹۲۰ — the eight thousand toman that
     used to sit at the bottom of a پولی invoice.
  ۵. «حذف مظنه و قیمت گرم از ورود و خروج.» ورود و خروج جنس are the metal
     moving; the price is settled on the invoice that goes with it.

The browser half needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-conditional-melted.py
"""
import json
import os
import pathlib
import subprocess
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
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-cond-")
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


# ── ۲ آبشدهٔ شرطی، روی سرور ────────────────────────────────────────────────
def test_conditional():
    print("\n── آبشدهٔ شرطی ───────────────────────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "امیر"})

    tid = g.add_txn(0, {"kind": "gold_in", "customer_id": cid,
                        "trade": "melted", "weight": 50, "conditional": 1,
                        "tag": "۹۱۳", "lab": "بوعلی"})
    row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("ثبت، شرطی بودنش را نگه می‌دارد", row["conditional"] == 1, row["conditional"])
    check("و عیارش پیش‌فرض ۷۵۰ است", near(row["purity"], 750), row["purity"])
    bar = item_of(g, row["item_id"])
    check("قفسه‌اش هم شرطی است", bar.get("conditional") == 1, bar)
    check("و اسمش این را می‌گوید", "شرطی" in bar.get("name", ""), bar.get("name"))
    check("انگ و آزمایشگاه رویش هست",
          bar.get("tag") == "۹۱۳" and bar.get("lab") == "بوعلی", bar)

    # A second, ordinary 750 bar must NOT pour into the شرطی pile — its number
    # is a placeholder, not an assay.
    t2 = g.add_txn(0, {"kind": "gold_in", "customer_id": cid,
                       "trade": "melted", "weight": 10, "purity": 750,
                       "tag": "۹۱۳", "lab": "بوعلی"})
    r2 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (t2,)).fetchone())
    check("آبشدهٔ قطعیِ ۷۵۰ روی پوشهٔ شرطی نمی‌نشیند",
          r2["item_id"] != row["item_id"], (r2["item_id"], row["item_id"]))
    check("و خودش شرطی نیست", r2["conditional"] == 0, r2["conditional"])

    # Going OUT of the شرطی pile: naming the pile is the only way in.
    out = g.add_txn(0, {"kind": "gold_out", "customer_id": cid,
                        "trade": "melted", "weight": 20, "purity": 750,
                        "item_id": row["item_id"]})
    orow = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                               (out,)).fetchone())
    check("خروج از پوشهٔ شرطی، خودش شرطی ثبت می‌شود",
          orow["conditional"] == 1, orow["conditional"])
    check("و وزنِ پوشه کم می‌شود",
          near(item_of(g, row["item_id"])["weight"], 30), item_of(g, row["item_id"]))

    # Pouring onto a قطعی pile is قطعی, whatever the form said.
    t3 = g.add_txn(0, {"kind": "gold_in", "customer_id": cid, "trade": "melted",
                       "weight": 5, "conditional": 1,
                       "item_id": r2["item_id"]})
    r3row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                                (t3,)).fetchone())
    check("ریختن روی پوشهٔ قطعی، شرطی‌اش نمی‌کند",
          r3row["conditional"] == 0, r3row["conditional"])

    # A caller that does not ASK the question does not answer it either: the
    # importer, an older tab and the کالا price sheet all send no `conditional`
    # key, and reading that silence as «قطعی» would un-mark a bar silently.
    g.save_item(0, {"id": row["item_id"], "cls": "melted", "purity": 750,
                    "weight": 30, "tag": "۹۱۳", "lab": "بوعلی"})
    check("ذخیرهٔ بی‌سؤال، شرطی بودن را پاک نمی‌کند",
          item_of(g, row["item_id"]).get("conditional") == 1,
          item_of(g, row["item_id"]))

    # …and finalising it: the shelf becomes قطعی and takes its real عیار.
    g.save_item(0, {"id": row["item_id"], "cls": "melted", "purity": 752,
                    "weight": 30, "tag": "۹۱۳", "lab": "بوعلی",
                    "conditional": 0})
    done = item_of(g, row["item_id"])
    check("«قطعی» زدن، شرطی بودن را برمی‌دارد", done.get("conditional") == 0, done)
    check("و اسمش دیگر «شرطی» نمی‌گوید", "شرطی" not in done.get("name", ""),
          done.get("name"))
    check("و عیار واقعی‌اش می‌نشیند", near(done.get("purity"), 752), done)

    # The receipt says so, while it is still شرطی.
    line = g._txn_lines(dict(g.db().execute(
        "SELECT * FROM gs_txn WHERE id=?", (tid,)).fetchone()), 0)
    check("روی رسید هم نوشته می‌شود", "شرطی" in line[1], line[1])

    # ذوب: a bar out of our own furnace before the assay is back.
    pot = g.save_item(0, {"name": "شکسته", "cls": "scrap", "purity": 750,
                          "weight": 100})
    mid = g.save_melt(0, {"day": "2026-09-07", "out_weight": 90,
                          "conditional": 1, "tag": "۲۵", "lab": "خواجوی",
                          "lines": [{"item_id": pot, "weight": 100}]})
    melt = [m for m in g.melts(0) if m["id"] == mid][0]
    mbar = item_of(g, melt["item_id"])
    check("آبشدهٔ درآمده از کوره هم می‌تواند شرطی باشد",
          mbar.get("conditional") == 1, mbar)
    check("و عیارش ۷۵۰ ثبت می‌شود", near(melt["out_purity"], 750), melt)

    # «نبض دفتر» is where a shop is told what still needs doing, and gold
    # carried at a عیار nobody measured belongs on that list — but not on the
    # day it arrived.
    sys.modules.pop("gold_ai", None)
    import gold_ai
    g.db().execute("UPDATE gs_item SET created_at='2026-08-01T00:00:00+00:00' "
                   "WHERE cls='melted' AND conditional=1")
    g.db().commit()
    hits = [f for f in (gold_ai.pulse(0) or {}).get("findings", [])
            if f["check"] == "melt_conditional"]
    check("دستیار هم آبشدهٔ شرطیِ فراموش‌شده را می‌بیند", len(hits) == 1, hits)
    check("و وزنش را می‌گوید", hits and hits[0]["gold"] > 0, hits)


# ── ۱ آبشده نگین ندارد ────────────────────────────────────────────────────
def test_no_gem_on_melted():
    print("\n── آبشده نگین ندارد ─────────────────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "کاظمی"})
    zom = g.save_item(0, {"name": "زمرد", "cls": "gem", "code": "Z1",
                          "unit_price": 3_000_000, "measure_unit": "ct",
                          "opening_qty": 10, "opening_unit": "ct"})
    msg = err(g, g.add_txn, 0, {"kind": "buy", "customer_id": cid,
                                "trade": "melted", "weight": 10,
                                "purity": 995, "rate": 7_000_000,
                                "gems": [{"item_id": zom, "qty": 1,
                                          "unit": "ct"}]})
    check("سرور نگین روی آبشده را رد می‌کند", msg and "آبشده" in msg, msg)
    check("و قفسهٔ نگین دست‌نخورده می‌ماند",
          near(item_of(g, zom)["weight"], 2.0, 1e-4), item_of(g, zom))
    # …but a ring still takes one.
    ring = g.save_item(0, {"name": "انگشتر", "cls": "gold", "purity": 750,
                           "weight": 20})
    ok = g.add_txn(0, {"kind": "sell", "customer_id": cid, "trade": "item",
                       "item_id": ring, "weight": 5, "purity": 750,
                       "rate": 7_000_000,
                       "gems": [{"item_id": zom, "qty": 1, "unit": "ct"}]})
    check("ولی انگشتر هنوز نگین می‌گیرد", bool(ok), ok)

    src = APP.read_text(encoding="utf-8")
    check("فرمِ آبشده هم کادرِ نگین نمی‌سازد",
          "if(isMetal && !isMelted && ((isInvoice && trade!=='gold') || isGoods))"
          in src)


# ── ۳ ویرایشِ ثبتی که قفسه‌اش را خالی کرده ─────────────────────────────────
def test_emptied_piece():
    print("\n── جنسِ تمام‌شده، موقع ویرایش ────────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "امیر"})
    piece = g.save_item(0, {"name": "النگو آینه‌ای", "cls": "gold",
                            "purity": 750, "weight": 10})
    tid = g.add_txn(0, {"kind": "gold_out", "customer_id": cid,
                        "trade": "gold", "item_id": piece, "weight": 10,
                        "purity": 750, "profit_pct": 3})
    check("قفسه خالی شد و از موجودی رفت",
          item_of(g, piece).get("archived") == 1, item_of(g, piece))
    # Only the percentage changes — the piece is the same piece.
    g.update_txn(0, tid, {"kind": "gold_out", "customer_id": cid,
                          "trade": "gold", "item_id": piece, "weight": 10,
                          "purity": 750, "profit_pct": 4})
    row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("ویرایشِ درصد، همان قطعه را نگه می‌دارد", row["item_id"] == piece,
          row["item_id"])
    check("و وزنِ حسابی با درصدِ تازه حساب می‌شود",
          near(abs(row["gold"]), 10.4), row["gold"])

    src = APP.read_text(encoding="utf-8")
    check("فرم، قطعهٔ انتخاب‌شده را همیشه توی فهرست نگه می‌دارد",
          "function keepSelected(sel, list)" in src)
    for fn in ("itemOptions", "meltedOptions", "scrapOptions"):
        check("«%s» از همان قاعده رد می‌شود" % fn,
              ("keepSelected(sel," in
               src.split("function %s(" % fn, 1)[1][:400]))


# ── ۴ مبلغ، دقیقاً همان مبلغ ───────────────────────────────────────────────
def test_amount_is_exact():
    print("\n── مبلغ، دقیقاً همان مبلغ ───────────────────────────────")
    g = fresh()
    cid = g.save_customer(0, {"name": "حاج رضا"})
    rate = 102_000_000 / 4.3318          # مظنه ۱۰۲ میلیون
    tid = g.add_txn(0, {"kind": "buy", "trade": "gold", "cash": True,
                        "customer_id": cid, "day": "2026-09-07",
                        "weight": 0.212, "purity": 750, "rate": rate,
                        "amount": 5_000_000, "total": 5_000_000})
    row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("جمعِ ثبت‌شده دقیقاً همان مبلغ است", near(row["total"], 5_000_000),
          row["total"])
    check("و پولِ طلا هم همان است، نه وزنِ گردشده ضربدر نرخ",
          near(row["gold_value"], 5_000_000), row["gold_value"])
    check("و وزن سه رقم اعشار می‌ماند", near(row["weight"], 0.212), row["weight"])
    check("و روی حساب مشتری همان مبلغ نشسته", near(row["money"], -5_000_000),
          row["money"])

    # With an اجرت on top, the metal leg is still the typed amount and the
    # breakdown still adds up to the total.
    t2 = g.add_txn(0, {"kind": "sell", "trade": "gold", "cash": True,
                       "customer_id": cid, "weight": 0.212, "purity": 750,
                       "rate": rate, "amount": 5_000_000,
                       "wage_kind": "pct", "wage_val": 10})
    r2 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (t2,)).fetchone())
    check("با اجرت هم، پولِ طلا همان مبلغ است",
          near(r2["gold_value"], 5_000_000), r2["gold_value"])
    check("و جمع، مبلغ به‌علاوهٔ اجرت است", near(r2["total"], 5_500_000),
          r2["total"])
    check("و اجزا با جمع می‌خوانند",
          near(r2["gold_value"] + r2["wage_amt"] + r2["profit_amt"]
               + r2["vat_amt"], r2["total"]), dict(r2))

    # …and when only «مبلغ نهایی» was typed, the breakdown is reconciled to it.
    t3 = g.add_txn(0, {"kind": "buy", "trade": "melted", "cash": True,
                       "customer_id": cid, "weight": 0.212, "purity": 750,
                       "rate": rate, "total": 5_000_000})
    r3row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                                (t3,)).fetchone())
    check("و اگر فقط «مبلغ نهایی» نوشته شده باشد هم همین‌طور",
          near(r3row["gold_value"], 5_000_000), r3row["gold_value"])

    # A coin sale is priced per piece and must be untouched by all of this.
    coin = g.save_item(0, {"name": "ربع ۸۶", "cls": "coin", "weight": 2.03,
                           "purity": 900, "count": 5,
                           "unit_price": 40_000_000})
    t4 = g.add_txn(0, {"kind": "sell", "trade": "coin", "cash": True,
                       "customer_id": cid, "unit": "item:%d" % coin,
                       "count": 2, "unit_price": 40_000_000})
    r4 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (t4,)).fetchone())
    check("سکه هنوز از قیمتِ دانه‌ای‌اش حساب می‌شود",
          near(r4["gold_value"], 80_000_000), r4["gold_value"])


# ── ۵ ورود و خروج، بی‌قیمت ─────────────────────────────────────────────────
def test_goods_have_no_price():
    print("\n── ورود و خروج، بی‌قیمت ─────────────────────────────────")
    src = APP.read_text(encoding="utf-8")
    check("فرم می‌داند ورود و خروج نرخ نمی‌خواهد", "var wantsRate = !isGoods;"
          in src)
    check("و مظنه هم با همان قاعده می‌رود", "var mes = wantsRate" in src)
    check("ولی انگ و آزمایشگاه سرِ جایشان می‌مانند",
          "var tagBox = wantsTag" in src)
    check("و وقتی کادرِ نرخ نیست، اصلاً فرستاده نمی‌شود",
          "rate: document.getElementById('t_r') ? nval('t_r') : undefined,"
          in src)

    # The server still stamps the day's rate when the form says nothing.
    g = fresh()
    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "امیر"})
    piece = g.save_item(0, {"name": "النگو", "cls": "gold", "purity": 750,
                            "weight": 20})
    tid = g.add_txn(0, {"kind": "gold_out", "customer_id": cid,
                        "trade": "gold", "item_id": piece, "weight": 5,
                        "purity": 750})
    row = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?",
                              (tid,)).fetchone())
    check("خروج بدون نرخ، نرخِ روز را می‌گیرد", row["rate"] > 0, row["rate"])
    check("و پولی جابه‌جا نمی‌کند", near(row["total"], 0), row["total"])


# ── در مرورگرِ واقعی ───────────────────────────────────────────────────────
def test_browser():
    print("\n── در مرورگرِ واقعی ─────────────────────────────────────")
    from _cdp_driver import HeadlessChromium
    from _test_server_harness import IsolatedServer

    seed = (
        "import sys; sys.path.insert(0, '/opt/mohsen-app')\n"
        "import gold_shop as g\n"
        "sys.path.insert(0, '/opt/mohsen-app/scripts')\n"
        "import _gold_demo_fixture; _gold_demo_fixture.seed(0)\n"
        "cid = g.save_customer(0, {'name': 'امیر'})\n"
        "iid = g.save_item(0, {'name': 'النگو آینه‌ای', 'cls': 'gold',\n"
        "                      'purity': 750, 'weight': 10})\n"
        "g.add_txn(0, {'kind': 'gold_out', 'customer_id': cid,\n"
        "              'trade': 'gold', 'item_id': iid, 'weight': 10,\n"
        "              'purity': 750, 'profit_pct': 3})\n"
        "g.db().commit()\n"
        "print('seeded')\n")

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir),
                   GOLD_RATE_ONLINE="0")
        got = subprocess.run([sys.executable, "-c", seed], cwd="/opt/mohsen-app",
                             env=env, capture_output=True, text=True)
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

        def fields():
            return json.loads(js(
                "JSON.stringify(Array.prototype.map.call("
                "document.querySelectorAll('#sheet input,#sheet select,"
                "#sheet textarea'),function(e){return e.id}))"))

        cid = int(js("(S.data.customers.filter(function(c){"
                     "return c.name==='امیر'})[0]||{}).id||0") or 0)

        # ── ۱ فرمِ آبشده کادرِ نگین ندارد ────────────────────────────────
        js("txnSheet('buy', %d, null, 'melted', {})" % cid)
        tab.drain_events(1.5)
        f = fields()
        check("خرید آبشده کادرِ نگین ندارد", "t_hasgem" not in f, f)
        check("ولی کادرِ قطعی/شرطی دارد", "t_cond" in f, f)

        # ── ۲ شرطی، از فرم تا قفسه ──────────────────────────────────────
        js("var s=document.getElementById('t_cond'); s.value='1';"
           "s.dispatchEvent(new Event('change',{bubbles:true}));")
        tab.drain_events(0.7)
        check("شرطی که شد، عیار ۷۵۰ می‌شود", js("val('t_p')") == "750",
              js("val('t_p')"))
        check("و می‌گوید چه اتفاقی می‌افتد",
              "شرطی" in (js("(document.getElementById('t_condnote')||{})"
                            ".textContent") or ""))
        js("document.getElementById('t_w').value='50';"
           "document.getElementById('t_w').dispatchEvent("
           "new Event('input',{bubbles:true}));"
           "document.getElementById('t_tag').value='۹۱۳';"
           "document.getElementById('t_lab').value='بوعلی';"
           "saveTxn();")
        tab.drain_events(2.2)
        bars = json.loads(js(
            "JSON.stringify((S.data.items||[]).filter(function(i){"
            "return i.cls==='melted' && i.conditional;}).map(function(i){"
            "return [i.name, i.weight, i.purity];}))"))
        check("آبشدهٔ شرطی روی قفسه نشست", len(bars) == 1, bars)
        check("با عیار موقتِ ۷۵۰", bars and near(bars[0][2], 750), bars)

        js("S.view='stock'; render()")
        tab.drain_events(1.4)
        folders = json.loads(js(
            "JSON.stringify(Array.prototype.map.call("
            "document.querySelectorAll('.foldcap span:first-child'),"
            "function(e){return e.textContent;}))"))
        check("موجودی ستونِ جدا برای شرطی‌ها دارد",
              any("شرطی" in x for x in folders), folders)
        body = js("document.getElementById('app').textContent")
        check("و بالای صفحه یادآوری می‌کند", "آبشدهٔ شرطی" in body)

        # ── ۳ ویرایشِ خروجی که قفسه‌اش را خالی کرد ──────────────────────
        js("S.view='txns'; render()")
        tab.drain_events(1.2)
        tid = js("(function(){var t=(S.data.txns||[]).filter(function(x){"
                 "return x.kind==='gold_out';})[0];return t?t.id:0;})()")
        js("editTxn(%d)" % tid)
        tab.drain_events(1.7)
        sel = json.loads(js(
            "(function(){var s=document.getElementById('t_item');"
            "return JSON.stringify({v:s.value, o:Array.prototype.map.call("
            "s.options,function(o){return o.textContent;})});})()"))
        want = js("(function(){var t=findTxn(%d);return String(t.item_id);})()"
                  % tid)
        check("جنسِ تمام‌شده هنوز توی فهرست هست، و انتخاب‌شده",
              sel["v"] == want, (sel["v"], want))
        check("و می‌گوید چرا خالی است",
              any("تمام شده" in x for x in sel["o"]), sel["o"])

        # ── ۵ ورود و خروج، بی‌مظنه و بی‌نرخ ─────────────────────────────
        js("closeSheet(false,true)")
        tab.drain_events(0.7)
        js("txnSheet('gold_in', %d, null, 'melted', {})" % cid)
        tab.drain_events(1.5)
        f = fields()
        check("ورود جنس نه نرخ دارد نه مظنه",
              "t_r" not in f and "t_mes" not in f and "t_amt" not in f, f)
        check("ولی انگ و آزمایشگاهش هست",
              "t_tag" in f and "t_lab" in f, f)
        js("closeSheet(false,true)")
        tab.drain_events(0.6)
        js("txnSheet('gold_out', %d, null, 'gold', {})" % cid)
        tab.drain_events(1.5)
        f = fields()
        check("خروج جنس هم همین‌طور",
              "t_r" not in f and "t_mes" not in f, f)
        js("closeSheet(false,true)")
        tab.drain_events(0.6)
        js("txnSheet('sell', %d, null, 'gold', {cash:true})" % cid)
        tab.drain_events(1.5)
        f = fields()
        check("ولی فروش پولی هنوز نرخ و مظنه و مبلغ کل دارد",
              "t_r" in f and "t_mes" in f and "t_amt" in f, f)

        # ── ۴ مبلغ، دقیقاً همان مبلغ — تا خودِ ردیف ─────────────────────
        js("var m=document.getElementById('t_mes'); m.value='102000000';"
           "m.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.7)
        js("var a=document.getElementById('t_amt'); a.value='5000000';"
           "a.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.9)
        boxes = json.loads(js(
            "JSON.stringify({w:val('t_w'), total:val('t_total'),"
            "calc:(document.querySelector('#t_calc .tot .num')||{})"
            ".textContent})"))
        check("وزن سه رقم اعشار است", boxes["w"] == "0.212", boxes)
        check("و مبلغ نهایی همان پنج میلیون",
              boxes["total"].replace(",", "") == "5000000", boxes)
        js("saveTxn()")
        tab.drain_events(2.2)
        saved = json.loads(js(
            "JSON.stringify((S.data.txns||[]).slice(0,1).map(function(t){"
            "return {total:t.total, gold_value:t.gold_value, weight:t.weight};"
            "}))"))
        check("و ردیفِ ذخیره‌شده هم دقیقاً پنج میلیون است",
              saved and near(saved[0]["total"], 5_000_000, 0.5), saved)
        check("و پولِ طلایش هم همان، نه هشت‌هزار تومان کمتر",
              saved and near(saved[0]["gold_value"], 5_000_000, 0.5), saved)

        # ── ذوب: آبشدهٔ شرطی از کوره ────────────────────────────────────
        js("closeSheet(false,true); S.view='melt'; render()")
        tab.drain_events(1.2)
        js("meltSheet()")
        tab.drain_events(1.7)
        f = fields()
        check("فرمِ ذوب هم قطعی/شرطی می‌پرسد", "ml_cond" in f, f)
        js("var s=document.getElementById('ml_cond'); s.value='1';"
           "s.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.7)
        check("و شرطی که شد، عیارش ۷۵۰ می‌شود", js("val('ml_op')") == "750",
              js("val('ml_op')"))

        boom = [e for e in (tab.exceptions or []) if "favicon" not in str(e)]
        check("هیچ خطای تازه‌ای در کنسول نیست", not boom, boom[:3])


def main():
    test_no_gem_on_melted()
    test_conditional()
    test_emptied_piece()
    test_amount_is_exact()
    test_goods_have_no_price()
    try:
        test_browser()
    except Exception as e:            # noqa: BLE001
        check("مرورگر بالا آمد", False, repr(e)[:400])
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
