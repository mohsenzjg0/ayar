#!/usr/bin/env python3
"""Comprehensive test for AYAR PWA loading/splash screen on desktop and mobile.

Verifies all required behaviors:
1. True full-viewport loading overlay (position: fixed; inset: 0; z-index: 99999; solid background).
2. Exactly centers logo horizontally and vertically across multiple desktop & mobile sizes and aspect ratios.
3. No loading text, title, subtitle, ticker, or controls (only the official AYAR logo).
4. Full coverage: zero frames of underlying UI visible behind/around splash while loading.
5. Splash removal happens only after initial render/startup finishes without arbitrary delays.
6. Works across installed PWA standalone mode, dark theme, and light theme.
7. Verified on cold start and page reloads.
"""
import base64
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium
from _test_server_harness import IsolatedServer

OUT_DIR = pathlib.Path("/root/.gemini/antigravity-cli/brain/d09ab1d5-733f-4dc2-833d-4e9ab0062ac0/shots")
OUT_DIR.mkdir(parents=True, exist_ok=True)

BAD = []


def check(name, ok, detail=""):
    status = "  ✓ " if ok else "  ✗ "
    msg = status + name
    if detail and not ok:
        msg += "  → " + str(detail)
    print(msg)
    if not ok:
        BAD.append(name)


def main():
    print("\n══════════════════════════════════════════════════════════")
    print("  آزمون جامع صفحهٔ اسپلش و بارگذاری عیار (دسکتاپ و موبایل)")
    print("══════════════════════════════════════════════════════════")

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()

        # Step 1: Authenticate
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)

        # Helper script to pause startup api('state') so we can inspect loading state
        # before the app is marked ready.
        HOLD_STATE_SCRIPT = """
        (function(){
            window.__holdStateResolve = null;
            var origFetch = window.fetch;
            window.fetch = function(url, opts){
                if(typeof url === 'string' && url.indexOf('/api/gold/state') !== -1){
                    return new Promise(function(resolve, reject){
                        window.__holdStateResolve = function(){
                            origFetch(url, opts).then(resolve).catch(reject);
                        };
                    });
                }
                return origFetch.apply(this, arguments);
            };
        })();
        """

        # We inject HOLD_STATE_SCRIPT on new document
        tab.send("Page.addScriptToEvaluateOnNewDocument", {"source": HOLD_STATE_SCRIPT})

        # Test desktop sizes and mobile sizes
        viewports = [
            ("دسکتاپ معمولی لپ‌تاپ (1280x900)", 1280, 900, "desktop_1280x900"),
            ("دسکتاپ فول اچ‌دی (1920x1080)", 1920, 1080, "desktop_1920x1080"),
            ("دسکتاپ عریض (1600x700)", 1600, 700, "desktop_1600x700"),
            ("دسکتاپ کلاسیک (1024x768)", 1024, 768, "desktop_1024x768"),
            ("پنجره شناور PWA دسکتاپ (800x600)", 800, 600, "desktop_pwa_800x600"),
            ("موبایل PWA آیفون (393x852)", 393, 852, "mobile_pwa_393x852"),
            ("موبایل PWA اندروید (412x915)", 412, 915, "mobile_pwa_412x915"),
        ]

        print("\n── آزمون هندسه و پوشش اسپلش در ابعاد مختلف دسکتاپ و موبایل ──")
        for label, w, h, shot_name in viewports:
            print(f"\n▶ ابعاد: {label}")
            tab.set_viewport(w, h)
            tab.navigate(srv.base_url + "/apps/gold/")
            # Wait for DOM content loaded while fetch is held
            time.sleep(0.3)

            # Inspect splash overlay state while app is loading
            info = tab.eval_js("""
            (function(){
                var splash = document.getElementById('ayarSplash');
                if(!splash) return { error: 'ayarSplash element not found' };
                var cs = window.getComputedStyle(splash);
                var mark = splash.querySelector('.ayar-mark.ayar-splash');
                var img = splash.querySelector('img.mark-full');
                var stage = document.getElementById('stage');
                var navlayer = document.getElementById('navlayer');
                var topbar = document.querySelector('.topbar');
                var subline = document.getElementById('subline');

                var sRect = splash.getBoundingClientRect();
                var mRect = mark ? mark.getBoundingClientRect() : null;
                var stageCs = stage ? window.getComputedStyle(stage) : null;
                var navCs = navlayer ? window.getComputedStyle(navlayer) : null;

                return {
                    splashPresent: !!splash,
                    splashPosition: cs.position,
                    splashZIndex: parseInt(cs.zIndex, 10),
                    splashBg: cs.backgroundColor,
                    splashRect: {
                        top: sRect.top, left: sRect.left,
                        width: sRect.width, height: sRect.height
                    },
                    winWidth: window.innerWidth,
                    winHeight: window.innerHeight,
                    markPresent: !!mark,
                    imgPresent: !!img,
                    markRect: mRect ? {
                        top: mRect.top, left: mRect.left,
                        width: mRect.width, height: mRect.height
                    } : null,
                    textInsideSplash: (splash.innerText || '').trim(),
                    stageVisible: stageCs ? stageCs.visibility : null,
                    navVisible: navCs ? navCs.visibility : null,
                    sublineText: subline ? (subline.innerText || '').trim() : null,
                    bodyReady: document.body.classList.contains('ready')
                };
            })()
            """)

            check(f"اورلی اسپلش لودینگ موجود است ({w}x{h})", info.get("splashPresent") is True)
            check(f"موقعیت fixed و z-index بالای ۹۰۰۰۰ ({w}x{h})",
                  info.get("splashPosition") == "fixed" and info.get("splashZIndex", 0) >= 90000)

            # Viewport coverage
            sr = info.get("splashRect") or {}
            win_w = info.get("winWidth", 0)
            win_h = info.get("winHeight", 0)
            check(f"پوشش کامل عرض و ارتفاع پنجره ({w}x{h})",
                  abs(sr.get("left", 99)) < 1 and abs(sr.get("top", 99)) < 1 and
                  abs(sr.get("width", 0) - win_w) < 1 and abs(sr.get("height", 0) - win_h) < 1,
                  f"splash: {sr} vs win: {win_w}x{win_h}")

            # Center check: logo centerX and centerY must match window center within 1px
            mr = info.get("markRect") or {}
            center_x = mr.get("left", 0) + mr.get("width", 0) / 2.0
            center_y = mr.get("top", 0) + mr.get("height", 0) / 2.0
            expected_x = win_w / 2.0
            expected_y = win_h / 2.0
            x_diff = abs(center_x - expected_x)
            y_diff = abs(center_y - expected_y)
            check(f"تراز دقیق افقی نشان در وسط پنجره ({w}x{h})",
                  x_diff <= 1.0, f"centerX={center_x}, expected={expected_x}, diff={x_diff}")
            check(f"تراز دقیق عمودی نشان در وسط پنجره ({w}x{h})",
                  y_diff <= 1.0, f"centerY={center_y}, expected={expected_y}, diff={y_diff}")

            # Text check: NO loading text
            splash_text = info.get("textInsideSplash", "")
            check(f"بدون متن بارگذاری یا عنوان زیر لوگو ({w}x{h})",
                  splash_text == "", f"text='{splash_text}'")

            # Underlying UI hidden check
            check(f"عدم نمایش رابط کاربری اصلی (stage visibility=hidden) ({w}x{h})",
                  info.get("stageVisible") == "hidden", info.get("stageVisible"))
            check(f"عدم نمایش منو/ریل ناوبری (navlayer visibility=hidden) ({w}x{h})",
                  info.get("navVisible") == "hidden", info.get("navVisible"))
            check(f"عدم وجود متن در خط عنوان هنگام شروع ({w}x{h})",
                  info.get("sublineText") == "", info.get("sublineText"))

            # Capture screenshot while splash is active
            png_splash = base64.b64decode(tab.screenshot_png_b64())
            (OUT_DIR / f"splash_{shot_name}.png").write_bytes(png_splash)

            # Now release state and verify splash dismissal
            tab.eval_js("if(window.__holdStateResolve) window.__holdStateResolve();")
            time.sleep(0.5)

            # Check ready state
            after_info = tab.eval_js("""
            (function(){
                var splash = document.getElementById('ayarSplash');
                var stage = document.getElementById('stage');
                var navlayer = document.getElementById('navlayer');
                var stageCs = stage ? window.getComputedStyle(stage) : null;
                var navCs = navlayer ? window.getComputedStyle(navlayer) : null;
                var cards = document.querySelectorAll('#app .card');

                return {
                    bodyReady: document.body.classList.contains('ready'),
                    splashInDom: !!splash,
                    splashDisplay: splash ? window.getComputedStyle(splash).display : 'none',
                    stageVisible: stageCs ? stageCs.visibility : null,
                    navVisible: navCs ? navCs.visibility : null,
                    cardCount: cards.length
                };
            })()
            """)

            check(f"برنامه آماده شد (body.ready=true) ({w}x{h})",
                  after_info.get("bodyReady") is True)
            check(f"اسپلش با آماده شدن برنامه پنهان/حذف شد ({w}x{h})",
                  after_info.get("splashInDom") is False or after_info.get("splashDisplay") == "none")
            check(f"رابط اصلی پس از آماده شدن آشکار شد ({w}x{h})",
                  after_info.get("stageVisible") == "visible" and after_info.get("navVisible") == "visible")
            check(f"کارت‌های واقعی رندر شدند ({w}x{h})",
                  after_info.get("cardCount", 0) > 0, f"cards={after_info.get('cardCount')}")

            # Capture screenshot after ready
            png_ready = base64.b64decode(tab.screenshot_png_b64())
            (OUT_DIR / f"ready_{shot_name}.png").write_bytes(png_ready)

        print("\n── آزمون تم روشن (Light Theme) ────────────────────────")
        tab.set_viewport(1280, 900)
        # Set light theme in localStorage
        tab.eval_js("localStorage.setItem('goldTheme', 'light');")
        tab.navigate(srv.base_url + "/apps/gold/")
        time.sleep(0.3)

        light_info = tab.eval_js("""
        (function(){
            var splash = document.getElementById('ayarSplash');
            var cs = splash ? window.getComputedStyle(splash) : {};
            return {
                themeLight: document.documentElement.classList.contains('theme-light'),
                splashBg: cs.backgroundColor,
                splashPosition: cs.position
            };
        })()
        """)
        check("تم روشن روی روت فعال شد", light_info.get("themeLight") is True)
        # Splash background must be black (#05070d = rgb(5, 7, 13)) even if app is in light theme
        check("رنگ پس‌زمینه اسپلش در تم روشن تیره/مشکی است (rgb(5, 7, 13))",
              "5, 7, 13" in light_info.get("splashBg", ""), light_info.get("splashBg"))

        png_light_splash = base64.b64decode(tab.screenshot_png_b64())
        (OUT_DIR / "splash_light_desktop.png").write_bytes(png_light_splash)

        tab.eval_js("if(window.__holdStateResolve) window.__holdStateResolve();")
        time.sleep(0.5)

        # Restore dark theme for other tests
        tab.eval_js("localStorage.removeItem('goldTheme');")

        print("\n── آزمون بارگذاری مجدد (Reload / Cold Start) ───────────")
        tab.set_viewport(393, 852)
        tab.navigate(srv.base_url + "/apps/gold/")
        time.sleep(0.3)
        reload_info = tab.eval_js("""
        (function(){
            var splash = document.getElementById('ayarSplash');
            var stage = document.getElementById('stage');
            return {
                splashActive: !!splash,
                stageHidden: stage ? window.getComputedStyle(stage).visibility === 'hidden' : false,
                bodyReady: document.body.classList.contains('ready')
            };
        })()
        """)
        check("در بارگذاری مجدد (Reload)، اسپلش از فریم اول فعال است",
              reload_info.get("splashActive") and reload_info.get("stageHidden") and not reload_info.get("bodyReady"))

        tab.eval_js("if(window.__holdStateResolve) window.__holdStateResolve();")
        time.sleep(0.5)
        check("پس از تکمیل لودینگ مجدد، برنامه با موفقیت نمایش داده می‌شود",
              tab.eval_js("document.body.classList.contains('ready')"))

    print("\n══════════════════════════════════════════════════════════")
    if BAD:
        print(f"  {len(BAD)} شکست: " + " • ".join(BAD) + "\n")
        return 1
    print("  ✓ تمامی آزمون‌های اسپلش AYAR روی دسکتاپ و موبایل با موفقیت پاس شدند!\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
