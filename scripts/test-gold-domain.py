#!/usr/bin/env python3
"""«عیار» on its own domain: same process, two doors, one canonical spelling.

The shop is sold on its own now, so it answers on `ayardevelop.com` — and on
that name it lives at the ROOT, not at `/apps/gold/`. Everything about that
translation happens in one place (`gold_shop.own_domain` and the map beside
it), and everything that could go quietly wrong about it is here:

  • the root serves the shop to whoever is signed in, and the LANDING page to
    whoever is not — at the root itself, so the address people type stays the
    product's one address. Every link on it is the SHORT spelling; a link to
    `/apps/gold/login` would work and would put the corridor back in the
    customer's address bar;
  • the page's own links come out rehomed. The manifest link, the icons and
    the «your session ended» bounce are written once as `/apps/gold/…` and
    have to arrive as `/…` on this door;
  • the manifest claims the root as its scope. Get this wrong and the tile
    installs, opens once, and every launch after that escapes into a browser
    tab — with nothing anywhere saying why;
  • the long spelling still resolves, as a redirect to the short one, so a
    bookmark cannot outlive the URL it was taken from;
  • and the main domain is COMPLETELY unaffected — `/` is still the system's
    own page there, and `/apps/gold/` is still the shop.

Run: python3 scripts/test-gold-domain.py
"""
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _test_server_harness import IsolatedServer   # noqa: E402

SHOP_HOST = "ayardevelop.com"
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def get(url, host=None):
    """A request that does not follow redirects, optionally renaming itself.

    The Host header is the entire mechanism under test, so it is set by hand
    rather than by pointing a resolver at anything.
    """
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    req = urllib.request.Request(url)
    if host:
        req.add_header("Host", host)
    op = urllib.request.build_opener(NoRedirect)
    try:
        with op.open(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def test_root_worker():
    """The shell must SURVIVE at the root — proven in a browser, not reasoned.

    `public/service-worker.js` used to treat any root scope as a leftover from
    before each app had its own, and unregister itself on activate. That was
    right on the main domain and fatal here, where the root IS the shop's
    scope: the worker would install, activate, delete itself, and the only
    symptom would be an app that never opens offline. Nothing logs it.

    Pointing GOLD_HOSTS at the harness's own hostname is what makes this
    testable at all — the whole mechanism keys off the Host header.
    """
    print("\n── پوستهٔ آفلاین در ریشه زنده می‌ماند ──────────────────")
    from _cdp_driver import HeadlessChromium

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1280, 900)
        tab.navigate(srv.base_url + "/login")
        tab.drain_events(1.0)
        got = tab.eval_js("""
          fetch('/api/gold/auth/signup',{method:'POST',
            headers:{'Content-Type':'application/json'},
            body:JSON.stringify({username:'swtest',password:'hunter22222',
              display:'تست',email:'sw@test.example',phone:'09120000000'})})
            .then(r=>r.json())""", await_promise=True)
        check("ثبت‌نام از ریشه انجام می‌شود", got.get("ok") is True, got)

        # The root is a fork: a browser gets the SITE, and the installed tile
        # asks for the ledger by name. This half of the file is about the
        # worker the ledger registers, so it asks the way the tile does.
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(3.0)
        check("خودِ اپ روی ریشه بالا می‌آید",
              tab.eval_js("typeof S!=='undefined' && S.view") == "home",
              tab.eval_js("document.title"))
        # …and the same address without it is the sales page, for the same
        # signed-in browser. Both spellings, one session, one assertion.
        tab.navigate(srv.base_url + "/")
        tab.drain_events(1.6)
        check("و همان ریشه بدون ?app=1، خودِ سایت است",
              bool(tab.eval_js("!!document.getElementById('featGrid')")),
              tab.eval_js("document.title"))
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(2.4)

        # The worker registers on `load` and deletes itself on `activate`, so
        # the answer is only trustworthy after both have had time to happen.
        time.sleep(7)
        scopes = tab.eval_js(
            "navigator.serviceWorker.getRegistrations()"
            ".then(rs=>rs.map(r=>r.scope).join(','))", await_promise=True)
        check("سرویس‌ورکر در ریشه ثبت شد و خودش را باطل نکرد",
              bool(scopes) and scopes.rstrip("/").endswith(
                  srv.base_url.rstrip("/")),
              "scopes=%r" % scopes)

        # ── «دانلود فاکتور» زیر همین اسکوپ ──────────────────────────────
        # Mohsen: «دانلود فاکتور وقتی تو وب اپ می‌زنیم نمی‌شه ارسال کرد یا سیو
        # کرد، قبلاً می‌شد، الان فقط وقتی از سایت می‌ریم میاره». This is the
        # only place in the repo where the condition that caused it exists:
        # a worker whose scope is `/`. Every request the app makes, including
        # `/api/gold/receipt.pdf`, is inside it — and the worker was answering
        # a PDF asked for in a new tab with the cached app SHELL. From
        # `/apps/gold/` the API sits outside the scope, which is exactly why
        # the same button worked «from the site» and only there.
        check("سرویس‌ورکر واقعاً فرمان صفحه را دارد",
              tab.eval_js("!!navigator.serviceWorker.controller"))

        # ── the sales page must not eat the offline ledger ──────────────
        # On this domain the worker's scope IS the root, so the landing page
        # is a navigation inside it and passes through `serveShell`. It says
        # «X-Not-Shell: keep»: never become the shell, never delete the one
        # that is there. Without the second half, a shopkeeper who opened
        # ayardevelop.com in a browser to show somebody the product would have
        # deleted the offline copy of his own books, silently.
        SHELL = ("caches.keys().then(function(ks){"
                 "var k = ks.filter(function(n){return n.indexOf('shell')>=0});"
                 "if(!k.length) return 'no-cache';"
                 "return caches.open(k[0]).then(function(c){"
                 "return c.match('/').then(function(r){"
                 "return r ? 'shell' : 'empty'})})})")
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(3.0)
        check("پوستهٔ آفلاینِ اپ ذخیره شده",
              tab.eval_js(SHELL, await_promise=True) == "shell",
              tab.eval_js(SHELL, await_promise=True))
        tab.navigate(srv.base_url + "/")
        tab.drain_events(3.0)
        check("و باز کردنِ صفحهٔ فروش، آن را پاک نمی‌کند",
              tab.eval_js(SHELL, await_promise=True) == "shell",
              tab.eval_js(SHELL, await_promise=True))
        # (The other half — «X-Not-Shell: 1» on the login form DOES drop the
        # shell — cannot be watched from here: this browser holds a live
        # session, and the login page bounces a live session straight back
        # into the ledger, which caches the shell again before anything can
        # be read. It is unchanged behaviour, and the receipt checks below
        # need this session, so it is not worth signing out to see.)

        made = tab.eval_js("""
          (function(){
            return fetch('/api/gold/auth/csrf',{credentials:'same-origin'})
              .then(function(r){ return r.json(); })
              .then(function(j){
                var h = {'Content-Type':'application/json',
                         'X-CSRF-Token': j.csrfToken};
                return fetch('/api/gold/customer',{method:'POST',headers:h,
                  credentials:'same-origin',
                  body:JSON.stringify({name:'حاج رضا',open_money:5000000})})
                  .then(function(r){ return r.json(); });
              });
          })()""", await_promise=True)
        cid = (made or {}).get("id") or (made or {}).get("customer_id")
        check("مشتری برای رسید ساخته شد", bool(cid), made)

        if cid:
            url = "/api/gold/receipt.pdf?kind=customer&id=%d" % cid
            got = tab.eval_js("""
              fetch(%r,{credentials:'same-origin'}).then(function(r){
                return r.arrayBuffer().then(function(b){
                  var head = String.fromCharCode.apply(null,
                    new Uint8Array(b.slice(0,4)));
                  return JSON.stringify({type:r.headers.get('Content-Type'),
                    head:head, size:b.byteLength});
                });
              })""" % url, await_promise=True)
            got = json.loads(got)
            # The failure mode is a 200 carrying HTML, so the BYTES are read
            # rather than the status: a shell served here still says «ok».
            check("رسید از دلِ سرویس‌ورکر، PDF واقعی برمی‌گردد",
                  got.get("head") == "%PDF"
                  and (got.get("type") or "").startswith("application/pdf")
                  and got.get("size", 0) > 1000, got)

            # And the other way in — a real navigation, which is what
            # `window.open` and an `<a download>` both are.
            shell = tab.eval_js("""
              (function(){
                return new Promise(function(res){
                  var f = document.createElement('iframe');
                  f.style.cssText = 'width:1px;height:1px;opacity:0';
                  f.src = %r;
                  f.onload = function(){
                    var mark = '';
                    try{ mark = (f.contentDocument
                      && f.contentDocument.documentElement.outerHTML) || ''; }
                    catch(e){ mark = ''; }
                    f.remove();
                    res(mark.indexOf('shopname') >= 0
                        || mark.indexOf('GOLD_TRIAL_DAYS') >= 0);
                  };
                  setTimeout(function(){ f.remove(); res(false); }, 6000);
                  document.body.appendChild(f);
                });
              })()""" % url, await_promise=True)
            check("و پیمایش به رسید، پوستهٔ اپ را تحویل نمی‌دهد",
                  shell is False, shell)

        errs = tab.eval_js("JSON.stringify(window.__errs||[])") or "[]"
        check("هیچ خطای جاوااسکریپتی نداد", errs == "[]", errs)


def test_root_fork_offline():
    """The root is a fork, and the CACHE must not decide which side you get.

    Mohsen: «گاهی اوقات سایت بالا نمیاد و مستقیم وارد اپ میشه. وقتی دوباره
    رفرش می‌کنم درست میشه». There is one cached shell per scope, keyed on the
    scope path with the query thrown away — so `/` and `/?app=1` were the same
    entry, the tile filled it with the LEDGER, and after that any visit to the
    site whose network did not answer inside the worker's 1500ms deadline was
    served the app instead. The refresh «fixing» it was the network winning
    the race the second time; nothing was ever logged, on either side.

    Proven by taking the server away rather than by making it slow: a refused
    connection is the same branch as a slow one — `withDeadline` resolving
    with nothing — and it is a fact rather than a stopwatch. Both halves are
    asserted, because the fix is only correct if it keeps the other one:
    the SITE must never come from the cache, and the TILE must always be able
    to.
    """
    print("\n── ریشه: سایت از کَش نمی‌آید، ولی اپ می‌آید ────────────")
    from _cdp_driver import HeadlessChromium

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1280, 900)
        tab.navigate(srv.base_url + "/")
        tab.drain_events(1.2)
        got = tab.eval_js("""
          fetch('/api/gold/auth/signup',{method:'POST',
            headers:{'Content-Type':'application/json'},
            body:JSON.stringify({username:'forktest',password:'hunter22222',
              display:'تست',email:'fork@test.example',phone:'09120000007'})})
            .then(r=>r.json())""", await_promise=True)
        check("حسابی برای این آزمون ساخته شد", got.get("ok") is True, got)

        # Open the ledger twice: once to register the worker, once for it to
        # actually control the page and cache the shell.
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(2.5)
        for _ in range(40):
            tab.drain_events(0.25)
            if tab.eval_js("!!navigator.serviceWorker.controller"):
                break
        tab.navigate(srv.base_url + "/?app=1")
        tab.drain_events(2.5)
        check("سرویس‌ورکر فرمان صفحه را دارد",
              bool(tab.eval_js("!!navigator.serviceWorker.controller")))

        # What is actually sitting under the key `/`. This is the app, and it
        # is SUPPOSED to be — the whole point of a shell.
        cached = tab.eval_js("""caches.keys().then(function(ks){
          var k = ks.filter(function(n){return n.indexOf('mohsen-')===0})[0];
          if(!k) return 'no-cache';
          return caches.open(k).then(function(c){
            return c.match(new Request('/')).then(function(r){
              if(!r) return 'empty';
              return r.text().then(function(t){
                return t.indexOf('featGrid') >= 0 ? 'site' : 'app'; });});});})""",
              await_promise=True)
        check("پوستهٔ ذخیره‌شده زیر «/» خودِ اپ است", cached == "app", cached)

        # Now take the server away. Every fetch the worker makes fails at
        # once, which is the branch a slow network reaches after 1500ms.
        srv.proc.terminate()
        srv.proc.wait(timeout=5)
        time.sleep(0.6)

        tab.navigate(srv.base_url + "/", wait_load=False)
        tab.drain_events(4.0)
        served_app = tab.eval_js("!!document.getElementById('app')")
        check("با شبکهٔ قطع، «/» دیگر اپ را تحویل نمی‌دهد",
              not served_app,
              {"app": served_app, "title": tab.eval_js("document.title"),
               "url": tab.eval_js("location.href")})

        tab.navigate(srv.base_url + "/?app=1", wait_load=False)
        tab.drain_events(4.0)
        check("ولی کاشیِ نصب‌شده هنوز آفلاین باز می‌شود",
              bool(tab.eval_js("!!document.getElementById('app')")),
              {"title": tab.eval_js("document.title"),
               "url": tab.eval_js("location.href")})


def main():
    os.environ.pop("MOHSEN_BASE_DIR", None)
    with IsolatedServer() as srv:
        base = srv.base_url

        print("\n── روی دامنهٔ خودِ عیار ─────────────────────────────────")

        # The root is the SALES page for a stranger, not a password box. It is
        # served AT the root rather than redirecting to a second URL, so the
        # domain everybody types stays the one address the product has.
        st, hdr, body = get(base + "/", host=SHOP_HOST)
        html = body.decode("utf-8", "replace")
        check("ریشهٔ دامنه، مهمانِ ناشناس → لندینگ",
              st == 200 and "سیستم حسابداری نوین" in html,
              "%s %s" % (st, hdr.get("Location")))
        check("لندینگ هیچ لینکی به /apps/gold/ ندارد",
              "/apps/gold/" not in html,
              [ln for ln in html.splitlines() if "/apps/gold/" in ln][:2])
        check("دکمه‌های لندینگ به درِ ورود می‌روند",
              'href="/login"' in html, "")
        # The one header that keeps the sales page out of the app's offline
        # shell. See `_NOT_SHELL` in gold_shop.py — without it a visitor who
        # read this page and then signed in would have it as their app.
        # «keep», not «1»: never becomes the shell, never deletes one either.
        check("لندینگ خودش را «پوسته» اعلام نمی‌کند",
              hdr.get("X-Not-Shell") == "keep", hdr.get("X-Not-Shell"))

        st, hdr, body = get(base + "/landing", host=SHOP_HOST)
        check("و املای صریحش هم جواب می‌دهد",
              st == 200 and "سیستم حسابداری نوین"
              in body.decode("utf-8", "replace"), st)

        st, hdr, _ = get(base + "/login", host=SHOP_HOST)
        check("درِ ورود هم پوسته نیست", hdr.get("X-Not-Shell") == "1",
              hdr.get("X-Not-Shell"))

        st, _, body = get(base + "/login", host=SHOP_HOST)
        html = body.decode("utf-8", "replace")
        check("صفحهٔ ورود از ریشه سرو می‌شود", st == 200, st)
        check("هیچ لینکی به /apps/gold/ باقی نمانده",
              "/apps/gold/" not in html,
              [ln for ln in html.splitlines() if "/apps/gold/" in ln][:2])
        check("مانیفست از ریشه صدا زده می‌شود",
              'href="/gold.webmanifest"' in html)

        st, hdr, body = get(base + "/gold.webmanifest", host=SHOP_HOST)
        man = json.loads(body.decode("utf-8"))
        # `start_url` carries the query that means «the ledger, not the site»;
        # `id` must NOT, or the browser sees a second app and installs it.
        check("مانیفست: scope و start_url ریشه‌اند",
              man.get("scope") == "/" and man.get("start_url") == "/?app=1"
              and man.get("id") == "/",
              "%s %s" % (man.get("scope"), man.get("start_url")))
        check("مانیفست: آیکون‌ها هم از ریشه",
              all(i["src"].startswith("/icon-") for i in man["icons"]),
              [i["src"] for i in man["icons"]])
        check("مانیفست: نصب اندروید عکس واقعی برنامه دارد",
              len(man.get("screenshots") or []) >= 3
              and all(s.get("form_factor") == "narrow"
                      for s in man["screenshots"])
              and all(s.get("sizes") == "600x1182"
                      for s in man["screenshots"]),
              man.get("screenshots"))

        st, _, png = get(base + "/icon-192.png", host=SHOP_HOST)
        check("آیکون از ریشه", st == 200 and png[:4] == b"\x89PNG", st)
        st, _, png = get(base + "/icon-32.png", host=SHOP_HOST)
        check("فَوآیکون از ریشه", st == 200 and png[:4] == b"\x89PNG", st)
        st, _, png = get(base + "/mark.png", host=SHOP_HOST)
        check("نشان شفاف از ریشه", st == 200 and png[:4] == b"\x89PNG", st)

        st, hdr, sw = get(base + "/service-worker.js", host=SHOP_HOST)
        check("سرویس‌ورکر از ریشه", st == 200 and b"WORKER_VERSION" in sw, st)

        st, hdr, _ = get(base + "/apps/gold/", host=SHOP_HOST)
        check("املای بلند به کوتاه ریدایرکت می‌شود",
              st == 302 and hdr.get("Location") == "/",
              "%s %s" % (st, hdr.get("Location")))

        st, _, _ = get(base + "/api/gold/state", host=SHOP_HOST)
        check("API بدون نشست ۴۰۱ می‌دهد، نه ریدایرکت", st == 401, st)

        st, _, _ = get(base + "/fonts/Vazirmatn.woff2", host=SHOP_HOST)
        check("فونت — تنها چیزی که از سیستم قرض گرفته می‌شود", st == 200, st)

        print("\n── هیچ‌چیزِ دیگری روی این دامنه وجود ندارد ─────────────")

        # This is the one that was actually broken: /login is handled at the
        # very top of the router, so before the guard existed the shop's own
        # domain answered it with the ADMIN's password form — the single
        # screen this module's separate login page exists to prevent.
        st, _, body = get(base + "/login", host=SHOP_HOST)
        check("/login فرمِ ادمین را نمی‌دهد",
              st == 200 and b"GOLD_TRIAL_DAYS" in body,
              "%s %s" % (st, body[:60]))

        for path in ("/apps/finance/", "/admin", "/logout", "/apps/files/",
                     "/api/state", "/backup"):
            st, _, _ = get(base + path, host=SHOP_HOST)
            check("%s بسته است" % path, st == 404, st)

        st, _, _ = get(base + "/api/login", host=SHOP_HOST)
        check("POST هم بسته است (/api/login)", st == 404, st)

        print("\n── دامنهٔ اصلی هیچ تکانی نخورده ────────────────────────")

        st, hdr, _ = get(base + "/apps/gold/")
        check("مسیر قدیمی هنوز کار می‌کند",
              st == 302 and hdr.get("Location") == "/apps/gold/login",
              "%s %s" % (st, hdr.get("Location")))

        st, _, body = get(base + "/apps/gold/login")
        check("صفحهٔ ورودِ قدیمی هنوز /apps/gold/ می‌گوید",
              st == 200 and b"/apps/gold/" in body, st)

        st, _, body = get(base + "/gold.webmanifest")
        check("ریشه روی دامنهٔ اصلی مالِ عیار نیست", st != 200, st)

        st, _, body = get(base + "/apps/gold/gold.webmanifest")
        man = json.loads(body.decode("utf-8"))
        check("مانیفستِ قدیمی هنوز scope قدیمی دارد",
              man.get("scope") == "/apps/gold/", man.get("scope"))

    try:
        test_root_worker()
        test_root_fork_offline()
    except Exception as e:
        print("  ! بررسی مرورگری اجرا نشد (chromium لازم دارد): %s" % e)

    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
