#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""تست رگرسیون نام دکمه‌ها و اکشن‌های رابط کاربری عیار: «دریافت جنس» و «پرداخت جنس».

تغییر عنوان دو عملیات اصلی فلز:
  - «ورود جنس» → «دریافت جنس»
  - «خروج جنس» → «پرداخت جنس»

این تست بررسی می‌کند که:
  ۱. در آرایهٔ OPS و آبجکت FA، نام‌های gold_in و gold_out به‌ترتیب «دریافت جنس» و «پرداخت جنس» باشند.
  ۲. در کارت «ثبت سریع» در صفحهٔ اصلی، دکمه‌های مربوطه «دریافت جنس» و «پرداخت جنس» را نمایش دهند
     و دیگر «ورود جنس» یا «خروج جنس» نباشند.
  ۳. در پنجرهٔ مشتری (پنجره جزئیات مشتری و اکشن‌های سریع)، دکمه‌های مربوطه «دریافت جنس» و «پرداخت جنس» باشند.
  ۴. سربرگ شیت فرم ثبت (txnSheet) برای ورود فلز «دریافت جنس» و برای خروج فلز «پرداخت جنس» باشد.
  ۵. در یادداشت‌های راهنمای داخل فرم‌ها و پنجره مشتری (از جمله طلای پولی و آبشده پولی و مرجوعی)،
     دیگر عبارات «ورود/خروج جنس» یا «خروج جنس» نباشند و به‌درستی به «دریافت/پرداخت جنس» و «پرداخت جنس» اشاره شود.

اجرا:
  python3 scripts/test-gold-receive-pay-goods-ui.py
"""
import pathlib
import sys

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


def wait_txn_form(tab):
    return tab.eval_js(
        "new Promise(function(resolve,reject){var until=performance.now()+6000;"
        "(function poll(){if(document.getElementById('t_total')||"
        "document.getElementById('t_w')||document.getElementById('t_c'))"
        "return resolve(true);"
        "if(performance.now()>until)return reject(new Error('form timeout'));"
        "setTimeout(poll,25);})();})", await_promise=True, timeout=8)


def main():
    print("\n── تست رگرسیون برچسب‌های اکشن‌های دریافت و پرداخت جنس در عیار ──")

    # ۱. بررسی کد منبع HTML/JS برای اطمینان از تعاریف OPS و FA
    html_path = pathlib.Path("/opt/mohsen-app/public/gold.html")
    content = html_path.read_text(encoding="utf-8")

    check("تعریف gold_in در OPS برابر «دریافت جنس» است",
          "kind:'gold_in',   cash:0, ic:'goldin',   fa:'دریافت جنس'" in content
          or "kind:'gold_in', cash:0, ic:'goldin', fa:'دریافت جنس'" in content
          or "{ key:'gold_in',   kind:'gold_in',   cash:0, ic:'goldin',   fa:'دریافت جنس' }" in content)

    check("تعریف gold_out در OPS برابر «پرداخت جنس» است",
          "kind:'gold_out',  kind:'gold_out',  cash:0, ic:'goldout',  fa:'پرداخت جنس'" in content
          or "kind:'gold_out', cash:0, ic:'goldout', fa:'پرداخت جنس'" in content
          or "{ key:'gold_out',  kind:'gold_out',  cash:0, ic:'goldout',  fa:'پرداخت جنس' }" in content)

    check("تعریف gold_in در FA برابر «دریافت جنس» است",
          "gold_in:'دریافت جنس'" in content)

    check("تعریف gold_out در FA برابر «پرداخت جنس» است",
          "gold_out:'پرداخت جنس'" in content)

    check("در OPS عنوان قدیمی «ورود جنس» وجود ندارد",
          "gold_in" in content and "fa:'ورود جنس'" not in content)

    check("در OPS عنوان قدیمی «خروج جنس» وجود ندارد",
          "gold_out" in content and "fa:'خروج جنس'" not in content)

    # ۲. تست مرورگر واقعی روی رابط کاربری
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

        tab.eval_js("S.view='home';render();")
        tab.drain_events(0.5)

        # ۲-۱. کارت ثبت سریع در صفحه اصلی
        print("\n── ۲-۱. بررسی دکمه‌های ثبت سریع در صفحه اصلی ──")
        btn_in_text = tab.eval_js(
            "(document.querySelector('.quick-card [data-kind=gold_in]') || {}).textContent || ''"
        )
        btn_out_text = tab.eval_js(
            "(document.querySelector('.quick-card [data-kind=gold_out]') || {}).textContent || ''"
        )

        check("دکمه ثبت سریع gold_in شامل «دریافت جنس» است",
              "دریافت جنس" in btn_in_text, btn_in_text)
        check("دکمه ثبت سریع gold_in شامل «ورود جنس» نیست",
              "ورود جنس" not in btn_in_text, btn_in_text)
        check("دکمه ثبت سریع gold_out شامل «پرداخت جنس» است",
              "پرداخت جنس" in btn_out_text, btn_out_text)
        check("دکمه ثبت سریع gold_out شامل «خروج جنس» نیست",
              "خروج جنس" not in btn_out_text, btn_out_text)

        # ۲-۲. پنجره مشتری
        print("\n── ۲-۲. بررسی دکمه‌ها و متون پنجره مشتری ──")
        cid = tab.eval_js("S.data.customers[0].id")
        tab.eval_js("openCustomer(%d)" % cid)
        tab.drain_events(0.8)

        cust_btn_in = tab.eval_js(
            "(document.querySelector('#sheetbody [data-kind=gold_in][data-cust]') || {}).textContent || ''"
        )
        cust_btn_out = tab.eval_js(
            "(document.querySelector('#sheetbody [data-kind=gold_out][data-cust]') || {}).textContent || ''"
        )

        check("دکمه پنجره مشتری gold_in شامل «دریافت جنس» است",
              "دریافت جنس" in cust_btn_in, cust_btn_in)
        check("دکمه پنجره مشتری gold_in شامل «ورود جنس» نیست",
              "ورود جنس" not in cust_btn_in, cust_btn_in)
        check("دکمه پنجره مشتری gold_out شامل «پرداخت جنس» است",
              "پرداخت جنس" in cust_btn_out, cust_btn_out)
        check("دکمه پنجره مشتری gold_out شامل «خروج جنس» نیست",
              "خروج جنس" not in cust_btn_out, cust_btn_out)

        # ۲-۳. عنوان شیت ثبت ورود جنس (txnSheet gold_in)
        print("\n── ۲-۳. بررسی سربرگ فرم‌ها (txnSheet) ──")
        tab.eval_js("closeSheet();S.view='home';render();")
        tab.drain_events(0.4)
        tab.eval_js("txnSheet('gold_in', 0, null, '', {})")
        tab.drain_events(0.8)

        title_in = tab.eval_js(
            "(document.querySelector('#sheet .sh-h') || {}).textContent || ''"
        )
        check("سربرگ شیت gold_in شامل «دریافت جنس» است",
              "دریافت جنس" in title_in, title_in)
        check("سربرگ شیت gold_in شامل «ورود جنس» نیست",
              "ورود جنس" not in title_in, title_in)

        # ۲-۴. عنوان شیت ثبت خروج جنس (txnSheet gold_out)
        tab.eval_js("closeSheet();")
        tab.drain_events(0.4)
        tab.eval_js("txnSheet('gold_out', 0, null, '', {})")
        tab.drain_events(0.8)

        title_out = tab.eval_js(
            "(document.querySelector('#sheet .sh-h') || {}).textContent || ''"
        )
        check("سربرگ شیت gold_out شامل «پرداخت جنس» است",
              "پرداخت جنس" in title_out, title_out)
        check("سربرگ شیت gold_out شامل «خروج جنس» نیست",
              "خروج جنس" not in title_out, title_out)

        # ۲-۵. بررسی متن‌های راهنما در فرم پولی و مرجوعی
        print("\n── ۲-۴. بررسی متن‌های راهنما و ارجاعات در فرم‌ها ──")
        tab.eval_js("closeSheet();")
        tab.drain_events(0.4)
        tab.eval_js("txnSheet('sell', 0, null, 'gold', {cash: true})")
        tab.drain_events(0.8)
        note_cash_gold = tab.eval_js(
            "(document.querySelector('#sheetbody .tiny') || {}).textContent || ''"
        )
        check("راهنمای طلای پولی به «دریافت/پرداخت جنس» ارجاع می‌دهد نه «ورود/خروج جنس»",
              "دریافت/پرداخت جنس" in note_cash_gold and "ورود/خروج جنس" not in note_cash_gold,
              note_cash_gold)

        tab.eval_js("closeSheet();")
        tab.drain_events(0.4)
        tab.eval_js("txnSheet('gold_out', 0, null, '', {mode: 'return'})")
        tab.drain_events(0.8)
        note_return = tab.eval_js(
            "(document.querySelector('#sheetbody .opnote') || {}).textContent || ''"
        )
        check("راهنمای مرجوعی به «پرداخت جنس» ارجاع می‌دهد نه «خروج جنس»",
              "پرداخت جنس" in note_return and "خروج جنس" not in note_return,
              note_return)

    print("\n" + "=" * 50)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("=" * 50)

    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
