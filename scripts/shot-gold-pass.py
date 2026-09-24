#!/usr/bin/env python3
"""Photograph the screens this pass changed, in the order Mohsen described them.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-pass.py [outdir]
"""
import base64
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else os.environ.get("TMPDIR", "/tmp") + "/gold-pass")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)              # a phone, not a tall canvas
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
        tab.drain_events(2.5)

        def shot(name, js="", wait=0.9):
            if js:
                tab.eval_js(js)
            tab.drain_events(wait)
            (out / (name + ".png")).write_bytes(
                base64.b64decode(tab.screenshot_png_b64()))
            print("  ▸", out / (name + ".png"))

        cid = tab.eval_js(
            "(S.data.customers.filter(function(c){return Math.abs(c.money)>1"
            "})[0]||S.data.customers[0]).id")

        # 1 — the customer card, and what it looks like BEFORE the rows land.
        tab.eval_js("S.view='cust';render()")
        tab.drain_events(0.9)
        shot("01-customers")
        # The optimistic paint is over in a few milliseconds, so the card is
        # frozen there deliberately: the statement request is held open, which
        # is exactly what a slow phone does to it anyway.
        tab.eval_js("window.__realFetch = window.fetch;"
                    "window.fetch = function(u){"
                    "  if(String(u).indexOf('statement')>=0)"
                    "    return new Promise(function(){});"
                    "  return window.__realFetch.apply(window, arguments); };")
        tab.drain_events(0.3)
        shot("02-card-first-frame", "openCustomer(%d)" % cid, 0.5)
        tab.eval_js("window.fetch = window.__realFetch")
        tab.drain_events(0.3)
        shot("03-card-loaded", "closeSheet();setTimeout(function(){"
             "openCustomer(%d);},600)" % cid, 2.2)

        # 2 — the statement rows: two lines on the right, exact balances left.
        shot("04-statement-rows",
             "document.getElementById('sheetbody').scrollTop = 900")

        # 3 — selection mode, entered from a SCROLLED list.
        shot("05-picking",
             "document.querySelector('[data-act=pick-mode]').click()", 1.4)
        shot("06-picked",
             "var b=document.querySelectorAll('.pk');"
             "if(b[0])b[0].click(); if(b[1])b[1].click();", 0.9)

        # 4 — the print form, with «نقل از قبل» on it.
        shot("07-print-form",
             "document.querySelector('.pickbar [data-act=print-sheet]').click()",
             1.4)
        shot("08-print-carry",
             "document.getElementById('sheetbody').scrollTop = 620", 0.8)

        # 5 — the customer form: a sign chosen in words, and coins.
        tab.eval_js("closeSheet();pickReset()")
        tab.drain_events(0.9)
        shot("09-customer-form", "custSheet(null)", 1.2)
        shot("10-customer-form-side",
             "document.getElementById('sheetbody').scrollTop = 400", 0.8)

        # 6 — موجودی and one item's whole history.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)
        shot("11-stock", "S.view='stock';render()", 1.1)
        # An item that has actually been TRADED — a history screen photographed
        # on a pile nobody ever touched shows nothing worth looking at.
        hid = tab.eval_js(
            "(function(){var n={};S.data.txns.forEach(function(t){"
            "  if(t.item_id) n[t.item_id]=(n[t.item_id]||0)+1; });"
            "  var best=0,bn=-1;S.data.items.forEach(function(i){"
            "    if((n[i.id]||0)>bn){bn=n[i.id]||0;best=i.id;} });"
            "  return best;})()")
        shot("12-item-history", "itemHistory(%d)" % hid, 1.8)
        shot("13-item-picker", "closeSheet();setTimeout(itemPicker,600)", 2.0)

        # 7 — the sheet's own top edge, with the ✕ that has to be reachable.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)
        shot("14-sheet-top",
             "S.view='home';render();"
             "document.querySelector('[data-kind=sell]').click()", 1.3)

    print("\n%d shots in %s" % (len(list(out.glob('*.png'))), out))


main()
