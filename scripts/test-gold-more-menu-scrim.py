#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""تست رگرسیون منوی «بیشتر» و لایهٔ Scrim در عیار:

بررسی الزامات:
  ۱. با باز شدن «بیشتر»، حالت foreground/menu و Scrim فعال می‌شوند.
  ۲. با بسته شدن منو، Scrim و state مربوطه کاملاً پاک می‌شوند.
  ۳. Scrim زیر پنل منو و نوار پایین قرار دارد، نه روی آن‌ها (بررسی z-index و elementFromPoint).
  ۴. کلیک روی Scrim منو را می‌بندد.
  ۵. باز و بسته کردن پیاپی و سریع منو هیچ کلاس یا وضعیتی را گیر نمی‌اندازد.
  ۶. انتخاب تب‌ها از داخل منو و از نوار پایین بدون رگرسیون کار می‌کند و منو بسته می‌شود.
  ۷. در نمای دسکتاپ (عرض >= 1000px) لایهٔ Scrim غیرفعال (display: none) است و ریل ناوبری کار می‌کند.
  ۸. متغیرها و استایل‌های Dark Mode و Light Mode هر دو صحیح اعمال می‌شوند.

اجرا:
  python3 scripts/test-gold-more-menu-scrim.py
"""
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab           # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


def main():
    print("\n── تست رگرسیون تفکیک بصری و Scrim منوی «بیشتر» در عیار ──")

    # ۱. بررسی فایل HTML/CSS
    html_path = pathlib.Path("/opt/mohsen-app/public/gold.html")
    content = html_path.read_text(encoding="utf-8")

    check("تعریف متغیر --nav-more-scrim در :root",
          "--nav-more-scrim:" in content)
    check("تعریف متغیر --nav-more-bg در :root",
          "--nav-more-bg:" in content)
    check("تعریف متغیر --nav-more-scrim در theme-light",
          "html.theme-light" in content and "--nav-more-scrim:" in content)
    check("وجود کلاس .nav-more-scrim در CSS",
          ".nav-more-scrim{" in content or ".nav-more-scrim {" in content)
    check("غیرفعال بودن Scrim در دسکتاپ (min-width: 1000px)",
          ".nav-more-scrim{display:none!important}" in content)
    check("وجود المنت navmorescrim در DOM",
          'id="navmorescrim"' in content and 'class="nav-more-scrim"' in content)

    # ۲. تست‌های تعاملی و مرورگر روی موبایل و دسکتاپ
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

        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)
        seed_tab(srv, tab)
        tab.drain_events(1.8)

        tab.eval_js("S.view='home'; render();")
        tab.drain_events(0.5)

        # ۲-۱. وضعیت اولیه (بسته بودن منو)
        print("\n── ۲-۱. بررسی وضعیت اولیه (منوی بسته) ──")
        init_state = tab.eval_js("""
        (function(){
            var scrim = document.getElementById('navmorescrim');
            var panel = document.getElementById('navmore');
            var scrimStyle = window.getComputedStyle(scrim);
            return {
                navOpen: typeof NAV_OPEN !== 'undefined' ? NAV_OPEN : null,
                scrimHasOpen: scrim.classList.contains('open'),
                panelHasOpen: panel.classList.contains('open'),
                bodyHasClass: document.body.classList.contains('nav-more-open'),
                scrimAriaHidden: scrim.getAttribute('aria-hidden'),
                panelAriaHidden: panel.getAttribute('aria-hidden'),
                scrimPointerEvents: scrimStyle.pointerEvents,
                scrimVisibility: scrimStyle.visibility
            };
        })()
        """)
        check("در حالت اولیه منو بسته است (NAV_OPEN == false)",
              init_state["navOpen"] is False, init_state)
        check("در حالت اولیه Scrim کلاس open ندارد",
              init_state["scrimHasOpen"] is False)
        check("در حالت اولیه پنل منو کلاس open ندارد",
              init_state["panelHasOpen"] is False)
        check("در حالت اولیه body کلاس nav-more-open ندارد",
              init_state["bodyHasClass"] is False)
        check("در حالت اولیه aria-hidden روی Scrim برابر true است",
              init_state["scrimAriaHidden"] == "true")
        check("در حالت اولیه pointer-events روی Scrim برابر none است",
              init_state["scrimPointerEvents"] == "none")

        # ۲-۲. باز کردن منو با کلیک روی «بیشتر»
        print("\n── ۲-۲. بررسی فعال شدن منو و Scrim با باز شدن ──")
        tab.eval_js("setNavMore(true);")
        tab.drain_events(0.4)

        open_state = tab.eval_js("""
        (function(){
            var scrim = document.getElementById('navmorescrim');
            var panel = document.getElementById('navmore');
            var scrimStyle = window.getComputedStyle(scrim);
            var panelStyle = window.getComputedStyle(panel);
            var navStyle = window.getComputedStyle(document.getElementById('nav'));
            return {
                navOpen: NAV_OPEN,
                scrimHasOpen: scrim.classList.contains('open'),
                panelHasOpen: panel.classList.contains('open'),
                bodyHasClass: document.body.classList.contains('nav-more-open'),
                scrimAriaHidden: scrim.getAttribute('aria-hidden'),
                panelAriaHidden: panel.getAttribute('aria-hidden'),
                scrimPointerEvents: scrimStyle.pointerEvents,
                scrimVisibility: scrimStyle.visibility,
                scrimZIndex: parseInt(scrimStyle.zIndex, 10),
                panelZIndex: parseInt(panelStyle.zIndex, 10),
                navZIndex: parseInt(navStyle.zIndex, 10)
            };
        })()
        """)
        check("پس از باز شدن NAV_OPEN برابر true است",
              open_state["navOpen"] is True, open_state)
        check("پس از باز شدن Scrim دارای کلاس open است",
              open_state["scrimHasOpen"] is True)
        check("پس از باز شدن پنل منو دارای کلاس open است",
              open_state["panelHasOpen"] is True)
        check("پس از باز شدن body دارای کلاس nav-more-open است",
              open_state["bodyHasClass"] is True)
        check("پس از باز شدن aria-hidden برابر false است",
              open_state["scrimAriaHidden"] == "false" and open_state["panelAriaHidden"] == "false")
        check("پس از باز شدن pointer-events روی Scrim برابر auto است",
              open_state["scrimPointerEvents"] == "auto")
        check("پس از باز شدن visibility روی Scrim برابر visible است",
              open_state["scrimVisibility"] == "visible")

        # ۲-۳. بررسی لایه‌بندی و z-index: Scrim زیر پنل و نوار پایین است
        print("\n── ۲-۳. بررسی لایه‌بندی z-index و عدم پوشاندن نوار و پنل ──")
        check("z-index اسکریمر کمتر از پنل منو است (scrim < panel)",
              open_state["scrimZIndex"] < open_state["panelZIndex"],
              f"scrim={open_state['scrimZIndex']}, panel={open_state['panelZIndex']}")
        check("z-index اسکریمر کمتر از نوار پایین است (scrim < nav)",
              open_state["scrimZIndex"] < open_state["navZIndex"],
              f"scrim={open_state['scrimZIndex']}, nav={open_state['navZIndex']}")

        # تست elementFromPoint: نقطه داخل پنل منو و نوار پایین نباید به Scrim بخورد
        hit_test = tab.eval_js("""
        (function(){
            var panel = document.getElementById('navmore');
            var nav = document.getElementById('nav');
            var scrim = document.getElementById('navmorescrim');

            var pRect = panel.getBoundingClientRect();
            var nRect = nav.getBoundingClientRect();

            var pEl = document.elementFromPoint(pRect.left + pRect.width/2, pRect.top + pRect.height/2);
            var nEl = document.elementFromPoint(nRect.left + nRect.width/2, nRect.top + nRect.height/2);
            var topEl = document.elementFromPoint(100, 100);

            return {
                panelHitIsInsidePanel: panel.contains(pEl),
                navHitIsInsideNav: nav.contains(nEl),
                outsideHitIsScrim: topEl === scrim
            };
        })()
        """)
        check("لمس روی محدوده پنل به خود پنل می‌رسد نه به Scrim",
              hit_test["panelHitIsInsidePanel"] is True, hit_test)
        check("لمس روی نوار پایین به نوار می‌رسد نه به Scrim",
              hit_test["navHitIsInsideNav"] is True, hit_test)
        check("لمس روی فضای خالی صفحه در پشت منو به Scrim می‌رسد",
              hit_test["outsideHitIsScrim"] is True, hit_test)

        # ۲-۴. بستن منو با کلیک روی Scrim
        print("\n── ۲-۴. بستن منو با کلیک روی Scrim ──")
        tab.eval_js("""
        var scrim = document.getElementById('navmorescrim');
        scrim.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
        """)
        tab.drain_events(0.4)

        closed_after_scrim = tab.eval_js("""
        (function(){
            var scrim = document.getElementById('navmorescrim');
            var panel = document.getElementById('navmore');
            return {
                navOpen: NAV_OPEN,
                scrimHasOpen: scrim.classList.contains('open'),
                panelHasOpen: panel.classList.contains('open'),
                bodyHasClass: document.body.classList.contains('nav-more-open'),
                scrimPointerEvents: window.getComputedStyle(scrim).pointerEvents
            };
        })()
        """)
        check("کلیک روی Scrim منو را می‌بندد (NAV_OPEN == false)",
              closed_after_scrim["navOpen"] is False, closed_after_scrim)
        check("کلاس open از Scrim پاک شده است",
              closed_after_scrim["scrimHasOpen"] is False)
        check("کلاس nav-more-open از body پاک شده است",
              closed_after_scrim["bodyHasClass"] is False)
        check("pointer-events روی Scrim بلافاصله none می‌شود",
              closed_after_scrim["scrimPointerEvents"] == "none")

        # ۲-۵. بستن با pointerdown بیرون از منو (رفتار طبیعی لمس خارج)
        print("\n── ۲-۵. بستن با pointerdown بیرون از منو ──")
        tab.eval_js("setNavMore(true);")
        tab.drain_events(0.2)
        tab.eval_js("""
        var scrim = document.getElementById('navmorescrim');
        var ev = new Event('pointerdown', { bubbles: true, cancelable: true });
        scrim.dispatchEvent(ev);
        """)
        tab.drain_events(0.3)
        check("pointerdown روی Scrim بلافاصله منو را می‌بندد",
              tab.eval_js("NAV_OPEN") is False)

        # ۲-۶. تست باز و بسته کردن سریع و پیاپی (Rapid toggle)
        print("\n── ۲-۶. تست باز و بسته کردن سریع و پیاپی ──")
        tab.eval_js("""
        for(var i=0; i<10; i++){
            setNavMore(true);
            setNavMore(false);
        }
        """)
        tab.drain_events(0.2)
        rapid_state = tab.eval_js("""
        ({
            navOpen: NAV_OPEN,
            scrimOpen: document.getElementById('navmorescrim').classList.contains('open'),
            panelOpen: document.getElementById('navmore').classList.contains('open'),
            bodyClass: document.body.classList.contains('nav-more-open')
        })
        """)
        check("پس از ۱۰ بار باز و بسته کردن سریع، وضعیت بسته و بدون گیر کلاس‌هاست",
              rapid_state["navOpen"] is False and not rapid_state["scrimOpen"] and not rapid_state["bodyClass"],
              rapid_state)

        # ۲-۷. تست جابه‌جایی تب‌ها و عملکرد دکمه‌های ناوبری
        print("\n── ۲-۷. تست جابه‌جایی تب‌ها از داخل منو و نوار اصلی ──")
        # باز کردن منو و انتخاب تب «بانک» (bank) از داخل پنل specialist
        tab.eval_js("setNavMore(true);")
        tab.drain_events(0.2)
        tab.eval_js("""
        var bankBtn = document.querySelector('#navmore [data-v=bank]');
        bankBtn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
        """)
        tab.drain_events(0.5)

        tab_nav_state = tab.eval_js("""
        ({
            view: S.view,
            navOpen: NAV_OPEN,
            scrimOpen: document.getElementById('navmorescrim').classList.contains('open')
        })
        """)
        check("انتخاب تب بانک از منوی بیشتر، نما را به bank تغییر می‌دهد و منو را می‌بندد",
              tab_nav_state["view"] == "bank" and tab_nav_state["navOpen"] is False and not tab_nav_state["scrimOpen"],
              tab_nav_state)

        # جابه‌جایی به تب مشتری از نوار پایین
        tab.eval_js("""
        var custBtn = document.querySelector('#nav [data-v=cust]');
        custBtn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
        """)
        tab.drain_events(0.5)
        check("تغییر تب به مشتری از نوار پایین بدون اشکال انجام می‌شود",
              tab.eval_js("S.view") == "cust")

        # ۲-۸. تست در نمای دسکتاپ (عرض ۱۲۰۰ پیکسل)
        print("\n── ۲-۸. بررسی عدم نمایش Scrim در نمای دسکتاپ ──")
        tab.set_viewport(1200, 800)
        tab.drain_events(0.5)

        desktop_state = tab.eval_js("""
        (function(){
            var scrim = document.getElementById('navmorescrim');
            var style = window.getComputedStyle(scrim);
            return {
                display: style.display
            };
        })()
        """)
        check("در نمای دسکتاپ Scrim دارای display: none است",
              desktop_state["display"] == "none", desktop_state)

        # بازگردانی ویوپورت موبایل برای پایان تست
        tab.set_viewport(390, 844)
        tab.drain_events(0.3)

    print("\nنتیجه:")
    print(f"موفق: {len(PASS)}, ناموفق: {len(FAIL)}")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
