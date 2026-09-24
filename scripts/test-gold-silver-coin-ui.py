#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عیار روی مرورگر — نقره، هشدار فروش بیشتر از موجودی، و برچسب تبدیل سکه.

The arithmetic for all three lives in test-gold-silver-coin-fixes.py. What
only shows up on a screen is here:

  ۱. فرم «ورود جنس ← نقره» نوع 925/995/999.9 را اجباری نشان می‌دهد و همان
     نوع روی قفسه ثبت می‌شود.
  ۲. هشدارِ «فقط بدون تحویل جنس» زیر تعداد سکه، و اینکه با انتخابِ «تحویل شد»
     ثبت جلویش گرفته می‌شود.
  ۳. ردیفِ تبدیل سکه به وزن طلا «تسویه» صدا زده نمی‌شود.

Needs a real chromium, so run OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-silver-coin-ui.py
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


def wait_txn_form(tab):
    """The sheet paints its skeleton first, then the heavy form controls."""
    return tab.eval_js(
        "new Promise(function(resolve,reject){var until=performance.now()+6000;"
        "(function poll(){if(document.getElementById('t_total')||"
        "document.getElementById('t_w')||document.getElementById('t_c'))"
        "return resolve(true);"
        "if(performance.now()>until)return reject(new Error('form timeout'));"
        "setTimeout(poll,25);})();})", await_promise=True, timeout=8)


def api(tab, path, body):
    return tab.eval_js("api(%r, %s)" % (path, body), await_promise=True,
                       timeout=10)


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)

        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)

        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)
        seed_tab(srv, tab)
        tab.drain_events(1.8)
        check("دفتر آزمایشی بارگذاری شد",
              tab.eval_js("S.data.customers.length") >= 1)

        cid = tab.eval_js("S.data.customers[0].id")

        # ── the two shelf rows this test is about ────────────────────────
        api(tab, "item", {"name": "شمش نقره ۹۹۹ آزمون", "cls": "silver",
                          "unit": "silver:999.9", "purity": 999.9,
                          "weight": 200})
        api(tab, "item", {"name": "پارسیان ۶۰۰ آزمون", "cls": "coin",
                          "weight": 0.600, "purity": 750, "count": 3,
                          "unit_price": 40000000})
        tab.eval_js("api('state')", await_promise=True, timeout=10)
        tab.drain_events(0.5)
        sv = tab.eval_js("(S.data.items.find(function(i){"
                         "return i.name==='شمش نقره ۹۹۹ آزمون';})||{}).id")
        coin = tab.eval_js("(S.data.items.find(function(i){"
                           "return i.name==='پارسیان ۶۰۰ آزمون';})||{}).id")
        check("قفسهٔ نقره و قفسهٔ سکهٔ آزمون ساخته شدند", bool(sv and coin),
              (sv, coin))

        # ── ۱. ورود جنسِ نقره ────────────────────────────────────────────
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=gold_in]').click()")
        wait_txn_form(tab)
        tab.eval_js("txnSheetBuild('gold_in', %d, null, 'silver', {})" % cid)
        tab.drain_events(0.5)
        check("۱-۱ انتخاب نوع نقره در فرم اجباری و سه‌گزینه‌ای است",
              tab.eval_js("!!document.getElementById('t_unit')") and
              tab.eval_js("document.getElementById('t_unit').options.length") == 3)
        tab.eval_js("gsSet('t_cust', %r)" % str(cid))
        tab.eval_js("gsSet('t_unit', 'silver:999.9')")
        tab.eval_js("gsSet('t_item', %r)" % str(sv))
        tab.eval_js("var e=document.getElementById('t_w');e.value='12';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var p=document.getElementById('t_p');p.value='999.9';"
                    "p.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.3)
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(1.2)
        check("۱-۲ ورود جنسِ نقره ثبت شد و شیت بسته شد",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        check("۱-۳ و نوع 999.9 بدون خطا ثبت شده است",
              not tab.eval_js(
                  "document.body.textContent.indexOf('نقره‌اش کدام است')>=0")
              and not tab.eval_js(
                  "document.body.textContent.indexOf('مشخص کن سکه')>=0"))
        weight = tab.eval_js(
            "(S.data.items.find(function(i){return i.id===%d;})||{}).weight" % sv)
        check("۱-۴ و ۱۲ گرم روی قفسهٔ نقره نشست", abs(weight - 212) < 0.01,
              weight)

        # ── ۲. فروش سکهٔ بیشتر از موجودی ─────────────────────────────────
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        wait_txn_form(tab)
        tab.eval_js("txnSheetBuild('sell', %d, null, 'coin', {})" % cid)
        tab.drain_events(0.5)
        tab.eval_js("gsSet('t_cust', %r)" % str(cid))
        tab.eval_js("gsSet('t_unit', 'item:%d')" % coin)
        tab.eval_js("var e=document.getElementById('t_c');e.value='5';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.4)
        hint = tab.eval_js("document.getElementById('t_stock').textContent")
        check("۲-۱ هشدارِ «فقط با فروش پولی» زیر تعداد می‌آید",
              "فروش پولی" in hint, hint)
        check("۲-۳ فروشِ عادی (جنس جابه‌جا می‌شود) همان هشدار را قرمز می‌کند",
              tab.eval_js("!!document.querySelector('#t_stock .neg')"),
              tab.eval_js("document.getElementById('t_stock').innerHTML"))
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(0.8)
        check("۲-۴ و ثبتِ تحویلی جلویش گرفته می‌شود (شیت باز می‌ماند)",
              tab.eval_js("document.getElementById('sheet')"
                          ".classList.contains('open')"))
        check("۲-۵ و می‌گوید باید «فروش پولی» بزنی",
              tab.eval_js("document.body.textContent.indexOf('فروش پولی')>=0"))

        # …and the same deal written as a «فروش پولی» goes straight through:
        # selling short IS a trade, and a promise moves no coin.
        tab.eval_js("txnSheetBuild('sell', %d, null, 'coin', {cash:true})" % cid)
        tab.drain_events(0.5)
        tab.eval_js("gsSet('t_cust', %r)" % str(cid))
        tab.eval_js("gsSet('t_unit', 'item:%d')" % coin)
        tab.eval_js("var e=document.getElementById('t_c');e.value='5';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        # «عیار برداشت» defaults to 900 — the assay of a real Iranian coin —
        # and the shelf row this fixture invents is a 750 one. The server is
        # right to refuse a withdrawal richer than the coin it comes out of
        # (see the two-purity rule), so the deal has to say 750 here. Without
        # this the sale was refused and every later check in this suite was
        # measuring a sale that never happened.
        tab.eval_js("var p=document.getElementById('t_p');"
                    "if(p){p.value='750';"
                    "p.dispatchEvent(new Event('input',{bubbles:true}));}")
        tab.drain_events(0.4)
        check("۲-۲ و در حالت پولی قرمزِ خطا نیست",
              not tab.eval_js("!!document.querySelector('#t_stock .neg')"),
              tab.eval_js("document.getElementById('t_stock').innerHTML"))
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(1.4)
        check("۲-۶ ولی همان فروش پولی ثبت می‌شود",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        left = tab.eval_js(
            "(S.data.items.find(function(i){return i.id===%d;})||{}).count" % coin)
        check("۲-۷ و قفسهٔ سکه هنوز ۳ تاست", abs(left - 3) < 0.001, left)

        # ── ۳. تبدیل سکه به وزن طلا ──────────────────────────────────────
        # The customer now owes us 5 coins; convert 2 of them.
        money_before = tab.eval_js(
            "(S.data.customers.find(function(c){return c.id===%d;})||{}).money"
            % cid)
        api(tab, "convert/coin-to-gold",
            "{customer_id:%d, item_id:%d, count:2}" % (cid, coin))
        tab.eval_js("api('state')", await_promise=True, timeout=10)
        tab.drain_events(0.6)
        money_after = tab.eval_js(
            "(S.data.customers.find(function(c){return c.id===%d;})||{}).money"
            % cid)
        check("۳-۱ پول مشتری روی صفحه هم مو نمی‌خورد",
              money_before == money_after, (money_before, money_after))

        row = tab.eval_js(
            "(function(){var t=S.data.txns.find(function(t){"
            "return t.mode==='to_gold';});return t?JSON.stringify("
            "{kind:t.kind,mode:t.mode,money:t.money,gold:t.gold,pend:t.pend,"
            "total:t.total,rate:t.rate,title:t.title}):null;})()")
        check("۳-۲ ردیف تبدیل با نشانِ to_gold به صفحه می‌رسد", bool(row), row)
        import json as _json
        r = _json.loads(row or "{}")
        check("۳-۳ و هیچ پولی رویش نیست",
              abs(r.get("money", 1)) < 1e-9 and abs(r.get("total", 1)) < 1e-9
              and abs(r.get("rate", 1)) < 1e-9, r)
        # The sale was «بدون تحویل», so the shop owes those coins: the
        # conversion must land on the SAME side, in grams.
        check("۳-۴ و وزنش دقیقاً ۱٫۲۰۰ گرم است (۲ × ۰٫۶۰۰)",
              abs(abs(r.get("gold", 0)) - 1.2) < 1e-9, r)
        check("۳-۵ و جهتش همان جهتِ تعهد سکه است (مغازه بدهکار)",
              r.get("gold", 0) < 0 and r.get("pend", 0) > 0, r)

        html = tab.eval_js(
            "(function(){var t=S.data.txns.find(function(t){"
            "return t.mode==='to_gold';});return t?txnRow(t):null;})()") or ""
        check("۳-۶ ردیفش «تبدیل سکه به وزن طلا» نوشته می‌شود",
              "تبدیل سکه به وزن طلا" in html, html[:200])
        check("۳-۷ و «تسویه» صدایش نمی‌کند", "تسویه" not in html, html[:200])

        stmt = tab.eval_js(
            "(function(){var t=S.data.txns.find(function(t){"
            "return t.mode==='to_gold';});return t?stmtRow(t):null;})()") or ""
        check("۳-۸ در گردش حساب مشتری هم همین‌طور",
              "تبدیل سکه به وزن طلا" in stmt and "تسویه" not in stmt,
              stmt[:200])

        errs = list(tab.exceptions) + [t for (kind, t) in tab.console_messages
                                       if kind == "error"]
        errs = [e for e in errs if "favicon" not in str(e).lower()]
        check("هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])


if __name__ == "__main__":
    main()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("   ✗ " + f)
    print("═" * 62)
    sys.exit(1 if FAIL else 0)
