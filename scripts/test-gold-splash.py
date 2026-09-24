#!/usr/bin/env python3
"""Test the AYAR splash logo animation and intact geometry.

Verifies:
- no mark-rib references in splash markup or splash CSS
- no ayarRibA / ayarRibB / ayarSplashFloat keyframes
- exactly one splash <img> element
- ring is visibly outside the 200x200 image box
- reduced motion yields full-opacity, still, intact mark
- captures screenshots for dark, light, and reduced-motion modes
"""
import base64
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium
from _test_server_harness import IsolatedServer

PAGE = pathlib.Path("/opt/mohsen-app/public/gold.html")
OUT_DIR = pathlib.Path("/root/.gemini/antigravity-cli/brain/d1abd1ee-063e-419b-845f-92fbd4c55d3a/shots")
OUT_DIR.mkdir(parents=True, exist_ok=True)

BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def test_source():
    print("\n── بررسی منبع لوگوی شروع ──────────────────────────────")
    src = PAGE.read_text(encoding="utf-8")

    # 1. No rib references in splash markup
    splash_markup = re.search(r'<div id="app"><div class="ayar-loader"[^>]*>([\s\S]*?)</div></div>', src)
    markup_str = splash_markup.group(1) if splash_markup else ""
    check("بدون نشان تکه‌تکه در نشانه‌گذاری شروع",
          "mark-rib" not in markup_str and "mark-rib" not in src[src.find("function splashMark"):src.find("function loadingMark")],
          "mark-rib هنوز در اسپلش وجود دارد")

    # 2. No old keyframes
    check("حذف فریم‌های قدیمی دنده‌ها و شناوری",
          "ayarRibA" not in src and "ayarRibB" not in src and "ayarSplashFloat" not in src)

    # 3. New nested transform layers exist
    check("ساختار لایه‌های تبدیل تودرتو و هاله موجود است",
          "splash-halo" in src and "splash-in" in src and "splash-breathe" in src)

    # 4. Ring orbit kept
    check("حلقه و مدار ayarLoadOrbit در اسپلش فعال است",
          "ayarLoadOrbit" in src and ".ayar-splash .ayar-ring" in src)


def test_browser():
    print("\n── آزمون مرورگر و هندسهٔ نشان ─────────────────────────")
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(393, 852)

        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)

        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.0)

        # Render the splash loader in the document to measure geometry
        eval_script = (
            "(function(){\n"
            "  var app = document.getElementById('app');\n"
            "  app.innerHTML = '<div class=\"ayar-loader\" role=\"status\">' + splashMark() + '<span>در حال باز شدن دفتر…</span></div>';\n"
            "  var mark = document.querySelector('.ayar-splash');\n"
            "  var imgs = document.querySelectorAll('.ayar-splash img');\n"
            "  var ribs = document.querySelectorAll('.ayar-splash .mark-rib');\n"
            "  var ring = document.querySelector('.ayar-splash .ayar-ring');\n"
            "  var halo = document.querySelector('.ayar-splash .splash-halo');\n"
            "  var sin = document.querySelector('.ayar-splash .splash-in');\n"
            "  var sbreathe = document.querySelector('.ayar-splash .splash-breathe');\n"
            "  var imgRect = imgs.length ? imgs[0].getBoundingClientRect() : null;\n"
            "  var ringRect = ring ? ring.getBoundingClientRect() : null;\n"
            "  var markStyle = window.getComputedStyle(mark);\n"
            "  return {\n"
            "    imgCount: imgs.length,\n"
            "    ribCount: ribs.length,\n"
            "    hasRing: !!ring,\n"
            "    hasHalo: !!halo,\n"
            "    hasSin: !!sin,\n"
            "    hasSbreathe: !!sbreathe,\n"
            "    markOverflow: markStyle.overflow,\n"
            "    imgRect: imgRect ? {left:imgRect.left, top:imgRect.top, width:imgRect.width, height:imgRect.height} : null,\n"
            "    ringRect: ringRect ? {left:ringRect.left, top:ringRect.top, width:ringRect.width, height:ringRect.height} : null\n"
            "  };\n"
            "})()"
        )
        res = tab.eval_js(eval_script)

        check("دقیقاً یک تصویر در اسپلش", res.get("imgCount") == 1, "تعداد: %s" % res.get("imgCount"))
        check("هیچ المان mark-rib در DOM نیست", res.get("ribCount") == 0)
        check("لایه‌های تودرتو و هاله در DOM ایجاد شدند",
              res.get("hasRing") and res.get("hasHalo") and res.get("hasSin") and res.get("hasSbreathe"))

        # Ring geometry check: ring must extend outside the 200x200 image box
        img_rect = res.get("imgRect") or {}
        ring_rect = res.get("ringRect") or {}
        ring_outside = (
            ring_rect.get("width", 0) > img_rect.get("width", 0) and
            ring_rect.get("height", 0) > img_rect.get("height", 0) and
            ring_rect.get("left", 0) < img_rect.get("left", 0) and
            ring_rect.get("top", 0) < img_rect.get("top", 0)
        )
        check("حلقهٔ مدار بیرون از کادر ۲۰۰×۲۰۰ تصویر است",
              ring_outside,
              "ring: %s vs img: %s" % (ring_rect, img_rect))
        check("اسپلش بدون سرریز پنهان (overflow:visible)",
              res.get("markOverflow") == "visible",
              "overflow: %s" % res.get("markOverflow"))

        # Ensure splash is present for dark screenshot
        tab.eval_js("var app = document.getElementById('app'); if(!document.querySelector('.ayar-splash')) app.innerHTML = '<div class=\"ayar-loader\" role=\"status\">' + splashMark() + '<span>در حال باز شدن دفتر…</span></div>';")
        tab.drain_events(0.4)
        png = base64.b64decode(tab.screenshot_png_b64())
        (OUT_DIR / "splash-dark.png").write_bytes(png)

        # Capture light theme screenshot
        tab.eval_js("document.documentElement.setAttribute('data-theme', 'light'); document.body.className = 'light';")
        tab.eval_js("var app = document.getElementById('app'); if(!document.querySelector('.ayar-splash')) app.innerHTML = '<div class=\"ayar-loader\" role=\"status\">' + splashMark() + '<span>در حال باز شدن دفتر…</span></div>';")
        tab.drain_events(0.4)
        png_light = base64.b64decode(tab.screenshot_png_b64())
        (OUT_DIR / "splash-light.png").write_bytes(png_light)

        # Reduced motion check
        tab.eval_js("document.documentElement.classList.add('motion-off');")
        tab.eval_js("var app = document.getElementById('app'); if(!document.querySelector('.ayar-splash')) app.innerHTML = '<div class=\"ayar-loader\" role=\"status\">' + splashMark() + '<span>در حال باز شدن دفتر…</span></div>';")
        tab.drain_events(0.4)
        rm_check = tab.eval_js(
            "(function(){\n"
            "  var sin = document.querySelector('.ayar-splash .splash-in');\n"
            "  var cs = sin ? window.getComputedStyle(sin) : {};\n"
            "  return { opacity: cs.opacity, display: cs.display };\n"
            "})()"
        )
        check("در حالت کاهش حرکت، نشان با شفافیت کامل (opacity: 1) و پابرجا می‌ماند",
              rm_check.get("opacity") == "1",
              "opacity: %s" % rm_check.get("opacity"))

        png_rm = base64.b64decode(tab.screenshot_png_b64())
        (OUT_DIR / "splash-reduced-motion.png").write_bytes(png_rm)


def test_overlay_ring_turns():
    """The full-screen splash: its ring has to actually TURN.

    Mohsen: «در لوگوی pwa در هنگام باز کردن برنامه کلاً متوقف هست. قبلاً بهتر
    بود اما الان هیچ حرکتی ندارد.» The orbit was declared on
    `.ayar-loader .ayar-ring` and the full-screen overlay is not inside a
    `.ayar-loader`, so it inherited the ring's look and none of its motion.
    Asked of the browser rather than of the stylesheet: is this element
    animating, and has it moved a moment later.
    """
    print("\n── حلقهٔ دور نشان، وقتی برنامه دارد باز می‌شود ─────────")
    from _cdp_driver import HeadlessChromium
    from _test_server_harness import IsolatedServer

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(393, 852)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(0.9)

        # The overlay markup is in the page from the first byte; put it back
        # if the app has already taken it down, and read the REAL element.
        got = tab.eval_js("""
          (function(){
            var sp = document.getElementById('ayarSplash');
            if(!sp){
              sp = document.createElement('div');
              sp.id = 'ayarSplash';
              sp.className = 'ayar-splash-overlay';
              sp.innerHTML = splashMark();
              document.body.appendChild(sp);
            }
            sp.removeAttribute('hidden');
            sp.style.display = '';
            document.body.classList.remove('ready');
            var ring = sp.querySelector('.ayar-ring');
            return {
              has: !!ring,
              names: ring ? ring.getAnimations().map(function(a){
                       return a.animationName; }) : [],
              running: ring ? ring.getAnimations().some(function(a){
                       return a.playState === 'running'; }) : false,
              t0: ring ? getComputedStyle(ring).transform : ''
            };
          })()""")
        check("حلقه‌ای دور نشانِ صفحهٔ شروع هست", got.get("has"), got)
        check("و انیمیشن مدار روی همان حلقه است",
              "ayarLoadOrbit" in (got.get("names") or []), got.get("names"))
        check("و همین حالا در حال چرخیدن است", got.get("running"), got)

        tab.drain_events(0.45)
        t1 = tab.eval_js(
            "getComputedStyle(document.querySelector"
            "('#ayarSplash .ayar-ring')).transform")
        check("و یک لحظه بعد واقعاً جای دیگری است",
              t1 != got.get("t0"), (got.get("t0"), t1))

        # It may not outlive the work it is reporting: the overlay is removed
        # from the document once the app is up, which is what makes an
        # `infinite` loop legitimate here at all.
        check("و وقتی برنامه آماده شد، کلاً از صفحه برداشته می‌شود",
              "ayarSplash" in PAGE.read_text(encoding="utf-8")
              and "removeChild(splash)" in PAGE.read_text(encoding="utf-8")
              .replace("splash.parentNode.removeChild(splash)",
                       "removeChild(splash)"))


def main():
    test_source()
    try:
        test_overlay_ring_turns()
    except Exception as e:
        print("  ! خطای اجرای مرورگر: %s" % e)
        BAD.append("ring_test_failed")
    try:
        test_browser()
    except Exception as e:
        print("  ! خطای اجرای مرورگر: %s" % e)
        BAD.append("browser_test_failed")
    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه آزمون‌های اسپلش با موفقیت پاس شدند\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
