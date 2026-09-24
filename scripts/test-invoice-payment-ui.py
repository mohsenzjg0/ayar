#!/usr/bin/env python3
"""Regression and visual verification test for invoice 24h timer & card/IBAN toggle.

Tests:
1. Timer font size and ring clearance:
   - Orb dimension is 136x136, ring r=58 (inner diameter ~110px).
   - Clock text (.ph-orb-core b.ph-clock) font-size is 22px (reduced from 26px).
   - Bounding rect of clock text for 24h countdown ('۲۴:۰۰:۰۰') fits inside circle ring without touching.
2. Card vs IBAN toggle selection:
   - When invoice has both card and IBAN:
     - cw-tabs (segmented toggle) is rendered with 'کارت به کارت' and 'شبا'.
     - Default selection shows card number, hides IBAN number.
     - Selecting IBAN (bill-cardway with 'iban') shows IBAN number, hides card number.
   - When invoice has only card:
     - No cw-tabs rendered.
     - Card number is shown directly.
   - When invoice has only IBAN:
     - No cw-tabs rendered.
     - IBAN number is shown directly.
3. Both mobile (cardPayHTML) and hub (hubCardPayHTML) implementations adhere to these rules.
4. Visual screenshots captured for visual confirmation.
"""
import base64
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _cdp_driver import HeadlessChromium

def save_screenshot(tab, filepath, clip=None):
    b64 = tab.screenshot_png_b64(clip=clip)
    pathlib.Path(filepath).write_bytes(base64.b64decode(b64))

SHOTS_DIR = pathlib.Path("/home/agent/.gemini/antigravity-cli/brain/144cbf81-1d79-4973-86e8-10b4b761f295/shots")
SHOTS_DIR.mkdir(parents=True, exist_ok=True)

GOLD_HTML_PATH = "/opt/mohsen-app/public/gold.html"

def check(name, ok, detail=""):
    mark = "  ✓ " if ok else "  ✗ "
    msg = mark + name
    if detail and not ok:
        msg += "  → " + str(detail)
    print(msg)
    if not ok:
        raise AssertionError(f"Check failed: {name}: {detail}")

def test_source_code_contract():
    print("\n--- 1. بررسی تعهدات کد (Source Contract) ---")
    content = pathlib.Path(GOLD_HTML_PATH).read_text(encoding="utf-8")
    
    check("تعریف استایل فونت کوچکتر برای شمارنده ساعت (.ph-orb-core b.ph-clock)",
          ".ph-orb-core b.ph-clock{font-size:22px;letter-spacing:.2px}" in content)
    
    check("تعریف استایل تب‌های روش پرداخت (.cw-tabs)",
          ".cw-tabs{" in content and ".cw-tab{" in content)
    
    check("وجود تابع کمکی cardWayDefault",
          "function cardWayDefault(" in content)
          
    check("وجود تابع کمکی cardWayTabs",
          "function cardWayTabs(" in content)
          
    check("هندلر رویداد bill-cardway برای سوئیچ آنی درجا (in-place toggle)",
          "if(a==='bill-cardway')" in content and "payBox.querySelector('.iv-copy.card')" in content)
          
    check("کلید cardWay در آبجکت اصلی BILL",
          "cardWay:''" in content)

    check("قیمت فاکتور فقط به تومان نمایش داده می‌شود و نوشتهٔ «برابر فلان تومان» حذف شده است",
          "<em>برابر" not in content and "<b>' + tomanFa(inv.pay_toman) + ' <i>تومان</i></b>" in content)

    check("کپی مبلغ بر حسب تومان است (مبلغ (تومان))",
          "copyRow('مبلغ (تومان)'" in content)

def test_browser_rendering_and_measurements():
    print("\n--- 2. بررسی مرورگر و اندازه‌گیری دقیق ابعاد (Browser CDP) ---")
    with HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1280, 900)
        tab.navigate(f"file://{GOLD_HTML_PATH}")
        time.sleep(1)

        # 1. Test 24h Clock Bounding Box and Ring Collision
        setup_invoice_js = """
        (() => {
            const mockInv = {
                id: 1001,
                status: 'open',
                method: 'card',
                plan: 'monthly',
                plan_fa: 'ماهانه',
                price_toman: 250000,
                pay_toman: 249000,
                window_seconds: 86400,
                expires_ts: Math.floor(Date.now() / 1000) + 86400,
                card: {
                    number: '6037997512345678',
                    grouped: '6037-9975-1234-5678',
                    iban: 'IR270560611828005118670601',
                    iban_grouped: 'IR27 0560 6118 2800 5118 6706 01',
                    holder: 'محسن ادینامزو',
                    bank: 'ملی'
                }
            };
            window._testInv = mockInv;
            window.BILL = window.BILL || {};
            window.BILL.inv = mockInv.id;
            window.BILL.current = mockInv;
            window.BILL.cardWay = 'card';

            // Insert a container into the page
            let container = document.getElementById('test-measure-container');
            if (!container) {
                container = document.createElement('div');
                container.id = 'test-measure-container';
                container.style.cssText = 'position:fixed;top:20px;left:20px;width:700px;background:#0d1117;color:#fff;padding:20px;z-index:99999;border:1px solid #333;border-radius:16px;';
                document.body.appendChild(container);
            }
            container.innerHTML = hubInvoiceBodyHTML(mockInv);
            return true;
        })()
        """
        tab.eval_js(setup_invoice_js)
        time.sleep(0.5)

        # Measure Orb, Ring, and Clock elements
        measure_js = """
        (() => {
            const orb = document.querySelector('.ph-orb');
            const ring = document.querySelector('.ph-orb .ring circle.fg');
            const clock = document.querySelector('.ph-orb-core b.ph-clock');
            const orbRect = orb.getBoundingClientRect();
            const clockRect = clock.getBoundingClientRect();
            const computedStyle = window.getComputedStyle(clock);

            // Ring circle inner radius calculation:
            // SVG viewBox is 132x132, cx=66, cy=66, r=58, stroke-width=6
            // In CSS, .ph-orb is 136x136 px, so scale is 136/132 = 1.0303
            // Outer stroke edge: (58 + 3) * (136/132) = 62.8 px from center
            // Inner stroke edge: (58 - 3) * (136/132) = 56.6 px from center
            // Inner diameter: 56.6 * 2 = 113.3 px
            const orbCenter = {
                x: orbRect.left + orbRect.width / 2,
                y: orbRect.top + orbRect.height / 2
            };

            // Calculate distance of clock corners from orb center
            const corners = [
                { x: clockRect.left, y: clockRect.top },
                { x: clockRect.right, y: clockRect.top },
                { x: clockRect.left, y: clockRect.bottom },
                { x: clockRect.right, y: clockRect.bottom }
            ];
            const maxCornerDist = Math.max(...corners.map(c => Math.hypot(c.x - orbCenter.x, c.y - orbCenter.y)));
            const innerRingRadius = 55 * (orbRect.width / 132); // conservative inner edge

            return {
                fontSize: computedStyle.fontSize,
                letterSpacing: computedStyle.letterSpacing,
                clockWidth: clockRect.width,
                clockHeight: clockRect.height,
                clockText: clock.textContent,
                orbWidth: orbRect.width,
                orbHeight: orbRect.height,
                maxCornerDist: maxCornerDist,
                innerRingRadius: innerRingRadius,
                clearance: innerRingRadius - maxCornerDist
            };
        })()
        """
        res = tab.eval_js(measure_js)
        check("اندازهٔ فونت شمارنده ۲۲ پیکسل است", res.get("fontSize") == "22px", res.get("fontSize"))
        check("متن شمارنده ۲۴ ساعته تشکیل شده است", ":" in res.get("clockText", ""), res.get("clockText"))
        check(f"متن شمارنده کاملاً داخل حلقه دایره قرار دارد (فاصله تا حلقه: {res.get('clearance'):.1f}px)",
              res.get("clearance", 0) > 0, f"clearance={res.get('clearance')}")

        # Screenshot of 24h countdown in circle
        shot_path_timer = str(SHOTS_DIR / "01_invoice_24h_timer_circle.png")
        save_screenshot(tab, shot_path_timer)
        check("اسکرین‌شات شمارنده ۲۴ ساعته ثبت شد", os.path.exists(shot_path_timer))

        # 2. Test Card vs IBAN Toggle (Hub mode)
        print("\n--- 3. بررسی عملکرد تب انتخابی کارت و شبا در نمای هاب (Hub Card/IBAN Toggle) ---")
        tab_check_js = """
        (() => {
            const container = document.getElementById('test-measure-container');
            const inv = window._testInv;
            window.BILL.cardWay = 'card';
            container.innerHTML = hubCardPayHTML(inv);

            const tabs = container.querySelectorAll('.cw-tab');
            const cardRow = container.querySelector('.iv-copy.card');
            const ibanRow = container.querySelector('.iv-copy.iban');

            return {
                tabCount: tabs.length,
                tab1Text: tabs[0] ? tabs[0].textContent : '',
                tab1On: tabs[0] ? tabs[0].classList.contains('on') : false,
                tab2Text: tabs[1] ? tabs[1].textContent : '',
                tab2On: tabs[1] ? tabs[1].classList.contains('on') : false,
                hasCardRow: !!cardRow,
                hasIbanRow: !!ibanRow,
                cardHidden: cardRow ? cardRow.classList.contains('cw-hide') : false,
                ibanHidden: ibanRow ? ibanRow.classList.contains('cw-hide') : false,
                cardNumber: cardRow ? cardRow.querySelector('b').textContent : null,
                hasBarabar: container.textContent.includes('برابر'),
                amountText: container.querySelector('.iv-amount b') ? container.querySelector('.iv-amount b').textContent : ''
            };
        })()
        """
        tab_res = tab.eval_js(tab_check_js)
        check("مبلغ فاکتور به تومان است", "تومان" in tab_res.get("amountText", ""))
        check("عبارت «برابر ... تومان» در فاکتور حذف شده است", tab_res.get("hasBarabar") is False)
        check("دو تب برای انتخاب روش پرداخت وجود دارد", tab_res.get("tabCount") == 2)
        check("تب اول کارت به کارت است و به صورت پیش‌فرض فعال است", tab_res.get("tab1On") is True)
        check("شماره کارت نمایش داده شده است", tab_res.get("hasCardRow") is True and not tab_res.get("cardHidden"))
        check("شماره شبا پنهان است (دارای cw-hide)", tab_res.get("ibanHidden") is True)

        # Screenshot of card mode
        shot_path_card = str(SHOTS_DIR / "02_hub_card_selected.png")
        save_screenshot(tab, shot_path_card)
        check("اسکرین‌شات حالت کارت به کارت ثبت شد", os.path.exists(shot_path_card))

        # Now simulate a real user click on IBAN tab
        tab_click_iban_js = """
        (() => {
            const container = document.getElementById('test-measure-container');
            const tabs = container.querySelectorAll('.cw-tab');
            // User clicks on IBAN tab
            tabs[1].click();

            const cardRow = container.querySelector('.iv-copy.card');
            const ibanRow = container.querySelector('.iv-copy.iban');

            return {
                billCardWay: window.BILL.cardWay,
                tab1On: tabs[0].classList.contains('on'),
                tab2On: tabs[1].classList.contains('on'),
                cardHidden: cardRow.classList.contains('cw-hide'),
                ibanHidden: ibanRow.classList.contains('cw-hide'),
                ibanNumber: ibanRow ? ibanRow.querySelector('b').textContent : null
            };
        })()
        """
        tab_iban_res = tab.eval_js(tab_click_iban_js)
        check("با کلیک کاربر، BILL.cardWay به iban تغییر یافت", tab_iban_res.get("billCardWay") == "iban")
        check("تب دوم (شبا) بعد از کلیک فعال شد", tab_iban_res.get("tab2On") is True and not tab_iban_res.get("tab1On"))
        check("شماره کارت پنهان شد (cw-hide فعال شد)", tab_iban_res.get("cardHidden") is True)
        check("شماره شبا نمایان شد (cw-hide حذف شد)", tab_iban_res.get("ibanHidden") is False)

        # Now click back on card tab
        tab_click_card_js = """
        (() => {
            const container = document.getElementById('test-measure-container');
            const tabs = container.querySelectorAll('.cw-tab');
            // User clicks on Card tab
            tabs[0].click();

            const cardRow = container.querySelector('.iv-copy.card');
            const ibanRow = container.querySelector('.iv-copy.iban');

            return {
                billCardWay: window.BILL.cardWay,
                tab1On: tabs[0].classList.contains('on'),
                tab2On: tabs[1].classList.contains('on'),
                cardHidden: cardRow.classList.contains('cw-hide'),
                ibanHidden: ibanRow.classList.contains('cw-hide')
            };
        })()
        """
        tab_card_again = tab.eval_js(tab_click_card_js)
        check("با کلیک مجدد روی کارت، سوئیچ آنی انجام شد",
              tab_card_again.get("billCardWay") == "card" and tab_card_again.get("tab1On") and not tab_card_again.get("cardHidden") and tab_card_again.get("ibanHidden"))

        # Switch to IBAN for screenshot
        tab.eval_js("document.querySelectorAll('#test-measure-container .cw-tab')[1].click()")
        shot_path_iban = str(SHOTS_DIR / "03_hub_iban_selected.png")
        save_screenshot(tab, shot_path_iban)
        check("اسکرین‌شات حالت شبا ثبت شد", os.path.exists(shot_path_iban))

        # 3. Test Mobile mode (cardPayHTML)
        print("\n--- 4. بررسی عملکرد تب انتخابی کارت و شبا در نمای موبایل (Mobile cardPayHTML) ---")
        tab.set_viewport(412, 915) # Pixel 7 mobile viewport
        time.sleep(0.3)

        mobile_test_js = """
        (() => {
            const container = document.getElementById('test-measure-container');
            container.style.width = '370px';
            const inv = window._testInv;
            
            // Mode A: Default Card
            window.BILL.cardWay = 'card';
            container.innerHTML = cardPayHTML(inv);
            const checkVis = (mode) => {
                const c = container.querySelector('.iv-copy.card');
                const i = container.querySelector('.iv-copy.iban');
                return {
                    hasTabs: !!container.querySelector('.cw-tabs'),
                    hasCard: !!c,
                    cardVis: c ? !c.classList.contains('cw-hide') : false,
                    hasIban: !!i,
                    ibanVis: i ? !i.classList.contains('cw-hide') : false
                };
            };

            // Mode A: Default Card
            window.BILL.cardWay = 'card';
            container.innerHTML = cardPayHTML(inv);
            const cardMode = checkVis('card');

            // Click IBAN tab live on mobile
            const tabs = container.querySelectorAll('.cw-tab');
            tabs[1].click();
            const ibanMode = checkVis('iban');

            // Mode C: Card only (no IBAN configured)
            const cardOnlyInv = { ...inv, card: { ...inv.card, iban: '' } };
            window.BILL.cardWay = '';
            container.innerHTML = cardPayHTML(cardOnlyInv);
            const cardOnlyMode = checkVis('cardOnly');

            // Mode D: IBAN only (no card configured)
            const ibanOnlyInv = { ...inv, card: { ...inv.card, number: '' } };
            window.BILL.cardWay = '';
            container.innerHTML = cardPayHTML(ibanOnlyInv);
            const ibanOnlyMode = checkVis('ibanOnly');

            return { cardMode, ibanMode, cardOnlyMode, ibanOnlyMode };
        })()
        """
        mob_res = tab.eval_js(mobile_test_js)
        check("موبایل: در حالت کارت، تب‌ها نمایش داده شده و فقط شماره کارت پیداست",
              mob_res["cardMode"]["hasTabs"] and mob_res["cardMode"]["cardVis"] and not mob_res["cardMode"]["ibanVis"])
        check("موبایل: با کلیک روی شبا، تب فوراً سوئیچ شده و فقط شماره شبا پیداست",
              mob_res["ibanMode"]["hasTabs"] and not mob_res["ibanMode"]["cardVis"] and mob_res["ibanMode"]["ibanVis"])
        check("موبایل: وقتی فقط کارت تنظیم شده باشد، تب نمایش داده نمی‌شود و کارت مستقیم می‌آید",
              not mob_res["cardOnlyMode"]["hasTabs"] and mob_res["cardOnlyMode"]["cardVis"])
        check("موبایل: وقتی فقط شبا تنظیم شده باشد، تب نمایش داده نمی‌شود و شبا مستقیم می‌آید",
              not mob_res["ibanOnlyMode"]["hasTabs"] and mob_res["ibanOnlyMode"]["ibanVis"])

        # Screenshot of mobile view
        shot_path_mobile = str(SHOTS_DIR / "04_mobile_invoice_card.png")
        save_screenshot(tab, shot_path_mobile)
        check("اسکرین‌شات نمای موبایل ثبت شد", os.path.exists(shot_path_mobile))

    print("\n══════════════════════════════════════════════════════════")
    print("  تمام آزمون‌های رگرسیون و بازرسی بصری با موفقیت پاس شدند! ✓")
    print("══════════════════════════════════════════════════════════\n")

if __name__ == "__main__":
    test_source_code_contract()
    test_browser_rendering_and_measurements()
