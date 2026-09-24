#!/usr/bin/env python3
"""Photograph the three mobile fixes in a real browser.

Produces an expanded live capsule and a customer statement with several rows
selected. The latter proves the arithmetic stays on the screen (not in the
PDF) and occupies the real bottom edge of the presented card.

Run: python3 scripts/shot-gold-mobile-fixes.py [outdir]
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
                       else "/tmp/gold-mobile-fixes")
    out.mkdir(parents=True, exist_ok=True)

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
        tab.drain_events(2.2)
        tab.eval_js("applyTheme('light',false);setIsland(true)")
        tab.eval_js("new Promise(function(ok){setTimeout(ok,450);})",
                    await_promise=True)
        island_size = tab.eval_js(
            "(function(){var r=document.getElementById('liveIsland')"
            ".getBoundingClientRect();return Math.round(r.width)+'x'+"
            "Math.round(r.height);})()")
        dock_gap = tab.eval_js(
            "Math.round(innerHeight-document.getElementById('nav')"
            ".getBoundingClientRect().bottom)")
        island_path = out / "01-fast-island.png"
        island_path.write_bytes(base64.b64decode(tab.screenshot_png_b64()))

        cid = tab.eval_js(
            "(S.data.customers.slice().sort(function(a,b){return "
            "(b.txn_count||0)-(a.txn_count||0);})[0]||{}).id")
        tab.eval_js("setIsland(false);S.view='cust';render();openCustomer(%d)"
                    % cid)
        tab.drain_events(1.5)
        tab.eval_js("document.querySelector('[data-act=pick-mode]').click();"
                    "var b=document.querySelectorAll('.pk');"
                    "for(var i=0;i<Math.min(3,b.length);i++)b[i].click();"
                    "var r=document.querySelector('#custrows .row.stmt');"
                    "if(r)document.getElementById('sheetbody').scrollTop="
                    "Math.max(0,r.offsetTop-150)")
        tab.drain_events(0.5)
        sums_path = out / "02-live-selection-sums.png"
        sums_path.write_bytes(base64.b64decode(tab.screenshot_png_b64()))

        footer_gap = tab.eval_js(
            "Math.round(Math.abs(document.getElementById('pickfooter')"
            ".getBoundingClientRect().bottom-document.getElementById("
            "'sheetpanel').getBoundingClientRect().bottom))")
        selected = tab.eval_js("pickTotals().count")

    print("  ▸", island_path)
    print("  ▸", sums_path)
    print("  island=%s, dock gap=%spx, selection footer gap=%spx, selected=%s"
          % (island_size, dock_gap, footer_gap, selected))
    if island_size != "358x214" or dock_gap or footer_gap or not selected:
        return 1
    print("✓ mobile geometry and live selection summary photographed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
