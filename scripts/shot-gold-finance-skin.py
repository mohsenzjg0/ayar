#!/usr/bin/env python3
"""Photograph the «عیار» re-skin, and the money app's dock beside it.

One question this cannot answer with an assertion: does عیار now READ as the
same system as مالی. So it drives both apps on a phone-sized viewport and
writes the frames that have to be compared by eye — the home screen with its
four options, every other tab (where those options must be GONE), the shelf
and the selected capsule in both apps, in both skins.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-finance-skin.py [outdir]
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
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/skin-shots")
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

        def shot(name, js="", wait=0.9):
            if js:
                tab.eval_js(js)
            tab.drain_events(wait)
            path = out / (name + ".png")
            path.write_bytes(base64.b64decode(tab.screenshot_png_b64()))
            print("  ▸", path)

        # ══ عیار ═══════════════════════════════════════════════════════
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.4)
        seed_tab(srv, tab)
        tab.drain_events(2.2)

        shot("gold-01-home", "S.view='home';render()")
        # The four options must NOT follow you off the home screen.
        shot("gold-02-stock-no-options", "S.view='stock';render()")
        shot("gold-03-tools-no-dupes", "S.view='tools';render()")
        shot("gold-04-shelf", "S.view='home';render();setNavMore(true)", 1.1)
        shot("gold-05-shelf-picked",
             "setNavMore(false);S.view='bal';render();setNavMore(true)", 1.1)
        shot("gold-06-settings-sheet",
             "setNavMore(false);S.view='home';render();settingsSheet()", 1.2)
        shot("gold-07-fx-sheet", "closeSheet();fxSheet()", 1.2)
        shot("gold-08-hidden",
             "closeSheet();document.getElementById('privBtn').click()", 1.2)
        shot("gold-09-light",
             "document.getElementById('privBtn').click();"
             "localStorage.setItem('goldTheme','light');"
             "applyTheme('light',false);render()", 1.2)
        shot("gold-10-light-shelf", "setNavMore(true)", 1.1)
        tab.eval_js("setNavMore(false);localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);render()")

        # ══ مالی ═══════════════════════════════════════════════════════
        tab.navigate(srv.base_url + "/apps/finance/")
        tab.drain_events(3.2)
        shot("fin-01-home")
        shot("fin-02-shelf",
             "document.getElementById('fin-dock-more').click()", 1.1)
        # The whole point: pick a specialist and the fifth slot wears IT.
        shot("fin-03-picked-reports",
             "document.querySelector('#fin-dock-shelf [data-fin-go=reports]').click()",
             1.4)
        shot("fin-04-picked-debts",
             "document.getElementById('fin-dock-more').click();"
             "document.querySelector('#fin-dock-shelf [data-fin-go=debts]').click()",
             1.4)
        shot("fin-05-back-home",
             "document.querySelector('#fin-dock [data-fin-go=home]').click()", 1.2)
        shot("fin-06-light", "toggleTheme()", 1.2)

    print("\nwrote to", out)


if __name__ == "__main__":
    main()
