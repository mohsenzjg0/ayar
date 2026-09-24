#!/usr/bin/env python3
"""Photograph every surface that can install «عیار», at phone width.

Four pictures, because the install path is four places and the bug was that
three of them were empty:

    01-home-card        خانه, first visit — the promo card
    02-settings-row     تنظیمات, AFTER the card has been dismissed
    03-landing          the sales page, where a shopkeeper who has no app yet
                        actually stands
    04-login            the door, where a shopkeeper who DELETED the app stands

    python3 scripts/shot-pwa-install.py [outdir]
"""

import base64
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

ANDROID_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/150.0.0.0 Mobile Safari/537.36")


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else tempfile.mkdtemp(prefix="pwa-install-shots-"))
    out.mkdir(parents=True, exist_ok=True)

    def shot(tab, name):
        png = tab.screenshot_png_b64()
        path = out / (name + ".png")
        path.write_bytes(base64.b64decode(png))
        print(path)

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Emulation.setUserAgentOverride",
                 {"userAgent": ANDROID_UA, "platform": "Android"})
        tab.set_viewport(412, 915)
        tab.navigate(srv.base_url + "/login")
        tab.drain_events(1.0)
        tab.eval_js("""
          fetch('/api/gold/auth/signup',{method:'POST',
            headers:{'Content-Type':'application/json'},
            body:JSON.stringify({username:'shotins',password:'hunter22222',
              display:'طلای نمونه',email:'shot@test.example',
              phone:'09120000077'})}).then(r=>r.json())""",
            await_promise=True)

        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(3.4)
        time.sleep(1.2)
        shot(tab, "01-home-card")

        # the × — and then the place that must still offer it
        tab.eval_js("(function(){var b=document.querySelector("
                    "'[data-act=\"install-dismiss\"]');if(b)b.click();})()")
        time.sleep(0.8)
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(3.2)
        tab.eval_js("settingsSheet()")
        time.sleep(3.0)
        shot(tab, "02-settings-row")

        tab.send("Network.clearBrowserCookies")
        tab.navigate(srv.base_url + "/landing")
        tab.drain_events(3.0)
        time.sleep(1.2)
        shot(tab, "03-landing")

        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(2.6)
        time.sleep(1.0)
        shot(tab, "04-login")

        errs = [m for t, m in tab.console_messages if t == "error"]
        print("console errors:", errs[:4] if errs else "none")


if __name__ == "__main__":
    main()
