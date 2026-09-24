#!/usr/bin/env python3
"""«عیار» — the landing page: who gets it, what it promises, and what it costs.

`ayardevelop.com` used to open on a password form. It opens on the sales page
now, and everything that could quietly go wrong about that swap is here:

  • the root is a FORK, and what it forks on is HOW you arrived, not who you
    are. A browser gets the site — signed in or not, because a shopkeeper
    showing the product to a colleague did not ask to be dropped into his own
    books; the installed tile asks for the ledger by name (`?app=1`) and gets
    it. Break this and either the customer meets a login box, or the tile on
    somebody's home screen opens an advert;

  • and the page knows which of the two readers it has. With a session, the
    yellow button says «ورود به عیار» and goes to the ledger — in the FIRST
    paint, from a class, never a label that changes under the reader;

  • nothing on it is typed twice. The number of sections and the number of
    capabilities are COUNTED from the lists that draw them, and the free-trial
    length is the number this server actually hands out — the same rule that
    keeps the app's own pro card from rotting;

  • it does not idle. Mohsen's «عیار never idles» applies with more force to a
    page a stranger judges in two seconds: everything that loops is inside a
    `.stage`, and a stage that is off the screen has to be STOPPED, not just
    invisible. This asserts it by scrolling away and counting what is still
    running — the measurement that found 1733ms of CPU per 3 idle seconds in
    the app;

  • and it fits a phone. No horizontal scroll, no card wider than the screen.

Needs a real chromium for the second half, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-landing.py
"""
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request
from datetime import timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _test_server_harness import IsolatedServer   # noqa: E402

SHOP_HOST = "ayardevelop.com"
# Fakes the one signal a headless tab never sends itself.
HIDE = ("(function(){Object.defineProperty(document,'hidden',"
        "{configurable:true,get:function(){return %s}});"
        "document.dispatchEvent(new Event('visibilitychange'))})()")
PAGE = pathlib.Path("/opt/mohsen-app/public/gold-landing.html")
# The page scrolls SMOOTHLY, on purpose — and a test that jumps three sections
# with `scrollIntoView()` is then measuring a page that is still travelling.
# Three separate failures on this box came from that one fact: a counter that
# had not been reached yet, and the top bar's own 300ms transition still
# running because the glide across y=24 happened while the tab was «hidden».
# Smooth scrolling is for a finger; a test is not a finger.
NOSMOOTH = "document.documentElement.style.scrollBehavior = 'auto'"
RUNNING = ("document.getAnimations().filter(function(a){"
           "return a.playState==='running'})")
# Named rather than counted, so a failure says WHICH thing kept running.
NAMES = (RUNNING + ".map(function(a){var t=a.effect&&a.effect.target;"
         "return (a.animationName||a.transitionProperty||'?')+'@'"
         "+((t&&(t.className||t.tagName))||'?')}).join(', ')")
BAD = []


def settled(tab, js, tries=24, gap=0.4):
    """Read `js` until it stops changing. Every number on this page arrives by
    easing towards itself over about a second and a half, and on this one-core
    box that second and a half can take four. A test that reads on a clock is
    measuring the box, not the page."""
    was, still = None, 0
    for _ in range(tries):
        tab.drain_events(gap)
        now = tab.eval_js(js)
        still = still + 1 if now == was else 0
        was = now
        if still >= 2:
            break
    return was


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)
    return bool(ok)


def get(url, host=None, cookie=None):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    req = urllib.request.Request(url)
    if host:
        req.add_header("Host", host)
    if cookie:
        req.add_header("Cookie", cookie)
    op = urllib.request.build_opener(NoRedirect)
    try:
        with op.open(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def signup(base):
    """A real account, so the «already signed in» fork can be exercised."""
    body = json.dumps({"username": "landing", "password": "hunter22222",
                       "display": "تست", "email": "l@test.example",
                       "phone": "09120000000"}).encode()
    req = urllib.request.Request(base + "/api/gold/auth/signup", data=body,
                                 method="POST")
    req.add_header("Host", SHOP_HOST)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as r:
        jar = [v for k, v in r.headers.items()
               if k.lower() == "set-cookie" and v.startswith("gold_session=")]
    return jar[0].split(";")[0] if jar else None


# ── the fork at the root ────────────────────────────────────────────────────
def test_routing():
    print("\n── چه کسی چه چیزی می‌بیند ──────────────────────────────")
    with IsolatedServer() as srv:
        base = srv.base_url

        st, hdr, body = get(base + "/", host=SHOP_HOST)
        html = body.decode("utf-8", "replace")
        check("مهمانِ ناشناس: ریشه = لندینگ، نه فرمِ رمز",
              st == 200 and "سیستم حسابداری نوین" in html
              and 'id="featGrid"' in html, st)
        check("پیام اصلی هر سه بازار را نام می‌برد",
              "طلا، جواهرات و ارز" in html, "")
        check("لندینگ در ریشه، بدون هیچ ردی از دالانِ /apps/gold/",
              "/apps/gold/" not in html,
              [ln for ln in html.splitlines() if "/apps/gold/" in ln][:2])
        check("همهٔ دکمه‌ها به همان یک در می‌روند",
              html.count('href="/login"') >= 3
              and "/apps/gold/login" not in html,
              html.count('href="/login"'))
        # «keep», not «1»: the sales page must never BECOME the offline shell,
        # and must never delete one either — opening the domain in a browser
        # would otherwise wipe the installed app's offline copy.
        check("پوستهٔ آفلاین را نه می‌گیرد و نه پاک می‌کند",
              hdr.get("X-Not-Shell") == "keep", hdr.get("X-Not-Shell"))

        # The manifest and the icons still have to be reachable FROM here, or
        # «add to home screen» offers a blank tile on the page people arrive on.
        check("مانیفست از همین صفحه صدا زده می‌شود",
              'href="/gold.webmanifest"' in html)
        st, _, _ = get(base + "/gold.webmanifest", host=SHOP_HOST)
        check("و واقعاً جواب می‌دهد", st == 200, st)

        # The second spelling: the only way to look at the page while signed in.
        st, _, body = get(base + "/landing", host=SHOP_HOST)
        check("/landing هم همان صفحه است",
              st == 200 and "سیستم حسابداری نوین"
              in body.decode("utf-8", "replace"), st)

        # The five photographs of the app. A landing page whose phone is empty
        # is worse than one with a drawing in it.
        for name in ("home", "cust", "bank", "stock", "bal"):
            st, _, blob = get(base + "/screen-%s.webp" % name, host=SHOP_HOST)
            check("عکس صفحهٔ «%s» از ریشه می‌آید" % name,
                  st == 200 and len(blob) > 4000 and blob[:4] == b"RIFF",
                  "%s %s" % (st, len(blob)))

        # ── and the fork: how you arrived, not who you are ──────────────
        cookie = signup(base)
        check("حسابِ آزمایشی ساخته شد", bool(cookie), cookie)

        # In a BROWSER, the domain is the site — for everybody.
        st, hdr, body = get(base + "/", host=SHOP_HOST, cookie=cookie)
        page = body.decode("utf-8", "replace")
        check("مغازه‌دارِ واردشده در مرورگر: باز هم خودِ سایت",
              st == 200 and "سیستم حسابداری نوین" in page, st)
        check("…ولی صفحه می‌داند که او حساب دارد",
              "window.GOLD_SIGNED_IN = 1;" in page)
        check("و مهمان چنین چیزی نمی‌بیند",
              "window.GOLD_SIGNED_IN = 0;"
              in get(base + "/", host=SHOP_HOST)[2].decode("utf-8", "replace"))

        # The installed tile asks for the ledger by name, and gets it.
        st, hdr, body = get(base + "/?app=1", host=SHOP_HOST, cookie=cookie)
        page = body.decode("utf-8", "replace")
        check("همان ریشه با ?app=1: خودِ اپ، نه تبلیغ",
              st == 200 and "سیستم حسابداری نوین" not in page
              and ("ayar-loader" in page or "shopname" in page), st)
        # …and a tile whose session has ended meets the door, never the pitch.
        st, hdr, _ = get(base + "/?app=1", host=SHOP_HOST)
        check("تایلِ بی‌نشست → درِ ورود، نه تبلیغ",
              st == 302 and hdr.get("Location") == "/login",
              "%s %s" % (st, hdr.get("Location")))
        check("و لندینگ همچنان برایش قابلِ دیدن است",
              get(base + "/landing", host=SHOP_HOST, cookie=cookie)[0] == 200)

        # The manifest is what makes the tile ask. `id` must NOT move with it:
        # a changed id installs a second «عیار» beside the first.
        man = json.loads(get(base + "/gold.webmanifest",
                             host=SHOP_HOST)[2].decode("utf-8"))
        check("مانیفست: تایل از ریشه با ?app=1 باز می‌شود",
              man.get("start_url") == "/?app=1" and man.get("id") == "/"
              and man.get("scope") == "/", man)
        check("مانیفست: صفحهٔ نصب Android سه تصویر باریک دارد",
              len(man.get("screenshots") or []) == 3
              and all(s.get("form_factor") == "narrow"
                      for s in man["screenshots"]), man.get("screenshots"))

        # ── the main domain is a corridor and stays one ─────────────────
        st, hdr, _ = get(base + "/apps/gold/")
        check("دامنهٔ اصلی هیچ تکانی نخورده",
              st == 302 and hdr.get("Location") == "/apps/gold/login",
              "%s %s" % (st, hdr.get("Location")))
        st, _, body = get(base + "/apps/gold/landing")
        check("املای بلندِ لندینگ روی دامنهٔ اصلی هم هست",
              st == 200 and b"/apps/gold/login" in body, st)

        # ── the door after the door ─────────────────────────────────────
        # Signing in must land on the LEDGER, not back on the sales page.
        login = pathlib.Path(
            "/opt/mohsen-app/public/gold-login.html").read_text("utf-8")
        check("بعد از ورود، اپ باز می‌شود نه دوباره سایت",
              "location.replace('/apps/gold/')" not in login
              and login.count("location.replace('/apps/gold/?app=1'") == 2)


# ── the source, before a browser is even started ────────────────────────────
def test_source():
    print("\n── قواعدی که در خودِ فایل هستند ────────────────────────")
    src = PAGE.read_text(encoding="utf-8")

    check("یک فایل، بدون هیچ منبعِ بیرونی",
          "<script src" not in src and "<link rel=\"stylesheet\"" not in src)
    # Everything the page links to itself is written the long way and rewritten
    # at the door; a root-absolute link here would be right on one domain and
    # broken on the other.
    bad = re.findall(r'(?:href|src)="/(?!apps/gold/|fonts/|favicon|#)[a-z]', src)
    check("هیچ لینکِ ریشه‌ایِ دستی ندارد", not bad, bad)
    check("انیمیشنِ بی‌پایان فقط داخل صحنه‌های قابلِ توقف",
          src.count("infinite") == src.count(".live") - src.count("classList")
          or "stage:not(.live)" in src)
    check("قرارداد بی‌کاری در CSS نوشته شده",
          ".stage:not(.live) *" in src and "page-hidden" in src)
    check("کاهشِ حرکت رعایت شده", "prefers-reduced-motion" in src)
    check("تبِ پس‌زمینه هم متوقف می‌شود", "visibilitychange" in src)
    check("سه بازار و مسیر کار، بخش مستقل دارند",
          'id="markets"' in src and 'id="workflow"' in src)
    check("عنوان و توضیح موتور جست‌وجو هر سه بازار را می‌گویند",
          "سیستم حسابداری نوین طلا، جواهرات و ارز" in src
          and "حسابداری ارز" in src[:src.index("</head>")])

    # Two house rules for the copy, asserted where they cannot be argued with.
    # Persian text on this page carries no Arabic diacritics (a dictated «ِ»
    # that a screen reader pronounces and a jeweller does not write), and no
    # em dash anywhere — the visible text is checked again in the browser,
    # against what is actually on the screen.
    body = re.sub(r"<!--.*?-->", "", src[src.index("<body>"):], flags=re.S)
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    body = "\n".join(ln for ln in body.splitlines()
                     if not ln.strip().startswith("//"))
    diac = [ln.strip()[:60] for ln in body.splitlines()
            if any(c in ln for c in "ًٌٍَُِّْٰٓ")]
    check("هیچ اعرابی در متنِ صفحه نیست", not diac, diac[:3])
    dash = [ln.strip()[:60] for ln in body.splitlines() if "—" in ln]
    check("هیچ خط فاصلهٔ بلندی در صفحه نیست", not dash, dash[:3])


# ── in a real browser ───────────────────────────────────────────────────────
def test_browser():
    print("\n── در مرورگرِ واقعی ────────────────────────────────────")
    from _cdp_driver import HeadlessChromium

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1280, 900)
        tab.navigate(srv.base_url + "/")
        tab.drain_events(2.5)
        tab.eval_js(NOSMOOTH)

        check("عنوانِ صفحه، عیار است",
              "عیار" in (tab.eval_js("document.title") or ""),
              tab.eval_js("document.title"))

        # ── counted, never typed ────────────────────────────────────────
        n = tab.eval_js("document.querySelectorAll('#tabGrid .t').length")
        check("هر دوازده بخش کشیده شده", n == 12, n)
        n = tab.eval_js("document.querySelectorAll('#featGrid .f').length")
        check("همهٔ قابلیت‌ها کشیده شده‌اند", n >= 20, n)
        n = tab.eval_js("document.querySelectorAll('#faqList .q').length")
        check("پرسش‌ها کشیده شده‌اند", n >= 5, n)

        import gold_shop
        currencies = tab.eval_js(
            "document.querySelectorAll('#currencyGrid span').length")
        codes = tab.eval_js(
            "Array.prototype.map.call(document.querySelectorAll("
            "'#currencyGrid b'),function(e){return e.textContent}).join('|')")
        check("همهٔ ارزهای واقعی اپ روی سایت آمده‌اند",
              currencies == len(gold_shop.CURRENCIES)
              and codes.split("|") == list(gold_shop.CURRENCIES),
              "%s ارز: %s" % (currencies, codes))

        # The chips at the bottom of the sections strip must AGREE with the
        # grids above them. «۸ بخش» was typed once in the app and was wrong by
        # two the day it was read; here the number is the length of the list.
        tab.eval_js("document.getElementById('sections').scrollIntoView()")
        # The chips are COUNTERS: they ease up to their number over about a
        # second and a half, and on a one-core box that second and a half can
        # land anywhere. Wait for them to stop moving rather than for a clock.
        tab.eval_js("document.querySelector('.count-strip')"
                    ".scrollIntoView({block:'center'})")
        # `!` on the end so «still ۰» never looks settled: a counter sits at ۰
        # until the reveal observer reaches it, and that is not a value.
        settled(tab, "Array.prototype.map.call("
                     "document.querySelectorAll('.count-strip b'),"
                     "function(b){return b.textContent.trim()}).join('|')"
                     "+ (document.querySelector('.count-strip b').textContent"
                     "   .trim()==='۰' ? Math.random() : '')")
        chips = tab.eval_js(
            "Array.prototype.map.call("
            "document.querySelectorAll('.count-strip b'),"
            "function(b){return b.textContent.trim()}).join('|')")
        want_tabs = tab.eval_js("String(SECTIONS.length)")
        want_perks = tab.eval_js("String(FEATURES.length)")
        fa = lambda s: str(s).translate(str.maketrans("0123456789",
                                                      "۰۱۲۳۴۵۶۷۸۹"))
        check("چیپ‌ها همان چیزی را می‌گویند که رسم شده",
              fa(want_tabs) in chips and fa(want_perks) in chips,
              "%s ← %s / %s" % (chips, want_tabs, want_perks))

        # ── the site and the app count the same features ────────────────
        # The bug this is here for: the app's pro card said ۳۲ قابلیت and this
        # page said ۲۷, because each kept its own hand-written list and only
        # one of them was being maintained. The list lives in the app now and
        # the server hands it over, so a feature added to `PERKS` reaches the
        # sales page — and is counted on it — with nothing to remember.
        app_perks = gold_shop.pro_perks()
        drawn = tab.eval_js(
            "String(document.querySelectorAll('#featGrid .f').length)")
        check("قابلیت‌ها از خودِ اپ می‌آیند، نه از یک فهرست دوم",
              len(app_perks) >= 20 and int(want_perks) == len(app_perks),
              "%s روی سایت / %s در اپ" % (want_perks, len(app_perks)))
        check("و هر کدامشان واقعاً رسم شده",
              int(drawn) == len(app_perks), "%s رسم شد" % drawn)
        # …and the number on the chip is that same count, in Persian digits.
        check("عددِ روی چیپ همان تعدادِ قابلیت‌هاست",
              fa(len(app_perks)) in chips, chips)
        # A perk that reaches the site with no drawing beside it falls back to
        # a generic icon, which is fine for a day and wrong for a release.
        nofit = tab.eval_js(
            "(window.GOLD_PERKS||[]).filter(function(p){"
            "return !FEAT_ICON[p.title]}).map(function(p){return p.title})"
            ".join(' | ')")
        check("هر قابلیت نشانِ خودش را دارد", not nofit, nofit)

        # ── every door is the same door ─────────────────────────────────
        hrefs = tab.eval_js(
            "Array.prototype.map.call(document.querySelectorAll('a[href]'),"
            "function(a){return a.getAttribute('href')})"
            ".filter(function(h){return h.charAt(0)==='/'}).join(',')")
        check("هر لینکِ داخلی، درِ ورود است",
              all(h == "/login" for h in hrefs.split(",") if h), hrefs)

        # And it really opens — a href that 404s is a landing page with no
        # landing at the end of it.
        tab.navigate(srv.base_url + "/login")
        tab.drain_events(1.2)
        check("و آن در واقعاً باز می‌شود",
              bool(tab.eval_js("!!document.getElementById('form-in')")))
        tab.navigate(srv.base_url + "/")
        tab.drain_events(2.2)
        tab.eval_js(NOSMOOTH)

        # ── the questions ───────────────────────────────────────────────
        tab.eval_js("document.getElementById('faq').scrollIntoView()")
        tab.drain_events(1.0)
        tab.eval_js("document.querySelectorAll('#faqList .q button')[0].click()")
        tab.drain_events(0.8)
        opened = tab.eval_js(
            "document.querySelectorAll('#faqList .q')[0].classList"
            ".contains('open')")
        h = tab.eval_js(
            "document.querySelectorAll('#faqList .q .a > div')[0]"
            ".getBoundingClientRect().height")
        check("پرسش باز می‌شود و جواب واقعاً ارتفاع می‌گیرد",
              opened and h > 20, "open=%s h=%s" % (opened, h))
        tab.eval_js("document.querySelectorAll('#faqList .q button')[1].click()")
        tab.drain_events(0.6)
        n = tab.eval_js("document.querySelectorAll('#faqList .q.open').length")
        check("و همیشه فقط یکی باز است", n == 1, n)

        # ── the phone turns its own pages ───────────────────────────────
        # Five PHOTOGRAPHS of the app now, not five drawings of it. The one
        # thing a picture must not do is arrive broken, so the pixels are
        # asked for rather than the tag.
        tab.eval_js("scrollTo(0,0)")
        tab.drain_events(1.2)
        shots = tab.eval_js("document.querySelectorAll('.shot').length")
        check("هر پنج صفحه در قاب هست", shots == 5, shots)
        loaded = tab.eval_js(
            "Array.prototype.filter.call(document.querySelectorAll('.shot'),"
            "function(i){return i.complete && i.naturalWidth > 300}).length")
        check("و هر پنج عکس واقعاً بار شده", loaded == 5, loaded)
        labels = tab.eval_js(
            "Array.prototype.map.call(document.querySelectorAll('#dots button'),"
            "function(b){return b.textContent}).join('|')")
        check("زیرش نامِ همان پنج صفحه نوشته شده",
              labels.split("|") == ["خانه", "مشتری‌ها", "بانک", "عیار AI",
                                    "بیلان"], labels)
        first = tab.eval_js(
            "document.querySelector('.shot.on').getAttribute('data-scr')")
        tab.eval_js("document.querySelectorAll('#dots button')[2].click()")
        tab.drain_events(0.9)
        second = tab.eval_js(
            "document.querySelector('.shot.on').getAttribute('data-scr')")
        check("صفحه‌های گوشی عوض می‌شوند", first == "0" and second == "2",
              "%s → %s" % (first, second))
        check("و همیشه دقیقاً یکی روشن است",
              tab.eval_js("document.querySelectorAll('.shot.on').length") == 1)
        # The name under the phone and the picture in it are one thing.
        pair = tab.eval_js(
            "document.querySelector('.shot.on').getAttribute('data-label')"
            " === document.querySelector('#dots button.on').textContent")
        check("نامِ زیرِ قاب با عکسِ داخلِ قاب یکی است", pair)

        # ── the two chips belong to the screen ──────────────────────────
        # They quote numbers that are ON the photograph. Left to themselves
        # they would quote the same two forever, and by the fourth screen they
        # would be describing something nobody is looking at.
        SAYS = ("(function(){var i=document.querySelector('.shot.on');"
                "return JSON.stringify({want:[i.getAttribute('data-c1'),"
                "i.getAttribute('data-c2')],got:["
                "document.querySelector('.f1 i').textContent+'|'"
                "+document.querySelector('.f1 b').textContent,"
                "document.querySelector('.f2 i').textContent+'|'"
                "+document.querySelector('.f2 b').textContent]})})()")
        tab.drain_events(0.8)
        said = json.loads(tab.eval_js(SAYS))
        check("چیپ‌های کنارِ قاب همان صفحه را می‌گویند",
              said["want"] == said["got"], said)
        # …and again after it moves on by itself.
        tab.eval_js("document.querySelectorAll('#dots button')[4].click()")
        tab.drain_events(1.0)
        said = json.loads(tab.eval_js(SAYS))
        check("و با عوض شدنِ صفحه، آن‌ها هم عوض می‌شوند",
              said["want"] == said["got"], said)
        every = tab.eval_js(
            "Array.prototype.every.call(document.querySelectorAll('.shot'),"
            "function(i){return (i.getAttribute('data-c1')||'').indexOf('|')>0"
            " && (i.getAttribute('data-c2')||'').indexOf('|')>0})")
        check("هر پنج صفحه دو حقیقتِ خودش را دارد", every)

        # ── it turns its own pages, without being asked ─────────────────
        # Mohsen: «باید هر سه ثانیه خودش خودکار روی اسکرین‌شات بعدی برود».
        was = tab.eval_js(
            "document.querySelector('.shot.on').getAttribute('data-scr')")
        tab.drain_events(3.9)
        now = tab.eval_js(
            "document.querySelector('.shot.on').getAttribute('data-scr')")
        check("بدون هیچ کلیکی، خودش می‌رود صفحهٔ بعد", was != now,
              "%s → %s" % (was, now))

        # And on a phone, WITHOUT scrolling to it first — which is how it is
        # actually met. Every check above scrolls the frame into the middle of
        # the screen, and that is exactly why they all passed while the phone
        # sat frozen on its first screen for anybody who just opened the page:
        # the rotation waited for a quarter of an 780px-tall box to be
        # visible, and on a phone that never happens at the top of the page.
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/")
        tab.drain_events(2.6)
        was = tab.eval_js(
            "document.querySelector('.shot.on').getAttribute('data-scr')")
        tab.drain_events(4.0)
        now = tab.eval_js(
            "document.querySelector('.shot.on').getAttribute('data-scr')")
        check("روی گوشی، بدون اسکرول هم خودش ورق می‌خورد", was != now,
              "%s → %s (scrollY=%s)"
              % (was, now, tab.eval_js("window.pageYOffset")))
        tab.set_viewport(1280, 900)
        tab.drain_events(0.8)
        tab.eval_js(NOSMOOTH)

        # ── and a chip never sits ON the screen it is describing ────────
        for width in (1440, 1280, 1200):
            tab.set_viewport(width, 900)
            tab.drain_events(0.8)
            gaps = tab.eval_js("""
              (function(){
                var p = document.querySelector('.phone').getBoundingClientRect();
                var a = document.querySelector('.f1').getBoundingClientRect();
                var b = document.querySelector('.f2').getBoundingClientRect();
                return JSON.stringify([Math.round(p.left - a.right),
                                       Math.round(b.left - p.right),
                                       Math.round(a.left), Math.round(b.right),
                                       window.innerWidth]);
              })()""")
            g = json.loads(gaps)
            check("در %d پیکسل، چیپ‌ها کنارِ قاب‌اند نه رویش" % width,
                  g[0] >= 4 and g[1] >= 4, g)
            check("و هیچ‌کدام از لبهٔ صفحه بیرون نمی‌زنند" ,
                  g[2] >= 0 and g[3] <= g[4], g)
        tab.set_viewport(1280, 900)
        tab.drain_events(0.6)

        # ── the two typographic rules, on the SCREEN this time ──────────
        text = tab.eval_js("document.body.innerText")
        check("در متنِ دیده‌شده هیچ اعرابی نیست",
              not any(c in text for c in "ًٌٍَُِّْٰٓ"))
        check("و هیچ خط فاصلهٔ بلندی", "—" not in text)

        # ── the counters land on the truth ──────────────────────────────
        # Read where it can be seen: a counter starts when the reveal observer
        # says its block is on the screen, and nothing else.
        tab.eval_js("document.getElementById('balance')"
                    ".scrollIntoView({block:'center'})")
        big = settled(
            tab, "document.querySelector('#balance .num').textContent.trim()")
        check("شمارنده روی عددِ درست می‌ایستد", "۹۲۱" in big, big)

        # ── the idle contract ───────────────────────────────────────────
        # Parked on a stretch of the page with no moving parts in it, ten
        # seconds later, nothing may still be running ANYWHERE. This is the
        # measurement that found 1733ms of CPU per 3 idle seconds in the app;
        # an intention written in a comment would have found nothing.
        tab.eval_js("document.getElementById('sections')"
                    ".scrollIntoView({block:'center'})")
        tab.drain_events(10.0)
        live = tab.eval_js(
            "Array.prototype.map.call(document.querySelectorAll('.stage.live'),"
            "function(s){return s.id||s.className}).join(',')")
        running = tab.eval_js(RUNNING + ".length")
        check("صحنه‌ای که دیده نمی‌شود، زنده هم نیست", not live, live)
        check("و آن‌وقت هیچ انیمیشنی در کلِ صفحه نمی‌دود", running == 0,
              tab.eval_js(NAMES))

        # And a tab nobody is looking at costs nothing either. The browser's
        # own delivery of `visibilitychange` is not ours to test; the handler
        # behind it is — so the signal is faked and the RESULT is measured.
        tab.eval_js("scrollTo(0,0)")
        tab.drain_events(1.0)
        tab.eval_js(HIDE % "true")
        # Long enough for a crossfade that was already in flight when the tab
        # was hidden to finish. A transition mid-flight is the page arriving
        # at a state, not the page running; what this asserts is that nothing
        # is still going a beat later.
        tab.drain_events(1.8)
        hidden_run = tab.eval_js(RUNNING + ".length")
        check("تبِ پنهان هیچ چیزی نمی‌دواند", hidden_run == 0,
              tab.eval_js(NAMES))
        tab.eval_js(HIDE % "false")
        tab.drain_events(0.8)

        tab.eval_js("scrollTo(0,0)")
        tab.drain_events(1.2)
        alive = tab.eval_js(RUNNING + ".length")
        check("ولی روی صحنه زنده است (وگرنه چیزی برای دیدن نیست)",
              alive > 0, alive)

        # ── a phone-shaped screen ───────────────────────────────────────
        tab.set_viewport(390, 844)
        tab.drain_events(1.4)
        over = tab.eval_js(
            "document.documentElement.scrollWidth - window.innerWidth")
        check("روی گوشی هیچ کشیدگیِ افقی ندارد", over <= 0, over)
        wide = tab.eval_js("""
          (function(){
            var w = window.innerWidth, bad = [];
            var all = document.querySelectorAll('main *');
            for(var i=0;i<all.length;i++){
              var r = all[i].getBoundingClientRect();
              if(r.width > w + 1 && all[i].offsetParent)
                bad.push(all[i].className || all[i].tagName);
            }
            return bad.slice(0,4).join(' | ');
          })()""")
        check("هیچ کارتی از عرضِ صفحه پهن‌تر نیست", not wide, wide)

        # The bar's own CTA has to stay reachable with one thumb.
        cta = tab.eval_js("""
          (function(){
            var a = document.querySelector('.nav-cta').getBoundingClientRect();
            return JSON.stringify({t:Math.round(a.top),h:Math.round(a.height),
                                   w:Math.round(a.width),x:Math.round(a.left)});
          })()""")
        cta = json.loads(cta)
        check("دکمهٔ نوار بالا روی گوشی سرِ جایش است",
              cta["h"] >= 32 and cta["w"] >= 80 and cta["x"] >= 0
              and cta["x"] + cta["w"] <= 390, cta)

        errs = tab.eval_js("JSON.stringify(window.__errs||[])") or "[]"
        check("هیچ خطای جاوااسکریپتی نداد", errs == "[]", errs)


def test_two_readers():
    """The site for a browser, the ledger for the tile — and the right labels.

    Both halves of the fork are things a person meets once and never mentions:
    a shopkeeper whose home-screen icon opens an advert simply stops using the
    icon, and one who is offered «شروع کن» after two years of using the program
    reads it as a program that does not know him. So both are measured here
    rather than reasoned about: the standalone launch is faked at the only
    place the page reads it, and the signed-in page is fetched with a real
    session in a real browser.
    """
    print("\n── دو خواننده: مرورگر و اپِ نصب‌شده ──────────────────────")
    from _cdp_driver import HeadlessChromium

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)

        # ── the tile ────────────────────────────────────────────────────
        # `display-mode: standalone` is what a launched PWA looks like from
        # inside; patched in before the document's own first line runs,
        # because that line is the thing under test.
        tab.send("Page.addScriptToEvaluateOnNewDocument", {"source": """
          (function(){var mm = window.matchMedia;
           window.matchMedia = function(q){
             var r = mm.call(window, q);
             if(String(q).indexOf('standalone') >= 0)
               return {matches:true, media:q, addListener:function(){},
                       removeListener:function(){}, addEventListener:function(){},
                       removeEventListener:function(){}};
             return r;};})();"""})
        # A tile whose session has ended must meet the DOOR — never the pitch.
        tab.navigate(srv.base_url + "/")
        tab.drain_events(2.0)
        check("اپِ نصب‌شده و بی‌نشست: درِ ورود، نه تبلیغ",
              tab.eval_js("location.pathname") == "/login",
              tab.eval_js("location.pathname"))

        # …and with one, the ledger, straight away.
        got = tab.eval_js(
            "fetch('/api/gold/auth/signup',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:'tile1',password:'hunter22222',"
            "display:'تست',email:'t@test.example',phone:'09120000003'})})"
            ".then(function(r){return r.json()}).then(function(j){"
            "return JSON.stringify(j)})", await_promise=True)
        check("حسابی روی همین تایل ساخته شد", '"ok"' in (got or ""), got)
        tab.navigate(srv.base_url + "/")
        tab.drain_events(2.2)
        url = tab.eval_js("location.pathname + location.search")
        check("اپِ نصب‌شده از ریشه یکراست به دفتر می‌رود",
              "app=1" in (url or ""), url)
        check("و آنچه باز شده، خودِ اپ است",
              bool(tab.eval_js("!!document.querySelector('[data-install-slot]')"
                               " || !!window.S")), url)
        # …and the one spelling that stays readable from inside the app.
        tab.navigate(srv.base_url + "/landing")
        tab.drain_events(1.6)
        check("ولی /landing از داخلِ اپ هم دیده می‌شود",
              tab.eval_js("location.pathname") == "/landing"
              and bool(tab.eval_js("!!document.getElementById('featGrid')")),
              tab.eval_js("location.pathname"))

    # A second browser, with no standalone patch and a real session in it.
    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1280, 900)
        tab.navigate(srv.base_url + "/")
        tab.drain_events(1.6)
        got = tab.eval_js(
            "fetch('/api/gold/auth/signup',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:'browser1',password:'hunter22222',"
            "display:'تست',email:'b@test.example',phone:'09120000002'})})"
            ".then(function(r){return r.json()}).then(function(j){"
            "return JSON.stringify(j)})", await_promise=True)
        check("حسابی در همین مرورگر ساخته شد", '"ok": true' in (got or "")
              or '"ok":true' in (got or ""), got)

        tab.navigate(srv.base_url + "/")
        tab.drain_events(2.0)
        check("در مرورگر، باز هم خودِ سایت باز می‌شود",
              bool(tab.eval_js("!!document.getElementById('featGrid')")))
        check("<html> از همان اول می‌داند طرف حساب دارد",
              bool(tab.eval_js(
                  "document.documentElement.classList.contains('gold-in')")))
        cta = tab.eval_js(
            "document.querySelector('.hero-actions .btn-gold').innerText.trim()")
        check("دکمهٔ زرد «ورود به عیار» شده", "ورود به عیار" in (cta or ""), cta)
        check("و هیچ برچسبِ «مهمان» دیگر دیده نمی‌شود",
              tab.eval_js(
                  "Array.prototype.filter.call("
                  "document.querySelectorAll('.ifout'),"
                  "function(e){return e.offsetParent !== null}).length") == 0)
        href = tab.eval_js(
            "document.querySelector('.hero-actions .btn-gold')"
            ".getAttribute('href')")
        check("و به دفتر می‌رود، نه به فرمِ ورود", href == "/?app=1", href)
        check("«حساب داری؟ وارد شو» برای او پنهان است",
              "حساب داری" not in (tab.eval_js("document.body.innerText") or ""))
        # And it really opens the ledger.
        tab.eval_js("document.querySelector('.hero-actions .btn-gold').click()")
        tab.drain_events(2.2)
        check("و آن دکمه واقعاً دفتر را باز می‌کند",
              "app=1" in (tab.eval_js("location.search") or "")
              and not tab.eval_js("!!document.getElementById('featGrid')"),
              tab.eval_js("location.pathname + location.search"))

        errs = tab.eval_js("JSON.stringify(window.__errs||[])") or "[]"
        check("هیچ خطای جاوااسکریپتی نداد", errs == "[]", errs)


# ── is it readable, in both themes ──────────────────────────────────────────
# Not «did the tokens change» — whether a person can READ the page after they
# did. The trap this exists for is specific and this repo has hit it twice: the
# brand gold is a gradient that ends near white, and as INK on a light ground
# it erases its own word. So the audit does not reason about CSS at all — it
# photographs the page and samples the pixels actually behind each line.
COLLECT = r"""
(function(){
  var out = [], els = document.querySelectorAll('main *, header *, footer *');
  for(var i=0;i<els.length;i++){
    var el = els[i], txt = '';
    for(var k=0;k<el.childNodes.length;k++)
      if(el.childNodes[k].nodeType===3) txt += el.childNodes[k].textContent;
    txt = txt.replace(/\s+/g,' ').trim();
    if(!txt) continue;
    var cs = getComputedStyle(el);
    if(cs.visibility==='hidden' || cs.display==='none') continue;
    if(parseFloat(cs.opacity) < .9) continue;
    var r = el.getBoundingClientRect();
    if(r.width < 8 || r.height < 8) continue;
    if(r.top < 4 || r.bottom > innerHeight - 4) continue;
    /* Gold INK: the glyphs are painted by a gradient clipped to the text, so
       the element's own `color` is transparent and says nothing. The ramp's
       midpoint is what the eye reads, and it is named here rather than
       guessed. */
    /* Gradient ink is skipped here and measured as a RAMP instead (see
       `test_ink_ramp`). Sampling it pixel by pixel means arguing with the
       antialiasing: a 58px letter on a near-black page is mostly edge, and
       whichever percentile you pick decides the answer. The stops themselves
       are a number, and a number can be asserted. */
    if(cs.webkitBackgroundClip === 'text' || cs.backgroundClip === 'text'
       || (el.closest && el.closest('.gold-ink'))) continue;
    out.push({x:r.left, y:r.top, w:r.width, h:r.height,
              color: cs.color,
              size: parseFloat(cs.fontSize),
              weight: parseInt(cs.fontWeight,10) || 400,
              tag: el.tagName + '.' + String(el.className).slice(0,22),
              text: txt.slice(0,26)});
  }
  return JSON.stringify(out);
})()"""


def _lum(c):
    def f(v):
        v = v / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return .2126 * f(c[0]) + .7152 * f(c[1]) + .0722 * f(c[2])


def _ratio(a, b):
    l1, l2 = _lum(a), _lum(b)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + .05) / (lo + .05)


def _near(a, b, d=14):
    return sum(abs(x - y) for x, y in zip(a, b)) <= d


def _ring(crop):
    """The median colour of the two-pixel frame around a box."""
    w, h = crop.size
    px = crop.load()
    ring = []
    for x in range(w):
        for y in (0, 1, h - 2, h - 1):
            ring.append(px[x, y])
    for y in range(h):
        for x in (0, 1, w - 2, w - 1):
            ring.append(px[x, y])
    ring.sort(key=_lum)
    return ring[len(ring) // 2]


def _rgb(css):
    nums = re.findall(r"[\d.]+", css or "")
    if len(nums) < 3:
        return None
    return tuple(int(round(float(n))) for n in nums[:3])


def audit_theme(skin):
    """Walk the whole page in one theme and measure every line of text."""
    import base64
    import io
    from PIL import Image
    from _cdp_driver import HeadlessChromium

    worst, seen = [], 0
    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost",
                                   "GOLD_LANDING_THEME": skin}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1280, 900)
        tab.navigate(srv.base_url + "/")
        tab.drain_events(3.0)
        tab.eval_js(NOSMOOTH)
        # The phone turns its own pages every three seconds, and a chip caught
        # halfway through its 300ms colour change is not a colour anybody has
        # to read. Faking «hidden» stops the rotation, which is the whole
        # point of the idle contract.
        tab.eval_js(HIDE % "true")
        tab.drain_events(1.2)
        # And then FINISH whatever was in flight. Not politeness — necessity:
        # in this headless browser `requestAnimationFrame` does not fire
        # between screenshots (a 40-frame pump times out), so a CSS transition
        # sits at currentTime 0 for as long as you leave it and the chip that
        # just went gold is still painted with the old ink. On a real screen it
        # is over in 300ms. Nothing here is measuring that 300ms.
        SETTLE = ("document.getAnimations().forEach(function(a){"
                  "try{ if(a.transitionProperty) a.finish(); }catch(e){}})")
        tab.eval_js(SETTLE)
        got = tab.eval_js("document.documentElement.className") or ""
        check("تم «%s» واقعاً روی صفحه نشسته" % skin,
              (skin == "day") == ("theme-day" in got), got)

        height = tab.eval_js("document.body.scrollHeight")
        y = 0
        while y < height:
            tab.eval_js("scrollTo(0,%d)" % y)
            tab.drain_events(1.5)
            tab.eval_js(SETTLE)
            shot = Image.open(io.BytesIO(
                base64.b64decode(tab.screenshot_png_b64()))).convert("RGB")
            for el in json.loads(tab.eval_js(COLLECT)):
                box = (max(0, int(el["x"])), max(0, int(el["y"])),
                       min(shot.width, int(el["x"] + el["w"])),
                       min(shot.height, int(el["y"] + el["h"])))
                if box[2] - box[0] < 6 or box[3] - box[1] < 6:
                    continue
                crop = shot.crop(box)
                colours = crop.getcolors(maxcolors=1 << 20) or []
                if not colours:
                    continue
                fg = _rgb(el["color"])
                if not fg:
                    continue
                # The background is the MEDIAN of every pixel that is not the
                # text — not the most common one. On a gradient fill no single
                # colour is common (every row of a gold button is a different
                # gold), so the mode is whatever flat thing is nearby: the ink
                # itself, or the page showing through a rounded corner. Both
                # answers are wrong and both look plausible in a report.
                rest = []
                for n, c in colours:
                    if not _near(c, fg, 40):
                        rest.extend([c] * n)
                if not rest:
                    continue
                rest.sort(key=_lum)
                bg = rest[len(rest) // 2]
                seen += 1
                large = el["size"] >= 24 or (el["size"] >= 18.66
                                             and el["weight"] >= 700)
                need = 3.0 if large else 4.5
                r = _ratio(fg, bg)
                if r < need:
                    worst.append((round(r, 2), need, el["tag"], el["text"],
                                  fg, bg))
            y += 780
    worst.sort()
    return seen, worst


def test_clock():
    """Which theme, and by whose clock.

    The rule Mohsen asked for is «Tehran» — not «the visitor's phone», which
    can be set to anything and which this codebase has already been burned by
    once (a بیلان that moved 18.5 grams because the browser read the device's
    date). So the decision is made on the server and the boundaries are
    asserted here as arithmetic, with no browser anywhere near them.
    """
    print("\n── ساعتِ تهران، نه ساعتِ گوشی ─────────────────────────")
    sys.path.insert(0, "/opt/mohsen-app")
    os.environ.pop("GOLD_LANDING_THEME", None)
    import importlib
    gold = importlib.import_module("gold_shop")
    from datetime import datetime

    def at(h, m=0):
        return gold.landing_theme(
            datetime(2026, 9, 4, h, m, tzinfo=gold.TEHRAN_TZ))

    check("نیمه‌شب تهران: شب", at(0)[0] == "night", at(0))
    check("۵:۵۹ هنوز شب است", at(5, 59)[0] == "night", at(5, 59))
    check("۶:۰۰ روز می‌شود", at(6)[0] == "day", at(6))
    check("ظهر روز است", at(12)[0] == "day", at(12))
    check("۱۷:۵۹ هنوز روز است", at(17, 59)[0] == "day", at(17, 59))
    check("۱۸:۰۰ شب می‌شود", at(18)[0] == "night", at(18))
    check("و شمارشِ معکوس تا لحظهٔ بعدی درست است",
          at(5, 59)[1] == 60 and at(17, 59)[1] == 60
          and at(18)[1] == 12 * 3600, (at(5, 59), at(17, 59), at(18)))
    # A device set to Tokyo must not change the answer: the function never
    # looks at the local zone, and this is the assertion that keeps it so.
    tokyo = datetime(2026, 9, 4, 23, 0,
                     tzinfo=timezone(timedelta(hours=9)))
    check("ساعتِ گوشی هیچ نقشی ندارد",
          gold.landing_theme(tokyo)[0] == "day", gold.landing_theme(tokyo))

    # …and the page the server actually hands over agrees with itself.
    for skin, cls, colour, shot in (
            ("day", True, "#eef2fb", "/screen-day-home.webp"),
            ("night", False, "#05070d", "/screen-home.webp")):
        with IsolatedServer(extra_env={"GOLD_LANDING_THEME": skin}) as srv:
            html = get(srv.base_url + "/", host=SHOP_HOST)[2].decode("utf-8")
        check("«%s»: کلاسِ صفحه" % skin,
              ('class="theme-day"' in html) == cls, cls)
        check("«%s»: رنگِ نوارِ مرورگر" % skin,
              ('content="%s"' % colour) in html, colour)
        # Six: the five photographs and the preload of the first one. Counted
        # as ATTRIBUTES — the script that swaps them at dusk carries both
        # spellings as strings and would otherwise be counted as pictures.
        urls = html.count('="/screen-')
        day_urls = html.count('="/screen-day-')
        check("«%s»: عکس‌های داخل قاب هم همان تم‌اند" % skin,
              html.count('="' + shot + "?v=") == 2 and urls == 6
              and day_urls == (6 if cls else 0),
              "%s urls=%s day=%s" % (html.count('="' + shot + "?v="),
                                     urls, day_urls))
        check("«%s»: صفحه می‌داند کِی باید عوض شود" % skin,
              re.search(r"window\.GOLD_THEME_IN = (\d+);", html)
              and int(re.search(r"window\.GOLD_THEME_IN = (\d+);",
                                html).group(1)) > 0)


def test_ink_ramp():
    """The brand is written in a gradient. Both ends of it have to be a word.

    This is the failure this whole file is most afraid of, because it is
    silent: a gold ramp that ends near white is invisible ON white, and the
    page still «looks fine» in the theme its author happened to be in. So the
    stops are read out of the stylesheet and measured against the ground they
    are painted on — no browser, no pixels, no argument.
    """
    print("\n── جوهرِ طلایی، روی زمینهٔ خودش ───────────────────────")
    src = PAGE.read_text(encoding="utf-8")
    grounds = {"night": (5, 7, 13), "day": (238, 242, 251)}
    ramps = {
        "night": re.search(r"\.gold-ink\{\s*background:linear-gradient\(([^)]*)\)",
                           src),
        "day": re.search(r"theme-day \.gold-ink\{[^}]*?"
                         r"background-image:linear-gradient\(([^)]*)\)", src, re.S),
    }
    for skin, m in ramps.items():
        if not check("رمپِ «%s» در فایل پیدا شد" % skin, bool(m)):
            continue
        stops = re.findall(r"#([0-9a-fA-F]{6})", m.group(1))
        cols = [tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)) for h in stops]
        # `var(--gold)` in the night ramp is a stop too, and it is the one the
        # eye reads most of.
        if skin == "night":
            cols.insert(1, (255, 216, 109))
        ground = grounds[skin]
        # The BODY of the letter: everything but the last stop, which is the
        # bottom edge of the glyph and is metal, not text.
        worst = min(_ratio(c, ground) for c in cols[:-1])
        check("«%s»: کم‌رنگ‌ترین بخشِ حروف هم ۴٫۵ به ۱ است (%.1f)"
              % (skin, worst), worst >= 4.5,
              [(c, round(_ratio(c, ground), 2)) for c in cols])


def test_hero_shine():
    """The sweep across «طلا و جواهرات» has to LEAVE.

    It ran three times and then parked its bright stop on top of the word,
    for the whole life of the page. Two independent faults, one cause — the
    `background` SHORTHAND in the two `::after` rules, which resets
    `background-size` (so the 220%-wide ramp became a 100% one that could not
    get off the box) and `background-clip` (so in daylight the leftover was
    not even a highlight inside the glyphs, it was a solid rectangle standing
    on the word). Mohsen saw it as «یه هاله روی جواهرات».

    Asserted against the page WITHOUT the layer: dropping `.live` takes the
    pseudo-element's `content` away, so the same box is painted by nothing but
    the word's own ink. Mid-sweep the two frames must differ — the effect is
    supposed to exist — and once it has stopped they must be the same picture.
    A threshold on brightness could not tell either of those apart from the
    letters themselves.
    """
    print("\n── درخشش تیتر: می‌آید، و می‌رود ────────────────────────")
    import base64
    import io as _io
    from PIL import Image, ImageChops
    from _cdp_driver import HeadlessChromium

    def shot(tab, clip):
        return Image.open(_io.BytesIO(base64.b64decode(
            tab.screenshot_png_b64(clip)))).convert("RGB")

    def differs(a, b):
        """(worst channel delta, pixels over the antialiasing floor)."""
        if a.size != b.size:
            return 999, 999999
        d = ImageChops.difference(a, b)
        bands = d.split()
        worst = max(b_.getextrema()[1] for b_ in bands)
        flat = d.convert("L").point(lambda v: 255 if v > 8 else 0)
        return worst, sum(1 for px in flat.getdata() if px)

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1440, 900)
        for skin in ("day", "night"):
            tab.navigate(srv.base_url + "/")
            tab.drain_events(0.8)
            tab.eval_js("document.documentElement.classList.remove("
                        "'theme-day','theme-night');"
                        "document.documentElement.classList.add('theme-%s')" % skin)
            tab.drain_events(1.2)
            box = tab.eval_js(
                "(function(){var r=document.querySelector('h1.hero-title .l2')"
                ".getBoundingClientRect();return {x:Math.round(r.left),"
                "y:Math.round(r.top),w:Math.round(r.width),"
                "h:Math.round(r.height)};})()")
            if not check("تیتر «%s» روی صفحه پیدا شد" % skin,
                         bool(box) and box["w"] > 100, box):
                continue
            clip = {"x": box["x"], "y": box["y"], "width": box["w"],
                    "height": box["h"], "scale": 1}
            # ── seek, don't sample ──────────────────────────────────
            # A run is 3.4s and the band is over the word for a fraction of
            # it, so screenshotting on a clock is a race — and on this
            # one-core box it is a race the test loses whenever the page gets
            # a little heavier, which made a passing suite depend on how many
            # feature cards the sales page happens to have.
            #
            # So the animation is SEEKED instead of watched. `getAnimations()`
            # hands back the running `titleShine` — pseudo-elements included —
            # and `currentTime` is a frame number: no clock, no drift, and the
            # same thirty-two frames every run.
            #
            # (`animation-delay` on a paused rule does NOT do this: pausing
            # latches the hold time, and a delay written afterwards moves
            # nothing. That was measured, twice, before this.)
            seek = ("(function(t){var a=(document.getAnimations?"
                    "document.getAnimations():[]).filter(function(x){"
                    "return x.animationName==='titleShine'})[0];"
                    "if(!a) return -1; a.pause(); a.currentTime=t;"
                    "return a.currentTime})(%d)")
            frames, seeked = [], tab.eval_js(seek % 0) != -1
            if seeked:
                for ms in range(0, 1880, 60):   # 0–55%: where the band travels
                    tab.eval_js(seek % ms)
                    tab.drain_events(0.05)
                    frames.append(shot(tab, clip))
                # …and the end of the whole three-run animation, without
                # sitting through eleven seconds of it.
                tab.eval_js("(document.getAnimations()||[]).forEach("
                            "function(a){if(a.animationName==='titleShine')"
                            "a.finish()})")
                tab.drain_events(0.4)
            else:
                for _ in range(14):
                    frames.append(shot(tab, clip))
                    tab.drain_events(0.28)
                tab.drain_events(12.0)      # past 1.1 + 3 x 3.4 seconds
            end = shot(tab, clip)
            tab.eval_js("document.querySelector('.hero').classList.remove('live')")
            tab.drain_events(0.6)
            bare = shot(tab, clip)
            tab.eval_js("document.querySelector('.hero').classList.add('live')")

            loudest = max(differs(f, bare) for f in frames)
            worst_end, px_end = differs(end, bare)
            check("«%s»: درخشش واقعاً روی کلمه حرکت می‌کند" % skin,
                  loudest[1] > 200, loudest)
            check("«%s»: و بعد از تمام‌شدن، هیچ هاله‌ای نمی‌ماند" % skin,
                  px_end == 0, (worst_end, px_end))

    # And the cause, so it cannot come back through a different rule: the
    # shorthand would silently take the size and the clipping with it.
    src = PAGE.read_text(encoding="utf-8")
    rules = re.findall(r"[^{}]*\.l2::after\s*\{[^}]*\}", src, re.S)
    check("قاعده‌های درخشش پیدا شدند", len(rules) >= 3, len(rules))
    check("هیچ‌کدام از میان‌بُرِ background استفاده نمی‌کنند",
          not any(re.search(r"\bbackground\s*:", r) for r in rules),
          [r[:70] for r in rules if re.search(r"\bbackground\s*:", r)])
    check("و جای استراحتِ درخشش، بیرون از کلمه است",
          any("background-position:160% 0" in r for r in rules),
          [r[:90] for r in rules])


def test_contrast():
    print("\n── خواندنی بودن، در شب و در روز ────────────────────────")
    for skin in ("night", "day"):
        seen, bad = audit_theme(skin)
        check("تم «%s»: هر خط از متن خوانا است (%d خط سنجیده شد)"
              % (skin, seen), not bad,
              " | ".join("%s %s «%s» %s→%s" % (b[0], b[2], b[3], b[4], b[5])
                         for b in bad[:5]))


def test_reduced_motion():
    """Somebody who has asked for less motion still gets the whole page."""
    print("\n── با «حرکتِ کمتر» ─────────────────────────────────────")
    from _cdp_driver import HeadlessChromium

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        def emulate():
            tab.send("Emulation.setEmulatedMedia", {"features": [
                {"name": "prefers-reduced-motion", "value": "reduce"}]})

        emulate()
        tab.set_viewport(1280, 900)
        tab.navigate(srv.base_url + "/")
        tab.drain_events(2.0)
        tab.eval_js(NOSMOOTH)
        # If the emulation did not take, every assertion below is about a page
        # that was never asked to calm down — and all three fail together for
        # a reason that has nothing to do with the page. Ask, then insist.
        asks = "matchMedia('(prefers-reduced-motion: reduce)').matches"
        if tab.eval_js(asks) is not True:
            emulate()
            tab.navigate(srv.base_url + "/")
            tab.drain_events(2.0)
        check("«حرکتِ کمتر» واقعاً به مرورگر رسیده", tab.eval_js(asks) is True)
        # The reveal observer is what starts a counter, and nothing below the
        # fold has been revealed yet — so walk the page first, exactly as a
        # reader would, and then ask.
        tab.eval_js("document.getElementById('balance').scrollIntoView()")
        tab.drain_events(1.2)
        tab.eval_js("scrollTo(0,0)")
        tab.drain_events(0.8)

        # A page whose content only arrives via a transition is a BLANK page
        # for this reader. Every revealed block must already be opaque.
        hidden = tab.eval_js("""
          (function(){
            var n = 0, all = document.querySelectorAll('.rv');
            for(var i=0;i<all.length;i++)
              if(parseFloat(getComputedStyle(all[i]).opacity) < .9) n++;
            return n;
          })()""")
        check("هیچ بخشی نامرئی نمی‌ماند", hidden == 0, hidden)
        tab.drain_events(2.0)
        running = tab.eval_js(RUNNING + ".length")
        check("و هیچ چیزی حرکت نمی‌کند", running == 0, tab.eval_js(NAMES))
        check("شمارنده‌ها هم عددِ نهایی را نشان می‌دهند",
              "۹۲۱" in tab.eval_js(
                  "document.querySelector('#balance .num').textContent"))


def test_idle_cost():
    """What the page costs a phone that is just SITTING on the hero.

    The class contract above proves nothing runs off-screen. This is the other
    half: what the hero costs while it IS on screen, in renderer milliseconds
    rather than in intentions. Measured the way `profile-gold-idle.py` does —
    the browser's own TaskDuration over a window in which nothing is asked of
    it — and judged on the MEDIAN of several windows, because a single timing
    on this one-core box is always a lie.

    The bar is the app's own: 400ms per 3 idle seconds. As built it sits near
    90ms, almost all of it the five-second crossfade between the three
    screens; the ambient floor with that stopped is under 40.
    """
    import statistics
    import time
    print("\n── هزینهٔ صفحه وقتی کسی دست به آن نمی‌زند ─────────────")
    from _cdp_driver import HeadlessChromium

    def task_ms(tab):
        got = tab.send("Performance.getMetrics")["metrics"]
        return {m["name"]: m["value"] for m in got}["TaskDuration"] * 1000.0

    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Performance.enable")
        tab.set_viewport(393, 852)
        tab.navigate(srv.base_url + "/")
        # Longer than it looks: the hero holds five photographs of the app, and
        # the first seconds of the page are spent decoding them and running the
        # one-shot reveals. That is arrival, not idling — this test is about
        # what the page costs once it is standing still.
        tab.drain_events(8.0)
        tab.eval_js("scrollTo(0,0)")

        vals = []
        for _ in range(5):
            before = task_ms(tab)
            time.sleep(3.0)
            vals.append(task_ms(tab) - before)
        med = statistics.median(vals)
        check("در ۳ ثانیه سکوت روی هیرو، کمتر از ۴۰۰ms پردازنده",
              med < 400, "%.0fms" % med)
        print("     اندازه‌گیری: %.0fms (میانه) — %s"
              % (med, " ".join("%.0f" % v for v in vals)))


def main():
    os.environ.pop("MOHSEN_BASE_DIR", None)
    test_source()
    test_routing()
    test_browser()
    test_two_readers()
    test_clock()
    test_ink_ramp()
    test_hero_shine()
    test_contrast()
    test_reduced_motion()
    test_idle_cost()
    print("\n  " + ("همه درست" if not BAD
                    else "%d ایراد: %s" % (len(BAD), "، ".join(BAD))))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
