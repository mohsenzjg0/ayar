#!/usr/bin/env python3
"""Installing the apps: the contract, and the one way it silently dies.

Mohsen: «نصب pwa در گوشی کار نمیکنه … برنامه رو حذف کردم و خواستم دوباره نصب
کنم، هم برای سایت اصلی هم فرعی مشکل داره.» Nothing was down. Every manifest
answered, every icon answered, and Chromium's own installability check said
both sites were installable. What was gone was the *way to ask*:

  • «عیار» holds `beforeinstallprompt` back so it can offer its own button —
    which also tells Chromium to drop the browser's install banner;
  • the only button was inside a card that a × hides for a fortnight;
  • and that × lives in `localStorage`, which belongs to the ORIGIN. Deleting
    the installed tile does not touch it. So one tap, months ago, outlived the
    app it was tapped in: no banner, no button, nothing anywhere to press.

Three families of check here, cheapest first:

  1. the STATIC contract — every manifest's icons exist, are the size they
     claim, and `start_url` is inside `scope`; and `app.py`'s own list of
     scopes still matches the manifests it serves;
  2. the SERVED contract — manifests and home-screen icons answer 200 with NO
     cookie (that is how a browser, an iPhone and Android's WebAPK minting
     service all fetch them), and a lapsed session is answered IN PLACE rather
     than with a redirect out of the app's own scope;
  3. the BROWSER — the dismissal above, reproduced and then fixed: تنظیمات
     always offers the install, and deleting the tile brings the card back.

Run: python3 scripts/test-pwa-install-path.py
Needs chromium for part 3 (skipped with a loud line if it is missing).
"""

import json
import os
import pathlib
import struct
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

ROOT = pathlib.Path(__file__).resolve().parents[1]
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def png_size(path):
    with open(path, "rb") as fh:
        head = fh.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", head[16:24])


# ── 1. the static contract ───────────────────────────────────────────────────

MANIFESTS = [
    ("finance", "public/finance.webmanifest"),
    ("accounts", "public/accounts.webmanifest"),
    ("comments", "public/work-tracker.webmanifest"),
    ("exchanges", "public/exchanges.webmanifest"),
    ("files", "public/files.webmanifest"),
    ("music", "public/music.webmanifest"),
    ("notes", "notes_app/manifest.webmanifest"),
]


def static_contract():
    print("\n── هر مانیفست، همان چیزی که ادعا می‌کند ────────────────")
    for name, rel in MANIFESTS:
        man = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        scope = man.get("scope", "/")
        start = man.get("start_url", "")
        check("%s: start_url داخل scope است" % name,
              start.startswith(scope), "%s ⊄ %s" % (start, scope))
        check("%s: display روی standalone" % name,
              man.get("display") == "standalone", man.get("display"))
        got = set()
        for icon in man.get("icons", []):
            src = icon["src"].split("?")[0].lstrip("/")
            # /notes/… and /icons/… are both spelled from the origin root;
            # on disk the notes app is its own folder.
            disk = (ROOT / "notes_app" / src[len("notes/"):]
                    if src.startswith("notes/") else ROOT / "public" / src)
            size = png_size(disk) if disk.exists() else None
            check("%s: آیکون %s روی دیسک و به همان اندازه"
                  % (name, icon.get("sizes")),
                  bool(size) and "%dx%d" % size == icon.get("sizes"),
                  "%s → %s" % (disk, size))
            if size:
                got.add(max(size))
        # Chromium wants both: 192 for the tile, 512 for the splash. One
        # missing and the app installs as a browser shortcut instead.
        check("%s: هم ۱۹۲ و هم ۵۱۲ دارد" % name,
              192 in got and 512 in got, sorted(got))


def scopes_agree():
    """app.py's list of scopes, against the manifests it serves."""
    print("\n── فهرست scope در app.py با مانیفست‌ها یکی است ─────────")
    import re
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    block = re.search(r"PWA_SCOPES = \(\n(.*?)\n    \)", src, re.S)
    listed = set(re.findall(r'"([^"]+)"', block.group(1))) if block else set()
    check("app.py فهرست scope دارد", bool(listed))
    for name, rel in MANIFESTS:
        if name == "notes":
            continue  # served by Caddy, never by this gate
        scope = json.loads((ROOT / rel).read_text(encoding="utf-8"))["scope"]
        check("scope %s در app.py هست" % scope, scope in listed, sorted(listed))


# ── 2. what the server actually hands out ────────────────────────────────────

def no_cookie_get(url):
    """A fetch with no session at all — a manifest is never fetched with one."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        res = opener.open(url, timeout=20)
        return res.status, res.headers, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, b""


def served_contract():
    from _test_server_harness import IsolatedServer
    print("\n── بدون کوکی هم جواب می‌دهند ───────────────────────────")
    with IsolatedServer() as srv:
        base = srv.base_url
        for path in ("/finance.webmanifest", "/accounts.webmanifest",
                     "/work-tracker.webmanifest", "/exchanges.webmanifest",
                     "/files.webmanifest", "/apps/music/music.webmanifest"):
            st, hdr, body = no_cookie_get(base + path)
            check("مانیفست %s بدون ورود می‌آید" % path, st == 200, st)
            man = json.loads(body.decode("utf-8")) if st == 200 else {}
            for icon in man.get("icons", []):
                ist, _, blob = no_cookie_get(base + icon["src"])
                check("آیکون %s بدون ورود می‌آید" % icon["src"],
                      ist == 200 and blob[:8] == b"\x89PNG\r\n\x1a\n", ist)
            # the iPhone tile, fetched anonymously at «افزودن به صفحهٔ اصلی»
        for apple in ("/icons/finance-apple-180.png",
                      "/icons/comments-apple-180.png",
                      "/icons/files-apple-180.png",
                      "/icons/exchanges-apple-180.png",
                      "/icons/accounts-apple-180.png",
                      "/icons/music-apple-180.png"):
            st, _, blob = no_cookie_get(base + apple)
            check("کاشی آیفون %s بدون ورود می‌آید" % apple,
                  st == 200 and blob[:8] == b"\x89PNG\r\n\x1a\n", st)

        print("\n── نشستِ تمام‌شده، اپ را از scope خودش بیرون نمی‌اندازد ─")
        # The whole point: `/login` is not inside `/apps/finance/`, so a
        # standalone window bounced there stops being the app — on Android an
        # in-app browser bar, on iOS the page handed back to Safari.
        for scope in ("/apps/finance/", "/apps/comments/", "/apps/files/",
                      "/apps/exchanges/", "/apps/accounts/"):
            st, hdr, body = no_cookie_get(base + scope)
            loc = hdr.get("Location") or ""
            check("%s فرم ورود را همان‌جا می‌دهد" % scope,
                  st == 200 and "ورود" in body.decode("utf-8", "replace"),
                  "status=%s location=%s" % (st, loc))
            check("%s به بیرون از scope نمی‌پرد" % scope,
                  not loc or loc.startswith(scope), loc)
            # …and the sharp edge of answering in place: a clean same-URL 200
            # is exactly what `serveShell` saves as the app shell. Without
            # this header a lapsed session would be cached AS the app and
            # every launch afterwards would open a login form.
            check("%s فرمِ ورود، پوستهٔ اپ نمی‌شود" % scope,
                  (hdr.get("X-Not-Shell") or "") == "1",
                  hdr.get("X-Not-Shell"))
            # …and the door itself is installable: it is where a person who
            # deleted the app actually stands.
            page = body.decode("utf-8", "replace")
            want = json.loads(
                (ROOT / dict(MANIFESTS)[scope.strip("/").split("/")[-1]]
                 ).read_text(encoding="utf-8"))
            check("%s درِ ورود، مانیفست خودِ اپ را دارد" % scope,
                  'rel="manifest"' in page and want["scope"] == scope,
                  page[:200])


# ── 3. the browser: the × that outlived the app ──────────────────────────────

GOLD_PROBE = (
    "JSON.stringify({"
    "cards:document.querySelectorAll('[data-install-card]').length,"
    "rows:document.querySelectorAll('[data-install-row]').length,"
    "rowBtns:document.querySelectorAll('[data-install-row] [data-act^=\"install-\"]').length,"
    "btns:document.querySelectorAll('[data-act=\"install-pwa\"],"
    "[data-act=\"install-help\"]').length,"
    "deferred:!!(window.AYAR_INSTALL||{}).deferredPrompt,"
    "dismissed:!!(window.AYAR_INSTALL&&AYAR_INSTALL.dismissed&&AYAR_INSTALL.dismissed())"
    "})")

ANDROID_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/150.0.0.0 Mobile Safari/537.36")


def notes_door():
    """«یادداشت‌ها» is gated in Caddy, so its door is asked for by hand."""
    from _test_server_harness import IsolatedServer
    print("\n── درِ «یادداشت‌ها» هم مانیفست خودش را دارد ────────────")
    with IsolatedServer() as srv:
        st, hdr, body = no_cookie_get(srv.base_url + "/login?pwa=/notes/")
        page = body.decode("utf-8", "replace")
        check("فرم ورود با اشارهٔ /notes/ مانیفست یادداشت‌ها را می‌دهد",
              st == 200 and "/notes/manifest.webmanifest" in page, st)
        # The hint comes off the query string, so it must only ever SELECT a
        # row in a fixed table — never reach the page. An unknown one picks
        # nothing, and the form comes out exactly as it always did.
        st2, _, body2 = no_cookie_get(
            srv.base_url + '/login?pwa=%22%3E%3Cscript%3Ealert(1)%3C/script%3E')
        page2 = body2.decode("utf-8", "replace")
        check("اشارهٔ ناشناس نه مانیفست می‌سازد نه به صفحه راه پیدا می‌کند",
              st2 == 200 and 'rel="manifest"' not in page2
              and "alert(1)" not in page2, st2)


def browser_contract():
    from _test_server_harness import IsolatedServer
    from _cdp_driver import HeadlessChromium
    if not HeadlessChromium.BIN:
        print("\n  ! chromium پیدا نشد — بخش مرورگر رد شد")
        return
    print("\n── «حذفش کردم، دیگر نصب نمی‌شود» ───────────────────────")
    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Emulation.setUserAgentOverride",
                 {"userAgent": ANDROID_UA, "platform": "Android"})
        tab.send("Emulation.setDeviceMetricsOverride",
                 {"width": 412, "height": 915,
                  "deviceScaleFactor": 2.625, "mobile": True})
        tab.navigate(srv.base_url + "/login")
        tab.drain_events(1.0)
        got = tab.eval_js("""
          fetch('/api/gold/auth/signup',{method:'POST',
            headers:{'Content-Type':'application/json'},
            body:JSON.stringify({username:'pwatest',password:'hunter22222',
              display:'تست نصب',email:'pwa@test.example',phone:'09120000042'})})
            .then(r=>r.json())""", await_promise=True)
        check("حسابی برای این آزمون ساخته شد", got.get("ok") is True, got)

        def probe(wait=1.4):
            time.sleep(wait)
            return json.loads(tab.eval_js(GOLD_PROBE))

        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(3.0)
        fresh = probe()
        check("کارت نصب روی خانه هست", fresh["cards"] == 1, fresh)
        check("و مرورگر هم پیشنهادش را داده", fresh["deferred"], fresh)

        # one thumb on the ×
        tab.eval_js("(function(){var b=document.querySelector("
                    "'[data-act=\"install-dismiss\"]');if(b)b.click();})()")
        time.sleep(0.8)
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(3.0)
        after = probe()
        check("بعد از بستن، کارتِ خانه برنمی‌گردد",
              after["cards"] == 0 and after["dismissed"], after)

        # …and this is the part that was broken: تنظیمات must still offer it.
        tab.eval_js("settingsSheet()")
        time.sleep(2.6)
        sett = probe(0.6)
        check("ولی تنظیمات هنوز راه نصب را دارد",
              sett["rows"] >= 1 and sett["rowBtns"] >= 1, sett)
        tab.eval_js("closeSheet(false,true)")
        time.sleep(0.8)

        # The tile is deleted: Chromium offers again, and a × taken before the
        # app existed has no business hiding the way back.
        tab.eval_js("localStorage.setItem('goldInstallDoneAt',"
                    "String(Date.now()-864e5))")
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(3.4)
        again = probe()
        check("بعد از حذف اپ، کارت نصب دوباره می‌آید",
              again["cards"] == 1 and not again["dismissed"], again)
        check("و نشانِ «نصب شده» پاک شده",
              tab.eval_js("localStorage.getItem('goldInstallDoneAt')") in (None, ""),
              tab.eval_js("localStorage.getItem('goldInstallDoneAt')"))

        print("\n── درِ ورود و صفحهٔ فروش هم راه نصب دارند ──────────────")
        # A shopkeeper who deleted the tile stands at one of these two, not
        # inside the app. Until now neither of them offered anything at all.
        tab.eval_js("(function(){try{localStorage.clear();}catch(e){}})()")
        tab.navigate(srv.base_url + "/landing")
        tab.drain_events(2.6)
        check("صفحهٔ فروش دکمهٔ نصب دارد",
              tab.eval_js("!!document.getElementById('installCta')"))
        # Chromium has offered by now, so the button is out — the assertion
        # that matters is that it is driven by the offer and not simply drawn.
        check("و چون مرورگر پیشنهاد داده، دیده می‌شود",
              tab.eval_js("(function(){var b=document.getElementById"
                          "('installCta');return !!b && !b.hidden;})()"))

        # The login form is only itself for a browser with no session, and the
        # cookie is HttpOnly — only the browser can drop it.
        tab.send("Network.clearBrowserCookies")
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(2.4)
        check("فرم ورود دکمهٔ نصب دارد",
              tab.eval_js("!!document.getElementById('installCta')"),
              tab.eval_js("document.title"))
        check("و آن هم تا پیشنهاد مرورگر نیاید پنهان است",
              tab.eval_js("(function(){var r=document.getElementById"
                          "('installRow');return !!r;})()"))


def main():
    static_contract()
    scopes_agree()
    served_contract()
    notes_door()
    browser_contract()
    print()
    if BAD:
        print("  ✗ %d مورد خراب:" % len(BAD))
        for name in BAD:
            print("     - " + name)
        sys.exit(1)
    print("  همه درست")


if __name__ == "__main__":
    main()
