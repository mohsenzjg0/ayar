#!/usr/bin/env python3
"""Photograph «عیار» screen by screen, so a change can be LOOKED at.

The two test suites answer «is it right». Neither answers «does it read» —
a card whose numbers are correct and whose sentence is backwards passes every
assertion in this repo. So this drives the real app on a phone-sized viewport,
exercises each screen the way a person would, and writes a PNG per stop.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-shop.py [outdir]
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
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gold-shots")
    out.mkdir(parents=True, exist_ok=True)
    shots = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)         # iPhone-shaped interaction shots first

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

        def shot(name, js="", wait=0.8):
            if js:
                tab.eval_js(js)
            tab.drain_events(wait)
            png = base64.b64decode(tab.screenshot_png_b64())
            path = out / (name + ".png")
            path.write_bytes(png)
            shots.append(str(path))
            print("  ▸", path)

        # ── the two functional glass layers, at real phone height ───────
        shot("00-phone-home", "S.view='home';render()")
        shot("00-phone-island", "setIsland(true)", 1.0)
        shot("00-phone-more", "setIsland(false);setNavMore(true)", 1.0)
        shot("00-phone-light",
             "setNavMore(false);localStorage.setItem('goldTheme','light');"
             "applyTheme('light',false);render()", 1.0)

        # The rest are tall audit frames: a whole card can be inspected in one
        # image without changing the CSS viewport width used on a phone.
        tab.eval_js("localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);setIsland(false);setNavMore(false)")
        tab.set_viewport(390, 1500)
        tab.drain_events(0.5)

        # ── the screens themselves ──────────────────────────────────────
        shot("01-home", "S.view='home';render();S.data && 0")
        shot("02-customers", "S.view='cust';render()")
        shot("03-banks", "S.view='bank';render()")
        shot("04-flow", "S.view='flow';render()")
        shot("05-stock", "S.view='stock';render()")
        shot("06-balance", "S.view='bal';render()")

        # A customer card, with the تخفیف button on it.
        cid = tab.eval_js(
            "(S.data.customers.filter(function(c){return Math.abs(c.money)>1"
            "||Math.abs(c.gold)>0.001})[0]||S.data.customers[0]).id")
        shot("07-customer-card", "S.view='cust';render();openCustomer(%d)" % cid,
             1.4)
        shot("08-discount-form", "discountSheet(%d)" % cid, 1.0)

        # The discount actually written, then the برایند it produces.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        tab.eval_js("discountSheet(%d)" % cid)
        tab.drain_events(0.9)
        tab.eval_js("document.querySelector('[data-act=save-discount]').click()")
        tab.drain_events(2.2)
        shot("09-discount-result", "closeSheet();S.view='flow';render()", 1.2)
        shot("10-discount-log", "discountLog()", 1.4)

        # A bank's own statement, and a folder's.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        bid = tab.eval_js("S.data.banks[1].id")
        shot("11-bank-statement", "S.view='bank';render();bankOpen(%d)" % bid, 1.5)
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        kid = tab.eval_js(
            "S.data.cats.filter(function(c){return c.side==='income'"
            "&& c.count>0})[0].id")
        shot("12-income-folder", "S.view='flow';render();catOpen(%d)" % kid, 1.5)

        # The archive, with its date range.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        shot("13-archive", "S.view='home';render();logSheet()", 1.6)
        shot("14-archive-ranged",
             "document.querySelector('[data-act=range][data-mode=\"7\"]').click()",
             1.6)

        # خروج جنس with its two سود boxes, filled in.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        tab.eval_js("S.view='home';render();txnSheet('gold_out',%d)" % cid)
        tab.drain_events(1.0)
        tab.eval_js(
            "(function(){var w=document.getElementById('t_w');w.value='10';"
            "w.dispatchEvent(new Event('input',{bubbles:true}));"
            "var p=document.getElementById('t_prof');p.value='3';"
            "p.dispatchEvent(new Event('input',{bubbles:true}));"
            "var a=document.getElementById('t_profamt');a.value='1000000';"
            "a.dispatchEvent(new Event('input',{bubbles:true}));})()")
        shot("15-goldout-profit", "", 1.0)

        # The آبشده form: no name box, a note instead.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        shot("16-melted-item", "S.view='stock';render();itemSheet(null,'melted')",
             1.0)

        # The other deferred registration forms: wait for their real fields,
        # not the skeleton, so a visual review catches a half-hydrated card.
        shot("16a-bank-form", "closeSheet();S.view='bank';render();bankSheet()", 1.0)
        shot("16b-transfer-form", "closeSheet();transferSheet()", 1.0)
        shot("16c-investment-form", "closeSheet();investmentSheet()", 1.0)

        # A «پولی» buy, to see the three-way arithmetic on screen.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        tab.eval_js("S.view='home';render();txnSheet('buy',%d,null,'gold')" % cid)
        tab.drain_events(1.0)
        tab.eval_js(
            "(function(){var a=document.getElementById('t_amt');a.focus();"
            "a.value='100000000';"
            "a.dispatchEvent(new Event('input',{bubbles:true}));})()")
        shot("17-tri-amount-to-weight", "", 1.0)

        # The same responsive shell on larger Apple-shaped canvases. The
        # content deliberately stays readable rather than stretching cards to
        # desktop-wide lines, while the functional glass remains centred.
        tab.eval_js("closeSheet();localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);setIsland(false);setNavMore(false);"
                    "S.view='home';render()")
        tab.set_viewport(820, 1180)
        shot("18-tablet-home", "", 0.9)
        tab.set_viewport(1280, 900)
        shot("19-desktop-home", "", 0.9)
        shot("20-desktop-island", "setIsland(true)", 0.9)
        shot("21-desktop-more", "setIsland(false);setNavMore(true)", 0.9)

        errs = tab.eval_js(
            "(window.__consoleErrors||[]).length") if tab.eval_js(
            "typeof window.__consoleErrors") == "object" else 0
        print("\n  %d shots → %s" % (len(shots), out))
        return 0


if __name__ == "__main__":
    sys.exit(main())
