#!/usr/bin/env python3
"""The five screens the landing page shows inside its phone — from the REAL app.

The sales page used to draw its own little cards inside the phone frame. They
were honest about the SHAPE of «عیار» and about nothing else: a fake screen
ages the moment the real one changes, and a jeweller who installs the app and
finds a different program is a jeweller who was mis-sold.

So the frame holds photographs now, and this is what takes them: a throwaway
server, a throwaway shop filled by the test-only _gold_demo_fixture, and one shot per
screen at the exact aspect the frame reserves for it.

  python3 scripts/shot-gold-phone-screens.py            # writes the assets
  python3 scripts/shot-gold-phone-screens.py --preview  # /tmp only, no writes

Needs a real chromium, so run it OUTSIDE the tool sandbox.
"""
import base64
import io
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from PIL import Image                              # noqa: E402
from _cdp_driver import HeadlessChromium           # noqa: E402
from _test_server_harness import IsolatedServer    # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

# The frame's inner area, in the landing page's own numbers: a 300×620 screen
# with a 30px status strip drawn in HTML above the photograph. Capture at the
# ratio the photograph will actually be shown at, or the phone looks squashed
# in a way nobody can name.
SHOT_W, SHOT_H = 390, 768
# Twice that is what a phone's screen really has. Written out at 600px wide,
# which is 2× the ~300px box it is displayed in.
OUT_W = 600

SCREENS = [
    ("home",  "خانه",    "S.view='home';render()"),
    ("cust",  "مشتری‌ها", "S.view='cust';render()"),
    ("bank",  "بانک",    "S.view='bank';render()"),
    ("ai",    "عیار AI", "S.view='ai';render()"),
    ("bal",   "بیلان",   "S.view='bal';render()"),
]

OUT_DIR = pathlib.Path("/opt/mohsen-app/public/icons")
TMP = pathlib.Path("/tmp/gold-phone-screens")


def main():
    preview = "--preview" in sys.argv
    TMP.mkdir(parents=True, exist_ok=True)
    written = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.5)
        seed_tab(srv, tab)
        tab.drain_events(3.0)

        # A phone's pixels, not a phone's CSS pixels: everything below is shot
        # at 2× and written out at 2× of the box it is displayed in.
        tab.send("Emulation.setDeviceMetricsOverride", {
            "width": SHOT_W, "height": SHOT_H,
            "deviceScaleFactor": 2, "mobile": True})
        # The page this lands on is dark; a light-theme screenshot inside it
        # would read as a different program.
        # One thing a real shopkeeper's screen would not have on it: the
        # «install me» card. This browser is not his phone.
        tab.eval_js("localStorage.setItem('goldInstallPromoDismissedAt',"
                    "String(Date.now()));"
                    "setIsland&&setIsland(false);setNavMore&&setNavMore(false);"
                    "window.AYAR_INSTALL&&AYAR_INSTALL.notify();render()")
        tab.drain_events(1.2)

        # Both themes, because the page these land on has both now: after dusk
        # in Tehran it is dark, in the daytime it is light, and a dark
        # photograph on a light page is a slab of somebody else's product.
        for theme, prefix in (("dark", ""), ("light", "day-")):
            tab.eval_js("localStorage.setItem('goldTheme','%s');"
                        "applyTheme('%s',false);render()" % (theme, theme))
            tab.drain_events(1.4)
            for key, label, js in SCREENS:
                tab.eval_js(js)
                tab.eval_js("scrollTo(0,0);"
                            "document.querySelectorAll('.toast,.snack')"
                            ".forEach&&document.querySelectorAll('.toast,.snack')"
                            ".forEach(function(t){t.remove()})")
                tab.drain_events(1.8)
                png = base64.b64decode(tab.screenshot_png_b64())
                (TMP / ("%s%s.png" % (prefix, key))).write_bytes(png)

                im = Image.open(io.BytesIO(png)).convert("RGB")
                im = im.resize((OUT_W, round(OUT_W * SHOT_H / SHOT_W)),
                               Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, "WEBP", quality=80, method=6)
                blob = buf.getvalue()
                name = "ayar-screen-%s%s.webp" % (prefix, key)
                dest = (TMP if preview else OUT_DIR) / name
                dest.write_bytes(blob)
                written.append((label, dest, len(blob)))
                print("  ▸ %-14s %s  %5.1fKB"
                      % (prefix + key, dest, len(blob) / 1024))

        # The numbers the page quotes beside the phone have to be the numbers
        # in the photographs. Printed here so they can be copied across.
        tab.eval_js("localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);S.view='bal';render()")
        tab.drain_events(1.2)
        facts = tab.eval_js(
            "JSON.stringify({gram:(S.data.settings||{}).gram18,"
            "shop:(S.data.settings||{}).shop_name,"
            "text:document.querySelector('#app').innerText.slice(0,1400)})")
        (TMP / "balance.txt").write_text(
            json.loads(facts)["text"], encoding="utf-8")
        print("\n  نرخ گرم:", json.loads(facts)["gram"],
              "— متن بیلان در", TMP / "balance.txt")

    print("\n  %d تصویر" % len(written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
