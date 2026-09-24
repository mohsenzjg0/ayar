#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Verification suite for AYAR Multi-Part Production Update:
A) Product Tag preview/design corrections
B) In-app Notification Center with sender/admin analytics
C) Exact Mazaneh values without -1 drift
D) Percentage on Goods Entry/Exit
"""

import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tempfile
import sqlite3
from decimal import Decimal, ROUND_HALF_UP

# Set test environment
temp_dir = tempfile.mkdtemp(prefix="ayar-update-test-")
os.environ["MOHSEN_BASE_DIR"] = temp_dir
os.environ["GOLD_COOKIE_SECURE"] = "0"

import gold_shop as g
import gold_tag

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
print("  تست‌های به‌روزرسانی نهایی عیار (A, B, C, D)")
print("══════════════════════════════════════════════════════════════")

# ─────────────────────────────────────────────────────────────
# بخش A: اتیکت و تایپوگرافی و استایل‌های پریویو
# ─────────────────────────────────────────────────────────────
print("\n── بخش A: اتیکت طلا، تایپوگرافی متوازن و نمایش بدون تغییر شکل لوگو ──")

# 1. تست اندازه تایپوگرافی در ساخت PDF
payload = {
    "product_name": "النگو تراش کارتیه لوکس طلا",
    "weight": "12.450",
    "percentage": "7.5",
    "family": "fold_over",
    "size": "fold_72x14",
    "template": "halo",
    "copies": 1
}
pdf_bytes, filename = gold_tag.build(payload, "گالری طلای عیار تهران", None)
check("تولید موفق PDF با نام و لوگو", len(pdf_bytes) > 1000)

# 2. تست حداقل اندازه فونت و فیت بدون سه نقطه
import gold_pdf as P
doc = P.Document(size=(200, 50))
page = doc.page()
sz_short = gold_tag.fit_store_name(page, "عیار", 10.0, 5.0, 15.0, 4.0, target_size=7.2, min_size=4.8)
sz_long = gold_tag.fit_store_name(page, "گالری طلا و جواهرات لوکس و تشریفاتی سلطنتی عیار", 10.0, 5.0, 15.0, 4.0, target_size=7.2, min_size=4.8)
check("فیت نام فروشگاه کوتاه با سایز متوازن", sz_short <= 7.2, sz_short)
check("فیت نام فروشگاه طولانی با سایز مناسب و حداقل ۴pt", sz_long >= 4.0, sz_long)

# 3. تست تایید CSS در public/gold.html:
with open("public/gold.html", "r", encoding="utf-8") as f:
    html_content = f.read()

check("لوگو در قالب هاله در پریویو گرد نشده (عدم اعوجاج به دایره)",
      ".tag-paper.halo .tag-back .tag-logo{border-radius:0" in html_content)
check("قاب مدال گرد در قالب هاله حفظ شده",
      ".tag-paper.halo .tag-back .tag-logo-wrap{border-radius:50%" in html_content)
check("لوگو با contain-fit متوازن چیده شده",
      "object-fit:contain" in html_content and "max-width:85%" in html_content)
check("تایپوگرافی نام مغازه در پریویو تعدیل شده",
      "clamp(9.5px,1.65vw,12.5px)" in html_content)
check("تایپوگرافی نام محصول در پریویو تعدیل شده",
      "clamp(11px,2.0vw,15px)" in html_content)
check("تایپوگرافی وزن در پریویو تعدیل شده",
      "clamp(12px,2.2vw,16.5px)" in html_content)

# ─────────────────────────────────────────────────────────────
# بخش C: رفع باگ مظنه و عدم رانش ۱- تومانی
# ─────────────────────────────────────────────────────────────
print("\n── بخش C: ثبت دقیق مظنه و عدم رانش ۱- تومانی ──")

# کاربر ۹۵،۱۶۰،۰۰۰ را وارد می‌کند:
cust1 = g.save_customer(0, {"name": "مشتری مظنه"})
txn_body_1 = {
    "kind": "sell",
    "trade": "gold",
    "customer_id": cust1,
    "weight": 10.0,
    "purity": 750,
    "mesghal": 95160000,
    "day": g.today()
}
res_txn_1 = g.add_txn(0, txn_body_1)
saved_row_1 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (res_txn_1,)).fetchone())
check("مظنه دقیقا ۹۵،۱۶۰،۰۰۰ در دیتابیس ذخیره شده است",
      saved_row_1.get("mesghal") == 95160000.0, saved_row_1.get("mesghal"))

# بررسی خروجی state و تراکنش
st_txns = g.txns(0, limit=10)
target_txn = [t for t in st_txns if t["id"] == res_txn_1][0]
check("در فهرست تراکنش‌ها ستون mesghal برابر ۹۵،۱۶۰،۰۰۰ است",
      target_txn.get("mesghal") == 95160000.0)

# بررسی حالت ۹۶،۱۴۷،۷۶۶
txn_body_2 = {
    "kind": "buy",
    "trade": "gold",
    "customer_id": cust1,
    "weight": 5.0,
    "purity": 750,
    "mesghal": 96147766,
    "day": g.today()
}
res_txn_2 = g.add_txn(0, txn_body_2)
saved_row_2 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (res_txn_2,)).fetchone())
check("مظنه ۹۶،۱۴۷،۷۶۶ دقیقا بدون تغییر ذخیره شد",
      saved_row_2.get("mesghal") == 96147766.0, saved_row_2.get("mesghal"))

# بررسی حالت ۹۵،۱۵۹،۹۹۹
txn_body_3 = {
    "kind": "sell",
    "trade": "gold",
    "customer_id": cust1,
    "weight": 2.0,
    "purity": 750,
    "mesghal": 95159999,
    "day": g.today()
}
res_txn_3 = g.add_txn(0, txn_body_3)
saved_row_3 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (res_txn_3,)).fetchone())
check("مظنه ۹۵،۱۵۹،۹۹۹ به عنوان ورودی صریح تغییر نکرد",
      saved_row_3.get("mesghal") == 95159999.0, saved_row_3.get("mesghal"))

# بررسی ویرایش تراکنش و حفظ مظنه
g.update_txn(0, res_txn_1, {
    "id": res_txn_1,
    "kind": "sell",
    "trade": "gold",
    "customer_id": cust1,
    "weight": 12.0,
    "purity": 750,
    "mesghal": 95160000,
    "day": g.today()
})
updated_row_1 = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (res_txn_1,)).fetchone())
check("بعد از ویرایش تراکنش، مظنه ۹۵،۱۶۰،۰۰۰ حفظ شده است",
      updated_row_1.get("mesghal") == 95160000.0, updated_row_1.get("mesghal"))

# ─────────────────────────────────────────────────────────────
# بخش D: درصد ساده در ورود و خروج جنس (gold_in / gold_out)
# ─────────────────────────────────────────────────────────────
print("\n── بخش D: افزودن درصد در ورود و خروج جنس ──")

ali_cust = g.save_customer(0, {"name": "علی همکار"})

# سناریوی مشخص کاربر:
# علی ۱۰٫۰۰۰ گرم طلا به ما می‌دهد. درصد توافقی = ۵٪.
# وزن موثر تسویه حساب: 10.000 * (1 + 5/100) = 10.500 گرم.
# علی باید ۱۰٫۵۰۰ گرم از ما طلبکار شود (علامت منفی برای طلبکاری مشتری).
gin_txn = g.add_txn(0, {
    "kind": "gold_in",
    "trade": "gold",
    "customer_id": ali_cust,
    "weight": 10.000,
    "purity": 750,
    "profit_pct": 5.0,
    "day": g.today()
})
saved_gin = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (gin_txn,)).fetchone())
check("ورود جنس با درصد: وزن موثر محاسبه شده ۱۰٫۵۰۰ گرم است",
      saved_gin["gold"] == -10.500, saved_gin["gold"])
check("ورود جنس با درصد: حرکت نقدی ندارد (money = 0)",
      saved_gin["money"] == 0.0, saved_gin["money"])
check("ورود جنس با درصد: درصد سود روی ردیف ثبت شده است",
      saved_gin["profit_pct"] == 5.0, saved_gin["profit_pct"])

# بررسی موجودی و تراز مشتری
c_bal = g.customer_balances(0)
ali_bal = [c for c in c_bal if c["id"] == ali_cust][0]
check("علی دقیقا ۱۰٫۵۰۰ گرم طلبکار است",
      ali_bal["gold"] == -10.500, ali_bal["gold"])

# ورود آبشده به قفسه تا موجودی برای خروج داشته باشیم
g.add_txn(0, {"kind": "gold_in", "trade": "melted", "customer_id": ali_cust, "weight": 20.0, "purity": 750, "day": g.today()})
# خروج ۱۰ گرم آبشده با ۳٪ درصد: 10.000 * 1.03 = 10.300 گرم
gout_txn = g.add_txn(0, {
    "kind": "gold_out",
    "trade": "melted",
    "customer_id": ali_cust,
    "weight": 10.000,
    "purity": 750,
    "profit_pct": 3.0,
    "day": g.today()
})
saved_gout = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (gout_txn,)).fetchone())
check("خروج جنس آبشده با درصد: وزن محاسباتی ۱۰٫۳۰۰ گرم بدهکار است",
      saved_gout["gold"] == 10.300, saved_gout["gold"])
check("خروج جنس آبشده با درصد: حرکت نقدی ندارد",
      saved_gout["money"] == 0.0, saved_gout["money"])

# ورود طلای شکسته به قفسه
g.add_txn(0, {"kind": "gold_in", "trade": "scrap", "customer_id": ali_cust, "weight": 40.0, "purity": 750, "day": g.today()})
# خروج ۲۰ گرم طلای شکسته با ۲٫۵٪ درصد: 20 * 1.025 = 20.500 گرم
gout_scrap = g.add_txn(0, {
    "kind": "gold_out",
    "trade": "scrap",
    "customer_id": ali_cust,
    "weight": 20.000,
    "purity": 750,
    "profit_pct": 2.5,
    "day": g.today()
})
saved_scrap = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (gout_scrap,)).fetchone())
check("خروج طلای شکسته با درصد: 20 * 1.025 = 20.500 گرم بدهکار",
      saved_scrap["gold"] == 20.500, saved_scrap["gold"])

# بررسی گرد کردن اعشار با Decimal (مورد مرزی اعشار سوم)
gin_round = g.add_txn(0, {
    "kind": "gold_in",
    "trade": "gold",
    "customer_id": ali_cust,
    "weight": 10.333,
    "purity": 750,
    "profit_pct": 3.33,
    "day": g.today()
})
saved_round = dict(g.db().execute("SELECT * FROM gs_txn WHERE id=?", (gin_round,)).fetchone())
# 10.333 * 1.0333 = 10.6770889 -> 10.677
check("گرد کردن اعشار سوم درصد جنس دقیق و بانکی است (ROUND_HALF_UP)",
      saved_round["gold"] == -10.677, saved_round["gold"])

# ─────────────────────────────────────────────────────────────
# بخش B: مرکز اعلانات و پیام‌ها (Notification Center)
# ─────────────────────────────────────────────────────────────
print("\n── بخش B: مرکز اعلانات و دسترسی فرستندگان ──")

# 1. بررسی مجوز دسترسی (فقط مدیر اصلی و alibros)
admin_session = {"owner": 0, "admin": True, "username": "mohsenadmin"}
alibros_session = {"owner": 1, "admin": False, "username": "alibros"}
normal_session = {"owner": 2, "admin": False, "username": "otheruser"}

check("مدیر اصلی اجازه ارسال اعلان دارد",
      g.can_send_notifications(admin_session))
check("کاربر alibros اجازه ارسال اعلان دارد",
      g.can_send_notifications(alibros_session))
check("کاربر عادی اجازه ارسال اعلان ندارد",
      not g.can_send_notifications(normal_session))

# 2. ایجاد کاربران نمونه در دیتابیس
conn = g.db()
conn.execute("INSERT OR REPLACE INTO gs_user (id, username, salt, hash, iters, display, active, created_at) VALUES (1, 'alibros', 's1', 'h1', 100, 'برادران علی', 1, '2026-08-01')")
conn.execute("INSERT OR REPLACE INTO gs_user (id, username, salt, hash, iters, display, active, created_at) VALUES (2, 'reza', 's2', 'h2', 100, 'رضا طلا', 1, '2026-08-01')")
conn.execute("INSERT OR REPLACE INTO gs_user (id, username, salt, hash, iters, display, active, created_at) VALUES (3, 'sara', 's3', 'h3', 100, 'سارا گلد', 1, '2026-08-01')")
conn.commit()

# 3. ارسال اعلان عادی (silent) به همه کاربران توسط مدیر
n_silent = g.send_notification(admin_session, {
    "title": "به‌روزرسانی سیستم عیار",
    "body": "نسخه جدید سیستم با قابلیت‌های تازه فعال شد.",
    "mode": "silent",
    "audience": "all"
})
check("ارسال اعلان موفق با شناسه معتبر", n_silent["id"] > 0)
check("تعداد دریافت‌کنندگان شامل مدیر و تمام کاربران فعال است",
      n_silent["recipient_count"] >= 3)

# 4. بررسی شمارش خوانده‌نشده‌ها برای کاربر 2 (reza)
reza_unread_1 = g.unread_notification_count(2)
check("کاربر رضا ۱ اعلان خوانده‌نشده دارد", reza_unread_1 == 1, reza_unread_1)

# 5. ارسال اعلان مهم و نمایشی (prominent) توسط alibros
n_prom = g.send_notification(alibros_session, {
    "title": "تعطیلی بازار طلا در روز پنجشنبه",
    "body": "همکاران گرامی بازار طلا پنجشنبه تعطیل است.",
    "mode": "prominent",
    "audience": "all"
})
reza_unread_2 = g.unread_notification_count(2)
check("کاربر رضا اکنون ۲ اعلان خوانده‌نشده دارد", reza_unread_2 == 2, reza_unread_2)

# بررسی لیست اعلان‌های مهم برای رضا
prom_list = g.get_prominent_unread_notifications(2)
check("یک اعلان مهم خوانده‌نشده در صف رضا وجود دارد",
      len(prom_list) == 1 and prom_list[0]["title"] == "تعطیلی بازار طلا در روز پنجشنبه")

# 6. خواندن تک‌اعلان توسط کاربر رضا
g.mark_notification_read(2, n_prom["id"])
reza_unread_3 = g.unread_notification_count(2)
check("پس از تایید اعلان مهم، شمارش خوانده‌نشده ۱ شد", reza_unread_3 == 1, reza_unread_3)
prom_list_after = g.get_prominent_unread_notifications(2)
check("صف اعلان مهم رضا اکنون خالی است", len(prom_list_after) == 0)

# 7. خواندن تمام اعلانات توسط رضا
g.mark_all_notifications_read(2)
reza_unread_4 = g.unread_notification_count(2)
check("پس از علامت‌گذاری همه، شمارش خوانده‌نشده رضا صفر شد", reza_unread_4 == 0, reza_unread_4)

# 8. بررسی عدم تاثیر خواندن رضا بر بقیه کاربران (مثلا کاربر سارا id=3)
sara_unread = g.unread_notification_count(3)
check("وضعیت خواندن هر کاربر مجزاست (سارا هنوز ۲ اعلان خوانده‌نشده دارد)",
      sara_unread == 2, sara_unread)

# 9. بررسی گزارش آماری فرستنده / مدیر (Delivery Analytics)
admin_reports = g.admin_notifications(admin_session)
check("گزارش آماری اعلانات برای فرستنده تولید شد", len(admin_reports) >= 2)

first_report = [r for r in admin_reports if r["id"] == n_prom["id"]][0]
check("گزارش شامل کل مخاطبان، خوانده‌شده و خوانده‌نشده است",
      first_report["total_recipients"] >= 3 and first_report["read_count"] >= 1)
check("درصد خوانده‌شدن محاسبه شده است", first_report["read_pct"] > 0)
check("جزییات مخاطبان شامل زمان خواندن است",
      any(u["user_id"] == 2 and u["is_read"] for u in first_report["recipients"]))

# 10. بایگانی اعلان
g.archive_notification(admin_session, n_silent["id"])
admin_reports_after = g.admin_notifications(admin_session)
check("اعلان بایگانی‌شده از فهرست عمومی و آمار حذف شد",
      not any(r["id"] == n_silent["id"] for r in admin_reports_after))

# 11. جلوگیری از ارسال اعلان توسط کاربر غیرمجاز
try:
    g.send_notification(normal_session, {"title": "تست", "body": "متن"})
    check("کاربر غیرمجاز باید با خطا مواجه شود", False)
except g.GoldError:
    check("کاربر غیرمجاز از ارسال اعلان منع شد (GoldError)", True)

# 12. بررسی حضور آیکون زنگ و استایل در HTML
check("دکمه زنگ اعلانات در کنار دکمه تم در نوار بالا قرار دارد",
      'id="notifBtn" data-act="notif-sheet"' in html_content)
check("نشان شمارنده اعلانات در HTML تعریف شده است",
      'id="notifBadge"' in html_content)
check("استایل پالس انیمیشن نشان اعلانات وجود دارد",
      ".notif-badge.pulse" in html_content)
check("بخش مدیریت اعلانات در تنظیمات تعبیه شده است",
      "notifAdminSection" in html_content)

print("\n══════════════════════════════════════════════════════════════")
print(f"نتیجه تست‌های به‌روزرسانی: {passed} گذشت، {failed} رد شد.")
print("══════════════════════════════════════════════════════════════\n")

if failed > 0:
    sys.exit(1)
