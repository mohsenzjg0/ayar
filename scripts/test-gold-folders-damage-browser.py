#!/usr/bin/env python3
"""The same six changes, driven through the real app with real taps.

The ledger suite next door proves the arithmetic. This proves the SCREENS:
that the folder band on «کارهای ساخته» opens and shuts, that «قطعهٔ تازه» in
ورود جنس really files a piece into a folder, that an ارز form has no gold
questions on it any more, and that «ضرر (شارژ مسدودی)» writes what it says it
writes — through the buttons, not through the API.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-folders-damage-browser.py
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
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 1500)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.5)
        tab.eval_js("window.__errs=[];window.addEventListener('error',"
                    "function(e){window.__errs.push(String(e.message));});")
        seed_tab(srv, tab)
        tab.drain_events(2.5)

        # ── پوشه‌ها ───────────────────────────────────────────────────────
        print("\n── پوشه‌های کارهای ساخته ─────────────────────────────────")
        tab.eval_js("api('folder',{name:'گردنبند'}).then(function(){"
                    "return api('state');}).then(function(j){"
                    "S.data=j.state;S.view='stock';render();})",
                    await_promise=True)
        tab.drain_events(1.5)
        fid = tab.eval_js("String(S.data.folders[0].id)")
        band = ".subfold[data-cls=\\\"gf%s\\\"]" % fid
        check("پوشه روی قفسهٔ کارهای ساخته پیدا می‌شود",
              tab.eval_js("!!document.querySelector('%s')" % band))
        check("پوشه ردیف موجودی نساخت",
              tab.eval_js("JSON.stringify((S.data.items||[]).filter("
                          "function(i){return i.name==='گردنبند';}))") == "[]")
        tab.eval_js("document.querySelector('%s').click()" % band)
        tab.drain_events(1.0)
        check("لمس پوشه، جمعش می‌کند",
              tab.eval_js("document.querySelector('%s')"
                          ".classList.contains('shut')" % band))
        tab.eval_js("document.querySelector('%s').click()" % band)
        tab.drain_events(1.0)
        check("…و دوباره بازش می‌کند",
              not tab.eval_js("document.querySelector('%s')"
                              ".classList.contains('shut')" % band))
        tab.eval_js("document.querySelector('.subfold .sf-e').click()")
        tab.drain_events(1.2)
        check("«ویرایش» پوشه را با اسم خودش باز می‌کند",
              tab.eval_js("(document.getElementById('fo_name')||{}).value")
              == "گردنبند")

        # ── قطعهٔ تازه از ورود جنس، داخل پوشه ─────────────────────────────
        print("\n── قطعهٔ تازه از ورود جنس ────────────────────────────────")
        cust = tab.eval_js("String(S.data.customers[0].id)")
        tab.eval_js("closeSheet();txnSheet('gold_in',%s,null,'item')" % cust)
        tab.drain_events(1.4)
        check("«جنس و مصنوع» در ورود جنس انتخاب‌شدنی است",
              tab.eval_js("!!document.querySelector("
                          "'[data-act=trade-mode][data-trade=item]')"))
        tab.eval_js("gsSet('t_item','new');var s=document.getElementById("
                    "'t_item');s.dispatchEvent(new Event('input',"
                    "{bubbles:true}));s.dispatchEvent(new Event('change',"
                    "{bubbles:true}));")
        tab.drain_events(0.8)
        check("«قطعهٔ تازه» جعبهٔ اسم را باز می‌کند",
              tab.eval_js("!!document.getElementById('t_newitem')"))
        check("…و کنارش پوشه را می‌پرسد",
              tab.eval_js("!!document.getElementById('t_newfolder')"))
        tab.eval_js("document.getElementById('t_newitem').value='گردنبند قلب';"
                    "document.getElementById('t_w').value='12.5';"
                    "gsSet('t_newfolder','%s');" % fid)
        tab.eval_js("saveTxn()")
        tab.drain_events(3.0)
        made = tab.eval_js(
            "JSON.stringify((S.data.items||[]).filter(function(i){"
            "return i.name==='گردنبند قلب';}).map(function(i){"
            "return [i.folder_id, i.weight];}))")
        check("قطعه، مستقل و داخل پوشه ثبت شد",
              made == "[[%s,12.5]]" % fid, made)

        # ── ارز، بدون سؤال طلا ────────────────────────────────────────────
        print("\n── فرم ارز ──────────────────────────────────────────────")
        tab.eval_js("closeSheet();itemSheet({cls:'currency'},'currency')")
        tab.drain_events(1.4)
        check("وزن دیگر روی فرم ارز دیده نمی‌شود",
              tab.eval_js("(document.getElementById('it_w')||{}).type")
              == "hidden")
        check("عیار هم همین‌طور",
              tab.eval_js("(document.getElementById('it_p')||{}).type")
              == "hidden")
        opts = tab.eval_js(
            "var s=document.getElementById('it_unit');"
            "s?JSON.stringify(Array.prototype.map.call(s.options,"
            "function(o){return o.text;})):'[]'")
        check("«دقیقاً چیست» فقط ارز دارد",
              "طلا" not in opts and "نقره" not in opts and "دلار" in opts,
              opts)
        check("و پوشه از فرم ارز نمی‌پرسد",
              not tab.eval_js("!!document.getElementById('it_folder')"))

        # ── ضرر ───────────────────────────────────────────────────────────
        print("\n── ضرر (شارژ مسدودی) ────────────────────────────────────")
        tab.eval_js("closeSheet();openCustomer(%s)" % cust)
        tab.drain_events(2.0)
        check("دکمهٔ ضرر روی کارت مشتری است",
              tab.eval_js("!!document.querySelector('[data-act=damage-sheet]')"))
        tab.eval_js("document.querySelector('[data-act=damage-sheet]').click()")
        tab.drain_events(1.4)
        check("اول می‌پرسد ضرر با کیست",
              tab.eval_js("!!document.querySelector("
                          "'[data-act=dmg-side][data-v=pay]')")
              and not tab.eval_js("!!document.querySelector("
                                  "'[data-act=dmg-trade]')"))
        tab.eval_js("document.querySelector("
                    "'[data-act=dmg-side][data-v=receive]').click()")
        tab.drain_events(0.9)
        check("بعد می‌پرسد روی چه چیزی — طلا، نقره، ارز",
              tab.eval_js("JSON.stringify(Array.prototype.map.call("
                          "document.querySelectorAll('[data-act=dmg-trade]'),"
                          "function(b){return b.getAttribute('data-v');}))")
              == '["gold","silver","currency"]')
        tab.eval_js("document.querySelector("
                    "'[data-act=dmg-trade][data-v=silver]').click()")
        tab.drain_events(1.0)
        check("نقره «خطی» ندارد",
              not tab.eval_js("!!document.querySelector('[data-act=dmg-mode]')"))
        tab.eval_js("document.querySelector("
                    "'[data-act=dmg-trade][data-v=gold]').click()")
        tab.drain_events(1.0)
        check("طلا «گرمی» و «خطی» دارد",
              tab.eval_js("!!document.querySelector("
                          "'[data-act=dmg-mode][data-v=line]')"))
        tab.eval_js("var r=document.getElementById('dmg_r');r.value='50000';"
                    "r.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var w=document.getElementById('dmg_w');w.value='10';"
                    "w.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.8)
        check("جمعش را همان‌جا می‌گوید",
              "۵۰۰" in tab.eval_js(
                  "(document.getElementById('dmg_calc')||{}).textContent||''"),
              tab.eval_js(
                  "(document.getElementById('dmg_calc')||{}).textContent||''"))
        money = "String((S.data.customers.filter(function(c){" \
                "return c.id===%s;})[0]||{}).money||0)" % cust
        before = float(tab.eval_js(money))
        tab.eval_js("document.querySelector('[data-act=save-damage]').click()")
        tab.drain_events(3.0)
        after = float(tab.eval_js(money))
        check("ضرر روی دفتر پولی می‌نشیند و ما طلبکار می‌شویم",
              abs((after - before) - 500_000) < 1, (before, after))
        tab.eval_js("closeSheet();S.view='home';render()")
        tab.drain_events(1.5)
        check("و در «آخرین کارها» اسم فارسی‌اش را دارد",
              "ضرر" in tab.eval_js("document.body.textContent"))
        check("هیچ خطای جاوااسکریپتی نداد",
              tab.eval_js("JSON.stringify(window.__errs)") == "[]",
              tab.eval_js("JSON.stringify(window.__errs)"))


if __name__ == "__main__":
    main()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("   ✗ " + f)
    print("═" * 62)
    sys.exit(1 if FAIL else 0)
