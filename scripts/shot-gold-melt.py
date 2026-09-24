#!/usr/bin/env python3
"""Drive «ذوب» the way a goldsmith would, and photograph every stop.

Runs Mohsen's own example end to end through the REAL form — buy a ten-gram
750 necklace at 740, watch the valve line, melt it, read the verdict — because
the arithmetic being right is not the same as the screen saying so.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-melt.py [outdir]
"""
import base64
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gold-melt")
    out.mkdir(parents=True, exist_ok=True)
    bad = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 1600)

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
        tab.drain_events(2.0)

        # Mohsen's example is about ONE parcel, and the demo ships a pot with
        # scrap already in it — so the ledger is emptied and rebuilt with just
        # his necklace. Melting a mixed pot draws a proportional share, which
        # is correct behaviour and the wrong thing to assert his numbers on.
        tab.eval_js("api('wipe',{})", await_promise=True)
        tab.eval_js("api('customer',{name:'امیر'})", await_promise=True)
        tab.eval_js("api('rate',{day:S.data.today,gram18:7450000})",
                    await_promise=True)
        tab.eval_js("api('state')", await_promise=True)
        tab.eval_js("render()")
        tab.drain_events(1.5)

        def shot(name, js="", wait=0.9):
            if js:
                tab.eval_js(js)
            tab.drain_events(wait)
            (out / (name + ".png")).write_bytes(
                base64.b64decode(tab.screenshot_png_b64()))
            print("  ▸", out / (name + ".png"))

        def say(label, js):
            v = tab.eval_js(js)
            print("    %-34s %s" % (label, v))
            return v

        # ── 1. the purchase form, in شکسته mode ─────────────────────────
        cid = tab.eval_js("S.data.customers[0].id")
        shot("01-buy-form",
             "S.view='cust';render();txnSheet('gold_in',%d,null,'scrap')" % cid,
             1.3)
        has_two = say("دو خانهٔ عیار هست؟",
                      "!!(document.getElementById('t_pr') && "
                      "document.getElementById('t_p'))")
        if not has_two:
            bad.append("the two عیار boxes did not render")

        # Type it exactly as he described it.
        tab.eval_js(
            "['t_w:10','t_pr:750','t_p:740'].forEach(function(s){"
            "  var q=s.split(':'), el=document.getElementById(q[0]);"
            "  el.value=q[1];"
            "  el.dispatchEvent(new Event('input',{bubbles:true}));});")
        tab.drain_events(0.7)
        shot("02-valve-line")
        valve = say("جملهٔ سوپاپ",
                    "(document.getElementById('t_valve')||{}).textContent")
        if "۹٫۸۶۷" not in (valve or ""):
            bad.append("valve line did not show 9.867: %r" % valve)

        # ── 2. save it, and look at the pot ─────────────────────────────
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(2.2)
        shot("03-melt-tab", "S.view='melt';render()", 1.2)
        say("وزن بوته", "potTotals(S.data).weight")
        say("خرج بوته", "potTotals(S.data).cost")

        # ── 3. the melt form ────────────────────────────────────────────
        shot("04-melt-sheet", "meltSheet()", 1.2)
        tab.eval_js(
            "['ml_ow:9.95','ml_op:747'].forEach(function(s){"
            "  var q=s.split(':'), el=document.getElementById(q[0]);"
            "  el.value=q[1];"
            "  el.dispatchEvent(new Event('input',{bubbles:true}));});")
        tab.drain_events(0.7)
        shot("05-melt-verdict")
        verdict = say("جعبهٔ حساب",
                      "(document.getElementById('ml_calc')||{}).textContent")
        if "۰٫۰۴۴" not in (verdict or ""):
            bad.append("live melt verdict did not show 0.044: %r" % verdict)

        # ── 3b. the bug he reported ─────────────────────────────────────
        # «مشخص کن چه چیزی توی کوره رفت» on a form with a weight visibly in
        # every box. A Persian keyboard types ۱۰, and the reader here used to
        # strip anything outside [0-9] — so the whole picker read as empty and
        # the live verdict went blank at the same time. Typed the way the
        # keyboard types it, not the way a test would.
        tab.eval_js(
            "var b=document.querySelector('.ml-in');"
            "b.value='۱۰';b.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.6)
        fa_lines = say("خط‌های خوانده‌شده با رقم فارسی",
                       "(function(){var n=0,e=document.querySelectorAll('.ml-in');"
                       "for(var i=0;i<e.length;i++) if(meltTaken(e[i])) n++;"
                       "return n;})()")
        if not fa_lines:
            bad.append("Persian digits in a melt weight box still read as zero")
        fa_verdict = say("و حسابش",
                         "(document.getElementById('ml_calc')||{}).textContent")
        if "۰٫۰۴۴" not in (fa_verdict or ""):
            bad.append("verdict blank after Persian digits: %r" % fa_verdict)
        shot("05b-persian-digits")

        # ── 4. save the melt, read the tab and the detail ───────────────
        tab.eval_js("document.querySelector('[data-act=save-melt]').click()")
        tab.drain_events(2.4)
        shot("06-after-melt", "S.view='melt';render()", 1.2)
        prof = say("سود ذوبِ ثبت‌شده", "S.data.melts[0].profit")
        if abs(float(prof or 0) - 0.044) > 0.0005:
            bad.append("stored profit is %r, not 0.044" % prof)

        shot("07-melt-detail", "meltDetail(S.data.melts[0].id)", 1.2)
        shot("08-stock-tab", "closeSheet();S.view='stock';render()", 1.2)

        # ── 5. a coin goes in the crucible ──────────────────────────────
        # «هر چیزی که توی موجودی‌هام هست را ممکن است یک روزی بخواهم ذوب کنم.»
        tab.eval_js("api('item',{name:'ربع ۸۶',cls:'coin',weight:2.032,"
                    "purity:900,count:5,unit_price:90000000})",
                    await_promise=True)
        tab.eval_js("api('state')", await_promise=True)
        tab.eval_js("S.view='melt';render()")
        tab.drain_events(1.0)
        shot("09-melt-with-coin", "meltSheet()", 1.3)
        coin_row = say("سکه توی فهرست هست؟",
                       "(function(){var r=document.querySelectorAll('#ml_list "
                       ".ml-row');for(var i=0;i<r.length;i++)"
                       "if(r[i].textContent.indexOf('ربع')>=0) return "
                       "r[i].textContent.replace(/\\s+/g,' ').trim();"
                       "return '';})()")
        if "دانه" not in (coin_row or ""):
            bad.append("the coin is not offered by دانه: %r" % coin_row)

        # ── 6. the search box ───────────────────────────────────────────
        tab.eval_js("var q=document.getElementById('ml_q');q.value='ربع';"
                    "q.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.6)
        shot("10-melt-search")
        visible = say("چند ردیف بعد از جستجو",
                      "(function(){var r=document.querySelectorAll('#ml_list "
                      ".ml-row'),n=0;for(var i=0;i<r.length;i++)"
                      "if(r[i].style.display!=='none') n++; return n;})()")
        if int(visible or 0) != 1:
            bad.append("search should leave exactly the coin, left %r" % visible)
        # …and the box you already filled must survive being filtered away.
        tab.eval_js("var q=document.getElementById('ml_q');q.value='هیچ‌چیز';"
                    "q.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.5)
        tab.eval_js("var q=document.getElementById('ml_q');q.value='';"
                    "q.dispatchEvent(new Event('input',{bubbles:true}));")
        tab.drain_events(0.5)

        # ── 7. two coins in, and a ذوبکاری fee off the bar ──────────────
        tab.eval_js(
            "(function(){var r=document.querySelectorAll('#ml_list .ml-row');"
            "for(var i=0;i<r.length;i++) if(r[i].textContent.indexOf('ربع')>=0){"
            "  var b=r[i].querySelector('.ml-in'); b.value='۲';"
            "  b.dispatchEvent(new Event('input',{bubbles:true})); }})();"
            "['ml_ow:4','ml_op:900','ml_fee:0.15'].forEach(function(s){"
            "  var q=s.split(':'), el=document.getElementById(q[0]);"
            "  el.value=q[1];"
            "  el.dispatchEvent(new Event('input',{bubbles:true}));});")
        tab.drain_events(0.8)
        shot("11-coin-and-fee")
        feecalc = say("حساب با کارمزد",
                      "(document.getElementById('ml_calc')||{}).textContent")
        if "می‌رود توی موجودی" not in (feecalc or ""):
            bad.append("the fee line never appeared: %r" % feecalc)

        tab.eval_js("document.querySelector('[data-act=save-melt]').click()")
        tab.drain_events(2.4)
        tab.eval_js("S.view='melt';render()")
        tab.drain_events(1.0)
        net = say("وزنی که به موجودی رسید", "S.data.melts[0].net_weight")
        if abs(float(net or 0) - 3.85) > 0.0005:
            bad.append("net weight after the fee is %r, not 3.85" % net)
        left = say("سکه‌های باقی‌مانده",
                   "(S.data.items.filter(function(i){return i.cls==='coin';})"
                   "[0]||{}).count")
        if abs(float(left or 0) - 3) > 0.0005:
            bad.append("coin count after melting two is %r, not 3" % left)
        shot("12-coin-melt-detail", "meltDetail(S.data.melts[0].id)", 1.2)
        shot("13-stock-after", "closeSheet();S.view='stock';render()", 1.3)
        pot_name = say("اسم پوشهٔ شکسته",
                       "(S.data.items.filter(function(i){"
                       "return i.cls==='scrap';})[0]||{}).name")
        if pot_name == "قوطی ذوب":
            bad.append("the shelf is still called «قوطی ذوب»")

        errs = tab.console_errors() if hasattr(tab, "console_errors") else []
        if errs:
            bad.append("console errors: %r" % (errs[:5],))

    print()
    if bad:
        print("✗ " + "\n✗ ".join(bad))
        return 1
    print("✓ ذوب از خرید تا سود، سر جایش")
    return 0


if __name__ == "__main__":
    sys.exit(main())
