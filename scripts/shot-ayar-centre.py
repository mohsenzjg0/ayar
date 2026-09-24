#!/usr/bin/env python3
"""Photograph the release centre in both themes, on desktop and on a phone.

The centre is the one screen where a wrong tap moves what customers run, so it
is worth looking at rather than trusting. This serves the real page against a
stubbed control API — a realistic queue with a high-risk update, one already
removed, one with no catalogue entry, and a loose commit — so every state it
can show is on screen at once, without touching the live control plane.

Needs a real chromium, so run it OUTSIDE the tool sandbox:
    python3 scripts/shot-ayar-centre.py [outdir]
"""
import base64
import json
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402

ROOT = pathlib.Path("/opt/mohsen-app")
PAGE = ROOT / "public/ayar-centre.html"

STATE = {
    "revision": 12,
    "published_commit": "901befcff1df05312d3777c2c381ad3c182ab19d",
    "previous_commit": "3089be292a9686f08ba6ca094ea700338b342926",
    "published_at": 1789508856,
    "lanes": {
        "test": {"commit": "1cadad807ed7f743b57607afb84ba830", "port": 3140,
                 "healthy": True, "version": "", "base": "1.7.0", "ahead": 4},
        "stable": {"commit": "901befcff1df05312d3777c2c381ad3c", "port": 3141,
                   "healthy": True, "version": "1.7.0"},
        "previous": {"commit": "3089be292a9686f08ba6ca094ea70033", "port": 3142,
                     "healthy": True, "version": "1.6.0"},
    },
    "next_versions": {"minor": "1.8.0", "patch": "1.7.1", "major": "2.0.0"},
    "awaiting_version": "",
    "awaiting_notes": [],
    "limits": {"notes": 20, "note": 300, "total": 4000},
    "releases": [
        {"version": "1.7.0", "commit": "901befcff1df05312d3777c2c381ad3c",
         "notes": ["ثبت چند واریزی، پرداخت یا حواله در یک فرم",
                   "رفع اشکال نرخ در «اول در فرم ببینمش»"],
         "updates": 6, "at": 1789508856},
        {"version": "1.6.0", "commit": "3089be292a9686f08ba6ca094ea70033",
         "notes": [], "updates": 8, "at": 1789400000},
    ],
    "queue": [
        {"id": "daily_summary", "title": "خلاصهٔ امروز در بالای دفتر",
         "detail": "نمایش تعداد اسناد امروز زیر نام فروشگاه؛ بدون هیچ تغییری "
                   "در ثبت سند یا محاسبات مالی.",
         "area": "دفتر", "risk": "low", "known": True, "removed": False,
         "commits": 1, "last": "a" * 40, "at": 1789000000},
        {"id": "rate_fix", "title": "اصلاح نرخ آینه‌شده در تنظیمات",
         "detail": "نرخ‌هایی که از تنظیمات آینه می‌شدند در خلاصه دوباره "
                   "شمرده می‌شدند.",
         "area": "تنظیمات", "risk": "medium", "known": True, "removed": False,
         "commits": 3, "last": "b" * 40, "at": 1789100000},
        {"id": "account_security", "title": "امنیت حساب با کد ایمیل",
         "detail": "تغییر رمز حالا کد ایمیل می‌خواهد.",
         "area": "حساب", "risk": "high", "known": True, "removed": False,
         "commits": 2, "last": "c" * 40, "at": 1789200000},
        {"id": "half_done", "title": "کار نیمه‌کارهٔ یک ایجنت",
         "detail": "این را حذف کردیم؛ در تاریخچه می‌ماند ولی اثری ندارد.",
         "area": "دفتر", "risk": "medium", "known": True, "removed": True,
         "commits": 4, "last": "d" * 40, "at": 1789300000},
        {"id": "undocumented", "title": "undocumented",
         "detail": "", "area": "عیار", "risk": "medium", "known": False,
         "removed": False, "commits": 1, "last": "e" * 40, "at": 1789400000},
    ],
    "loose": [{"sha": "f0e9d8c", "subject": "tidy up some helpers"}],
    "error": "",
    "awaiting_code": False,
    "awaiting_for": [],
    "outbox": 7,
    "history": [
        {"at": 1789500000, "actor": 9, "action": "publish", "detail": {}},
        {"at": 1789400000, "actor": 0, "action": "test-updated", "detail": {}},
        {"at": 1789300000, "actor": 9, "action": "approval-used", "detail": {}},
        {"at": 1789200000, "actor": 9, "action": "update-removed", "detail": {}},
    ],
}


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/gold/releases"):
            self._json({"ok": True, "csrf": "stub", "state": STATE})
            return
        # Serve the real font, exactly as ayardevelop.com does. Without this the
        # screenshot shows a fallback face and proves nothing about the change
        # it was taken to check.
        if self.path.startswith("/fonts/"):
            font = ROOT / "public" / self.path.lstrip("/")
            if font.is_file():
                raw = font.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "font/woff2")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404); self.end_headers(); return
        body = PAGE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        self.rfile.read(length)
        self._json({"ok": True, "titles": ["x"], "state": STATE})


def main():
    outdir = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/ayar-shots")
    outdir.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/" % server.server_address[1]

    shots = [("desktop-light", 1000, 1500, "light"),
             ("desktop-dark", 1000, 1500, "dark"),
             ("phone-light", 393, 860, "light"),
             ("phone-dark", 393, 860, "dark")]
    with HeadlessChromium() as chrome:
        for name, w, h, theme in shots:
            tab = chrome.new_tab()
            tab.enable_all()
            tab.set_viewport(w, h)
            tab.navigate(url)
            tab.eval_js(
                "document.documentElement.setAttribute('data-theme','%s')" % theme)
            # Two updates ticked and a note typed, so the release-note card
            # and its preview are in the picture too.
            tab.eval_js("new Promise(function(r){setTimeout(r,400)})",
                        await_promise=True)
            tab.eval_js(
                "(function(){var b=document.querySelectorAll('ul.queue input[type=checkbox]:not([disabled])');"
                "for(var i=0;i<2&&i<b.length;i++){b[i].click();}"
                "var t=document.getElementById('notes');"
                "t.value='* ثبت چند واریزی در یک فرم\\n- رفع اشکال نرخ در پیش‌نمایش\\n• «طلب‌های من» در تراز مالی';"
                "t.dispatchEvent(new Event('input'));return 1})()")
            tab.eval_js("document.fonts.ready", await_promise=True)
            tab.eval_js("new Promise(function(r){setTimeout(r,700)})",
                        await_promise=True)
            png = tab.screenshot_png_b64()
            (outdir / ("centre-%s.png" % name)).write_bytes(base64.b64decode(png))
            print("  %s" % (outdir / ("centre-%s.png" % name)))
            # Measure, do not eyeball: a side gutter of at least 16px and no
            # horizontal overflow are the two things a screenshot hides.
            metrics = tab.eval_js(
                "JSON.stringify({sw:document.documentElement.scrollWidth,"
                "cw:document.documentElement.clientWidth,"
                "gut:document.querySelector('.wrap').getBoundingClientRect().left,"
                "font:getComputedStyle(document.body).fontFamily.split(',')[0],"
                "loaded:document.fonts.check('16px Vazirmatn'),"
                "rows:document.querySelectorAll('ul.queue li').length,"
                "loose:!!document.querySelector('#loose .msg')})")
            data = json.loads(metrics["result"]["value"]
                              if isinstance(metrics, dict) and "result" in metrics
                              else metrics)
            overflow = data["sw"] > data["cw"]
            print("     rows=%d gutter=%.0fpx overflow=%s font=%s loaded=%s"
                  % (data["rows"], data["gut"],
                     "YES ← BAD" if overflow else "no",
                     data["font"], data["loaded"]))
            tab.close()
    server.shutdown()


if __name__ == "__main__":
    main()
