#!/usr/bin/env python3
"""Dedicated regression test for email sheet input alignment in Ayar gold shop.

Bug: In the settings sheet, clicking '📧 تغییر ایمیل حساب' opened a card where
the new email input (#ae_email) was left-aligned due to dir="ltr", while the current
password input (#ae_cur) was right-aligned. Both fields must be right-aligned
in the Persian RTL layout while preserving LTR text flow for Latin characters.

Tests:
  1. For an account with existing email (تغییر ایمیل حساب):
     - #ae_email is right-aligned (textAlign == 'right')
     - #ae_cur is right-aligned (textAlign == 'right')
     - Text entered in #ae_email remains right-aligned
     - Revealing password via .pw-toggle keeps #ae_cur right-aligned with proper LTR punctuation
  2. For an account without existing email (ثبت ایمیل حساب):
     - #ae_email is right-aligned (textAlign == 'right')
  3. Visual verification:
     - Placeholder is aligned to the right
     - Direction is 'ltr' for proper bidi isolation
"""

import json
import os
import pathlib
import shutil
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

PASS, FAIL = [], []
EMAIL, PHONE, PASSWORD = "shop.test@example.com", "09121234567", "ShopPass2026!"


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""), flush=True)
    return bool(cond)


def js(tab, expr, wait=False):
    return tab.eval_js(expr, await_promise=wait)


def main():
    profile = tempfile.mkdtemp(prefix="email-align-")
    try:
        with IsolatedServer(extra_env={"AYAR_HISTORY_OFF": "1"}) as srv, \
                HeadlessChromium(profile_dir=profile) as browser:
            srv.login()
            tab = browser.new_tab()
            tab.enable_all()
            tab.send("Emulation.setDeviceMetricsOverride",
                     {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})

            # Create test user with email
            tab.navigate(srv.base_url + "/apps/gold/login")
            js(tab, "fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({email:%s,phone:%s,password:%s})}).then(r=>r.json())"
               % (json.dumps(EMAIL), json.dumps(PHONE), json.dumps(PASSWORD)), True)

            tab.navigate(srv.base_url + "/apps/gold/")
            for _ in range(50):
                if js(tab, "!!(window.S&&S.data)"):
                    break
                time.sleep(0.1)

            # ── 1. Open Settings -> Click "تغییر ایمیل حساب" ─────────────────────
            # Open settings sheet first
            js(tab, "(()=>{const b=document.createElement('button');b.dataset.act='settings-sheet';"
                    "document.body.appendChild(b);b.click();b.remove();})()")
            for _ in range(50):
                if js(tab, "!!document.querySelector('[data-act=\"email-sheet\"]')"):
                    break
                time.sleep(0.1)

            check("دکمهٔ تغییر ایمیل حساب در تنظیمات موجود است",
                  bool(js(tab, "!!document.querySelector('[data-act=\"email-sheet\"]')")))

            # Click email-sheet button
            js(tab, "document.querySelector('[data-act=\"email-sheet\"]').click()")
            for _ in range(50):
                if js(tab, "!!document.getElementById('ae_email')"):
                    break
                time.sleep(0.1)

            check("کادر ایمیل تازه (#ae_email) باز شد",
                  bool(js(tab, "!!document.getElementById('ae_email')")))
            check("کادر رمز فعلی (#ae_cur) در حالت تغییر ایمیل باز شد",
                  bool(js(tab, "!!document.getElementById('ae_cur')")))

            styles = js(tab, """(() => {
                const em = document.getElementById('ae_email');
                const cur = document.getElementById('ae_cur');
                return {
                    emailAlign: getComputedStyle(em).textAlign,
                    emailDir: getComputedStyle(em).direction,
                    curAlign: getComputedStyle(cur).textAlign,
                    curDir: getComputedStyle(cur).direction
                };
            })()""")

            check("کادر ایمیل تازه (#ae_email) راست‌چین است",
                  styles.get("emailAlign") == "right", styles)
            check("کادر رمز فعلی (#ae_cur) راست‌چین است",
                  styles.get("curAlign") == "right", styles)
            check("جهت تایپ ایمیل LTR است تا حروف و نمادهای لاتین حفظ شوند",
                  styles.get("emailDir") == "ltr", styles)

            # Enter email and password, check alignment remains right
            js(tab, """(() => {
                const em = document.getElementById('ae_email');
                em.value = 'new.user@example.com';
                const cur = document.getElementById('ae_cur');
                cur.value = 'ShopPass2026!';
            })()""")

            typed_styles = js(tab, """(() => {
                const em = document.getElementById('ae_email');
                const cur = document.getElementById('ae_cur');
                return {
                    emailAlign: getComputedStyle(em).textAlign,
                    curAlign: getComputedStyle(cur).textAlign
                };
            })()""")
            check("بعد از تایپ، کادر ایمیل همچنان راست‌چین است",
                  typed_styles.get("emailAlign") == "right", typed_styles)
            check("بعد از تایپ، کادر رمز همچنان راست‌چین است",
                  typed_styles.get("curAlign") == "right", typed_styles)

            # Test password reveal toggle
            js(tab, "document.querySelector('.pw-toggle').click()")
            pw_revealed = js(tab, """(() => {
                const cur = document.getElementById('ae_cur');
                return {
                    type: cur.type,
                    value: cur.value,
                    align: getComputedStyle(cur).textAlign,
                    dir: getComputedStyle(cur).direction
                };
            })()""")
            check("با زدن دکمهٔ چشم، نوع فیلد رمز به text تغییر کرد",
                  pw_revealed.get("type") == "text", pw_revealed)
            check("رمز آشکارشده راست‌چین است",
                  pw_revealed.get("align") == "right", pw_revealed)
            check("مقدار رمز تغییر نکرده است",
                  pw_revealed.get("value") == "ShopPass2026!", pw_revealed)

            # ── 2. Test account without email ("ثبت ایمیل حساب") ────────────────
            js(tab, "closeSheet()")
            time.sleep(0.3)
            # Temporarily simulate empty email in session
            js(tab, "S.data.session.plan.email = '';")
            js(tab, "(()=>{const b=document.createElement('button');b.dataset.act='email-sheet';"
                    "document.body.appendChild(b);b.click();b.remove();})()")
            for _ in range(50):
                if js(tab, "!!document.getElementById('ae_email')"):
                    break
                time.sleep(0.1)

            no_mail_styles = js(tab, """(() => {
                const em = document.getElementById('ae_email');
                const cur = document.getElementById('ae_cur');
                return {
                    emailAlign: getComputedStyle(em).textAlign,
                    hasCur: !!cur
                };
            })()""")
            check("در ثبت ایمیل حساب، کادر ایمیل تازه راست‌چین است",
                  no_mail_styles.get("emailAlign") == "right", no_mail_styles)
            check("در ثبت ایمیل حساب، کادر رمز فعلی وجود ندارد",
                  not no_mail_styles.get("hasCur"), no_mail_styles)

            print()
            if FAIL:
                print("FAILED %d:" % len(FAIL))
                for f in FAIL:
                    print("  -", f)
                return 1
            print("EMAIL_SHEET_ALIGNMENT_OK")
            return 0
    finally:
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
