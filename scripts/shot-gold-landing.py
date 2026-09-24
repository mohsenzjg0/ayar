#!/usr/bin/env python3
"""Photograph the «عیار» landing page, section by section, on both shapes.

The two test suites answer «does it route» and «does it run». Neither answers
«does it LOOK like something a jeweller would trust with his books» — and that
is the only question a sales page is actually judged on. So this drives the
real page on a phone and on a laptop, scrolls to each stop, and writes a PNG.

The Host header is the whole mechanism that makes the root serve this page, so
the harness is started with GOLD_HOSTS pointing at its own hostname — chromium
cannot set a Host header, and without this it would photograph the main site.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-landing.py [outdir]
"""
import base64
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

# Every stop worth looking at, as the id it scrolls to (None = the top).
STOPS = [
    ("hero", None),
    ("markets", "markets"),
    ("books", "why"),
    ("workflow", "workflow"),
    ("balance", "balance"),
    ("features", "features"),
    ("sections", "sections"),
    ("deep", "deep"),
    ("trust", "trust"),
    ("faq", "faq"),
    ("final", "start"),
]


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else "/tmp/gold-landing-shots")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()

        def run(label, w, h):
            tab.set_viewport(w, h)
            tab.navigate(srv.base_url + "/")
            tab.drain_events(2.2)
            for name, anchor in STOPS:
                if anchor is None:
                    tab.eval_js("scrollTo(0,0)")
                else:
                    tab.eval_js(
                        "(function(){var e=document.getElementById('%s');"
                        "scrollTo(0,e.offsetTop-40)})()" % anchor)
                tab.drain_events(1.6)
                png = base64.b64decode(tab.screenshot_png_b64())
                path = out / ("%s-%s.png" % (label, name))
                path.write_bytes(png)
                print("  ▸", path)

        run("desktop", 1440, 900)
        run("phone", 390, 844)

        errs = tab.eval_js("JSON.stringify(window.__errs||[])") or "[]"
        print("\n  خطاهای جاوااسکریپت:", errs)

    print("\n  %d تصویر در %s" % (len(list(out.glob('*.png'))), out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
