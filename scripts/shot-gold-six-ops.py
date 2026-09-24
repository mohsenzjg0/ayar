#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عکسِ شش عمل — the screens the 2026-09-05 restructuring changed.

The suites answer «is it right». This answers «does it read»: the eight
houses on a customer's card, a خرید that will not be written without a piece,
the same form as a «خرید پولی» with the piece question gone, تخفیف and the
اجرت unit on a sale, نقره with a toman اجرت, and مرجوعی wearing its own name.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-six-ops.py [outdir]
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
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else "/tmp/gold-sixops-shots")
    out.mkdir(parents=True, exist_ok=True)
    shots = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 900)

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
        tab.drain_events(2.2)

        def shot(name, js="", wait=0.9):
            if js:
                tab.eval_js(js)
            tab.drain_events(wait)
            png = base64.b64decode(tab.screenshot_png_b64())
            path = out / (name + ".png")
            path.write_bytes(png)
            shots.append(str(path))
            print("  ▸", path)

        cid = tab.eval_js("S.data.customers[0].id")
        piece = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return i.cls==='gold' && !i.archived;})[0]||{}).id")
        silver = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return i.cls==='silver' && !i.archived;})[0]||{}).id")

        shot("01-home-eight-houses", "S.view='home';render()")
        tab.set_viewport(390, 1500)
        tab.drain_events(0.4)
        shot("02-customer-eight-houses",
             "closeSheet();openCustomer(%d)" % cid, 1.4)

        # خرید: the piece is compulsory, and it can be named right here.
        shot("03-buy-needs-a-piece",
             "closeSheet();txnSheet('buy',%d,null,'item',{cash:false})" % cid,
             1.4)
        shot("04-buy-new-piece",
             "gsSet('t_item','new');"
             "document.getElementById('t_item')"
             ".dispatchEvent(new Event('input',{bubbles:true}))")

        # خرید پولی: same form, no piece, and it says so.
        shot("05-buy-cash",
             "closeSheet();txnSheet('buy',%d,null,'item',{cash:true})" % cid,
             1.4)

        # فروش: اجرت با واحد، تخفیف، و مظنه در پیش‌نمایش.
        tab.eval_js("closeSheet();txnSheet('sell',%d,null,'item',{cash:false})"
                    % cid)
        tab.drain_events(1.4)
        tab.eval_js("gsSet('t_item','%d');"
                    "document.getElementById('t_item')"
                    ".dispatchEvent(new Event('input',{bubbles:true}))" % piece)
        tab.eval_js("var w=document.getElementById('t_w');w.value='10';"
                    "w.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var d=document.getElementById('t_dpct');d.value='1';"
                    "d.dispatchEvent(new Event('input',{bubbles:true}))")
        shot("06-sell-discount-and-mesghal", "", 1.0)

        # نقره با اجرت تومانی.
        tab.eval_js("closeSheet();txnSheet('sell',%d,null,'silver',{cash:false})"
                    % cid)
        tab.drain_events(1.4)
        tab.eval_js("gsSet('t_item','%d');"
                    "gsSet('t_wagekind','fixed');"
                    "var w=document.getElementById('t_w');w.value='2';"
                    "w.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var g=document.getElementById('t_wage');g.value='1500';"
                    "g.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var r=document.getElementById('t_r');r.value='500';"
                    "r.dispatchEvent(new Event('input',{bubbles:true}))"
                    % silver)
        shot("07-silver-toman-wage", "", 1.0)

        # مرجوعی.
        shot("08-return",
             "closeSheet();txnSheet('gold_out',%d,null,'gold',"
             "{cash:false,mode:'return'})" % cid, 1.4)

        # دریافت پول: حساب اجباری.
        shot("09-money-in-bank-required",
             "closeSheet();txnSheet('money_in',%d,null,'',{})" % cid, 1.4)

        # موجودی: فهرست قیمت روی هر جنس، و لیستِ قفسه.
        shot("10-item-price-card",
             "closeSheet();itemSheet(itemById(%d))" % piece, 1.4)
        shot("11-stock-list", "closeSheet();S.view='stock';render()", 1.2)

    print("\n%d shots → %s" % (len(shots), out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
