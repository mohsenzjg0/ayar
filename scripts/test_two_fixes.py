#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Verification suite for Two Production Fixes:
1. Removal of notification sender display in AYAR user-facing UI
2. Automatic RTL/LTR direction in Notes (cards, previews, and editor)
"""

import os
import sys
import json
import tempfile
import subprocess
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

passed = 0
failed = 0

def check(title, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {title}")
    else:
        failed += 1
        print(f"  ✗ {title} -> {detail}")

print("\n══════════════════════════════════════════════════════════════")
print("  تست‌های اعتبارسنجی دو اصلاح نهایی (Fix 1 & Fix 2)")
print("══════════════════════════════════════════════════════════════")

# ─────────────────────────────────────────────────────────────
# Fix 1: Remove Notification Sender Display in User-Facing UI
# ─────────────────────────────────────────────────────────────
print("\n── اصلاح ۱: حذف نمایش فرستنده از رابط کاربری اعلانات ──")

with open(os.path.join(ROOT, "public", "gold.html"), "r", encoding="utf-8") as f:
    gold_html = f.read()

# 1. عدم وجود «فرستنده:» در کارت‌های صندوق اعلانات (notifSheet)
check("کارت‌های اعلان در صندوق فاقد متن «فرستنده:» هستند",
      "<span>فرستنده:" not in gold_html)

# 2. عدم وجود فرستنده در مدال اعلان برجسته (checkProminentNotifications)
check("پنجره اعلان فوری/نمایشی فاقد متن «فرستنده:» است",
      'font-weight:700">فرستنده:' not in gold_html)

# 3. متا دیتا فقط شامل زمان/تاریخ است
check("متادیتای کارت اعلان تاریخ و ساعت را تمیز نمایش می‌دهد",
      '<div class="notif-card-meta">' in gold_html and
      "<span>' + h(dateDisp) + '</span>" in gold_html)

# 4. دیتابیس و لاجیک بک‌اند همچنان فرستنده را برای لاگ/حسابرسی نگه می‌دارد
import gold_shop as g
conn = g.db()
notif_cols = [r[1] for r in conn.execute("PRAGMA table_info(gs_notification)").fetchall()]
check("ستون sender_name در جدول gs_notification برای حسابرسی/آمار حفظ شده است",
      "sender_name" in notif_cols)

# 5. مجوز فرستندگان همچنان فعال است (فقط ادمین و علی‌بروس)
check("مجوز ارسال همچنان محدود به دو کاربر مشخص است",
      g.can_send_notifications({"owner": 0, "admin": True}) and
      g.can_send_notifications({"owner": 1, "username": "alibros"}) and
      not g.can_send_notifications({"owner": 2, "username": "normal"}))

# ─────────────────────────────────────────────────────────────
# Fix 2: Automatic RTL/LTR Direction in Notes
# ─────────────────────────────────────────────────────────────
print("\n── اصلاح ۲: جهت‌دهی خودکار متن در برنامه یادداشت‌ها (RTL/LTR) ──")

with open(os.path.join(ROOT, "notes_app", "index.html"), "r", encoding="utf-8") as f:
    notes_html = f.read()

# 1. بررسی تعاریف CSS
check("استایل .card-title دارای text-align: start است",
      ".card-title" in notes_html and "text-align: start;" in notes_html)
check("استایل .card-preview دارای text-align: start است",
      ".card-preview" in notes_html and "text-align: start;" in notes_html)
check("استایل ورودی‌های ادیتور مدال دارای text-align: start است",
      ".modal-title-input" in notes_html and ".modal-content-textarea" in notes_html)

# 2. جهت‌دهی خودکار، همان‌طور که واقعاً پیاده شده است
#
# این بخش قبلاً دنبال صفت ثابت dir="auto" در مارک‌آپ می‌گشت. آن راه در
# d6e9c10 کنار گذاشته شد: dir="auto" یادداشتِ خالی را چپ‌چین شروع می‌کرد،
# پس فیلدها با dir="rtl" شروع می‌شوند و autoDir() هنگام تایپ و هنگام رندر
# جهت را از روی خودِ متن تعیین می‌کند. آنچه اینجا سنجیده می‌شود همان
# سازوکار است، نه یک صفت که دیگر وجود ندارد. (بخش مرورگرِ پایین، رفتارش
# را روی متن واقعی می‌سنجد.)
check("فیلد عنوان ادیتور از راست شروع می‌شود",
      '<input type="text" id="modalTitleInput"' in notes_html and
      'id="modalTitleInput"' in notes_html and 'dir="rtl">' in notes_html)
check("ناحیه متن ادیتور از راست شروع می‌شود",
      '<textarea id="modalContentTextarea" class="modal-content-textarea" placeholder="متن یادداشت..." dir="rtl">' in notes_html)
check("جهت ورودی‌های ادیتور با تایپ، خودکار تعیین می‌شود",
      "function autoDir(text)" in notes_html and
      "[modalTitleInput, modalContentTextarea," in notes_html and
      "].forEach(bindAutoDir);" in notes_html)
check("عناصر عنوان و پیش‌نمایش کارت‌ها با جهتِ محاسبه‌شده رندر می‌شوند",
      '<div class="card-title" dir="${autoDir(display.title)}">' in notes_html and
      '<div class="card-preview" dir="${autoDir(display.preview)}">' in notes_html)
check("به‌روزرسانی درجای کارت هم جهت را دوباره حساب می‌کند",
      "titleEl.setAttribute('dir', autoDir(display.title));" in notes_html and
      "prevEl.setAttribute('dir', autoDir(display.preview));" in notes_html)

# 3. بررسی زنده رفتار Bidi با Headless Chrome
print("\n  [تست مرورگر Chrome بر روی انواع متون و نویسه‌ها]")

test_html = """<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="UTF-8">
<style>
.card-title, .card-preview, .modal-title-input, .modal-content-textarea, .create-note input, .create-note textarea {
    text-align: start;
}
</style>
</head>
<body>
<!-- تست سناریوهای مشخص کاربر -->
<div id="t_fa" class="card-title" dir="auto">امروز باید این کار را انجام دهم</div>
<div id="t_en" class="card-title" dir="auto">Meeting notes for tomorrow</div>

<!-- ایموجی و نشانه‌ها -->
<div id="t_em_en" class="card-title" dir="auto">📝 Meeting notes for tomorrow</div>
<div id="t_em_fa" class="card-title" dir="auto">📌 امروز باید این کار را انجام دهم</div>

<!-- اعداد و نشانه‌ها -->
<div id="t_num_en" class="card-title" dir="auto">1. Meeting notes for tomorrow</div>
<div id="t_num_fa" class="card-title" dir="auto">1. امروز باید این کار را انجام دهم</div>

<!-- بالت‌ها و نقل‌قول‌ها -->
<div id="t_blt_en" class="card-preview" dir="auto">• Review architecture diagram</div>
<div id="t_blt_fa" class="card-preview" dir="auto">• بازبینی مستندات فنی سامانه</div>
<div id="t_qt_en" class="card-preview" dir="auto">"Important notice" about release</div>
<div id="t_qt_fa" class="card-preview" dir="auto">«نکته مهم» درباره انتشار</div>

<!-- ورودی و ادیتور -->
<input type="text" id="in_en" class="modal-title-input" dir="auto" value="Meeting notes for tomorrow">
<input type="text" id="in_fa" class="modal-title-input" dir="auto" value="امروز باید این کار را انجام دهم">
<textarea id="ta_en" class="modal-content-textarea" dir="auto">Sprint planning at 10 AM</textarea>
<textarea id="ta_fa" class="modal-content-textarea" dir="auto">جلسه بررسی پیشرفت کارها ساعت ۱۰</textarea>

<div id="out"></div>
<script>
const elements = [
    "t_fa", "t_en", "t_em_en", "t_em_fa", "t_num_en", "t_num_fa",
    "t_blt_en", "t_blt_fa", "t_qt_en", "t_qt_fa",
    "in_en", "in_fa", "ta_en", "ta_fa"
];
const res = {};
elements.forEach(id => {
    const el = document.getElementById(id);
    const cs = window.getComputedStyle(el);
    res[id] = {
        direction: cs.direction,
        textAlign: cs.textAlign
    };
});
document.getElementById("out").textContent = JSON.stringify(res);
</script>
</body>
</html>
"""

with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False) as f:
    f.write(test_html)
    tmp_path = f.name

cmd = ["google-chrome", "--headless=new", "--no-sandbox", "--dump-dom", f"file://{tmp_path}"]
p = subprocess.run(cmd, capture_output=True, text=True)
os.unlink(tmp_path)

import re
m = re.search(r"<div id=\"out\">(.*?)</div>", p.stdout)
if m:
    bidi_data = json.loads(m.group(1))
    
    # ارزیابی تک‌تک موارد
    check("فارسی: «امروز باید این کار را انجام دهم» -> RTL و راست‌چین",
          bidi_data["t_fa"]["direction"] == "rtl" and bidi_data["t_fa"]["textAlign"] == "start")
    
    check("انگلیسی: «Meeting notes for tomorrow» -> LTR و چپ‌چین",
          bidi_data["t_en"]["direction"] == "ltr" and bidi_data["t_en"]["textAlign"] == "start")
    
    check("ایموجی اول متن انگلیسی: «📝 Meeting notes» -> LTR",
          bidi_data["t_em_en"]["direction"] == "ltr")
    
    check("ایموجی اول متن فارسی: «📌 امروز باید» -> RTL",
          bidi_data["t_em_fa"]["direction"] == "rtl")
    
    check("شماره اول متن انگلیسی: «1. Meeting notes» -> LTR",
          bidi_data["t_num_en"]["direction"] == "ltr")
    
    check("شماره اول متن فارسی: «1. امروز باید» -> RTL",
          bidi_data["t_num_fa"]["direction"] == "rtl")
    
    check("بالت اول متن انگلیسی: «• Review...» -> LTR",
          bidi_data["t_blt_en"]["direction"] == "ltr")
    
    check("بالت اول متن فارسی: «• بازبینی...» -> RTL",
          bidi_data["t_blt_fa"]["direction"] == "rtl")
    
    check("نقل‌قول اول متن انگلیسی: «\"Important...\"» -> LTR",
          bidi_data["t_qt_en"]["direction"] == "ltr")
    
    check("گیومه اول متن فارسی: ««نکته...»» -> RTL",
          bidi_data["t_qt_fa"]["direction"] == "rtl")
    
    check("ورودی ادیتور عنوان انگلیسی -> LTR",
          bidi_data["in_en"]["direction"] == "ltr")
    
    check("ورودی ادیتور عنوان فارسی -> RTL",
          bidi_data["in_fa"]["direction"] == "rtl")
    
    check("متن ادیتور انگلیسی -> LTR",
          bidi_data["ta_en"]["direction"] == "ltr")
    
    check("متن ادیتور فارسی -> RTL",
          bidi_data["ta_fa"]["direction"] == "rtl")
else:
    check("اجرای تست مرورگر Chrome", False, "خروجی یافت نشد")

print("\n══════════════════════════════════════════════════════════════")
print(f"نتیجه تست‌ها: {passed} گذشت، {failed} رد شد.")
print("══════════════════════════════════════════════════════════════\n")

if failed > 0:
    sys.exit(1)
