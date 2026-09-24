# حذف کامل سیستم «عیار» (حسابداری طلا)

این سیستم از اول موقتی ساخته شده. هر چیزی که دارد یا در فایل‌های مخصوص خودش
است، یا داخل بلوک‌هایی در `app.py` که با تگ `GOLD-SHOP-MODULE` علامت خورده‌اند.
هیچ جدولی به `data/mohsen.sqlite` اضافه نشده و هیچ فایل مشترکی تغییر ساختاری
نداده.

## حذف در سه قدم

```bash
cd /opt/mohsen-app

# ۱) فایل‌های مخصوص این سیستم
rm -f gold_shop.py gold_ai.py gold_pdf.py gold_receipt.py gold_tag.py gold_bot.py \
      gold_import.py gold_push.py ayar_billing.py ayar_billing_worker.py \
      scripts/test-ayar-billing.py scripts/test-ayar-billing-worker.py \
      scripts/test-gold-pro-billing-browser.py \
      public/gold.html \
      public/gold-login.html \
      public/gold-landing.html \
      scripts/test-gold-shop.py \
      scripts/test-gold-bot.py \
      scripts/test-gold-shop-browser.py \
      scripts/test-gold-ai.py \
      scripts/test-gold-ai-browser.py \
      scripts/shot-gold-ai.py \
      scripts/test-gold-import.py \
      scripts/test-gold-import-browser.py \
      scripts/test-gold-sheet-performance.py \
      scripts/test-gold-receipt.py \
      scripts/test-gold-tag.py \
      scripts/test-gold-push.py \
      scripts/test-gold-push-worker.py \
      scripts/shot-gold-push.py \
      scripts/test-gold-render.js \
      scripts/shot-gold-shop.py \
      scripts/shot-gold-accounts.py \
      scripts/make-gold-icon.py \
      scripts/_pdf_read.py \
      public/icons/ayar-192.png \
      public/icons/ayar-512.png \
      public/icons/ayar-apple-180.png \
      public/icons/ayar-favicon-32.png \
      public/icons/ayar-favicon-64.png \
      public/icons/ayar-mark.png \
      docs/GOLD-SHOP-REMOVAL.md
rm -rf gold-fonts

# ۲) پایگاه دادهٔ جداگانه‌اش (اگر قبلاً از دکمهٔ «پاک کردن کامل» استفاده نکردی)
rm -f data/gold-shop.sqlite data/gold-shop.sqlite-wal data/gold-shop.sqlite-shm

# فایل‌های نیمه‌کارهٔ «ورود اطلاعات از برنامهٔ قبلی». خودش هر ۶ ساعت جارو
# می‌شود، ولی اگر کسی وسط بارگذاری بوده ممکن است چیزی مانده باشد.
rm -rf data/gold-imports

# «خرید عیار پرو»: فایل پرداخت‌ها (قیمت، اعتبار، فاکتور، رسید) و عکس رسیدها.
# پیش از پاک کردن از این دو بکاپ بگیر — سابقهٔ پولی است که مغازه‌ها داده‌اند.
rm -f data/ayar-billing.sqlite data/ayar-billing.sqlite-wal \
      data/ayar-billing.sqlite-shm data/ayar-billing.sqlite.process-lock
rm -rf data/ayar-billing

# ۳) بلوک‌های نشان‌دار در app.py و Dockerfile
grep -n "GOLD-SHOP-MODULE" app.py Dockerfile
```

قدم سوم دستی است: هر بلوک بین `GOLD-SHOP-MODULE` و `/GOLD-SHOP-MODULE` را با
خود همان دو خط تگ پاک کن. هشت بلوک بیشتر نیست:

| کجا | چیست |
|---|---|
| `app.py` — بالای فایل، کنار بقیهٔ `import`ها | `import gold_shop` |
| `app.py` — صفحهٔ `/admin`، داخل `nav-grid` | کارت «عیار» در دسترسی سریع |
| `app.py` — `_handle_get` | یک `if` که مسیرها را به ماژول می‌دهد |
| `app.py` — `_handle_post` | یک `if` که `/api/gold/` را به ماژول می‌دهد |
| `app.py` — `__main__`، بعد از استارت ربات اصلی | استارت ربات خودِ عیار (`gold_bot.start()`) و زمان‌بندِ یادآوری شبانه (`gold_shop.start_reminder_scheduler()`) |
| `deploy/deploy.sh` — کنار بررسی‌های نحوی | یک خط `py_compile` برای فایل‌های همین ماژول |
| `app.py` — `_handle_post`، درست پیش از آن `if` | یک `if` برای `/api/gold/import/chunk` که بدنهٔ خام را می‌گیرد (`api_gold_import_chunk`) |
| `public/service-worker.js` — بلوک «Web Push» | اختیاری. این فایل مشترکِ همهٔ اپ‌هاست و آن بلوک عمومی نوشته شده؛ اگر عیار برود، هیچ‌کس اشتراک اعلان ندارد و آن کد هرگز اجرا نمی‌شود. فقط دو آدرس `/api/gold/push/...` در `pushApi` مالِ عیار است. |
| `Dockerfile` — کنار `COPY`ها | `COPY gold_shop.py gold_ai.py gold_pdf.py gold_receipt.py gold_tag.py gold_bot.py gold_import.py gold_push.py ./` و `COPY gold-fonts ./gold-fonts` |

### «خرید عیار پرو» — ردهای بیرون از ماژول

`ayar_billing.py` فقط درخواست‌ها را ثبت می‌کند؛ `ayar_billing_worker.py` کنار
ربات اصلی کیف پول می‌سازد، واریز را می‌خواند، رسید را به هوش مصنوعی می‌دهد و
به محسن پیام می‌فرستد. ردهایش:

| فایل | چیست |
|---|---|
| `telegram_bot.py` | `import ayar_billing_worker as _ayar_billing`، استارتش در `start()`، شاخهٔ `ayb:` در `handle_callback`، شرط گروه «پرداخت‌های عیار» در `_wallet_scan_one` (پیام «واریز جدید» تکراری نمی‌دهد)، ردیف `ayar_receipt` در `_GEMINI_FEATURES` و `_gemini_policy_attribution`، و `import sys` |
| `gemini_policy.py` / `gemini_intelligence.py` | `"ayar_receipt"` در بودجه و نوع کار |
| `app.py` — `_handle_post` | یک `if` برای `/api/gold/billing/receipt` (عکس رسید، بدنهٔ خام) |
| `ayar_web.py` | همان `if` برای درِ ayardevelop.com |
| `Dockerfile` / `deploy/deploy.sh` | `ayar_billing.py ayar_billing_worker.py` در `COPY` و `py_compile` |
| `ayar_features.json` | آپدیت‌های `pro_badge` و `pro_billing` |

کیف‌پول‌هایی که برای فاکتورها ساخته شده‌اند در ربات، گروه «پرداخت‌های عیار»،
می‌مانند؛ پول واقعی رویشان است و با حذف کد پاک نمی‌شوند.

### «عیار AI» — چهار رد کوچک بیرون از ماژول

`gold_ai.py` برای کلید و مدل، از همان روترِ ربات تلگرام استفاده می‌کند (به‌جای
یک استخر کلید دوم). این کار چهار رد بیرون از ماژول می‌گذارد؛ هیچ‌کدام اجباری
نیستند و اگر بمانند فقط یک ردیفِ بی‌مصرف در پیکربندی‌اند:

| فایل | چیست |
|---|---|
| `telegram_bot.py` | `("gold", "عیار AI", …)` در `_GEMINI_FEATURES`، ثابت `_GOLD_AI_MODEL`، شاخهٔ `gold` در `_gemini_default_route_raw`/`_gemini_default_route`، عضویتش در `_GEMINI_SINGLE_MODEL_PURPOSES` و یک سطر در `_gemini_policy_attribution` |
| `gemini_policy.py` | `"gold": 4` در `DEFAULT_BUDGETS` |
| `gemini_telemetry.py` | `"gold"` و `"gold_assistant"` در `_FEATURES` |
| `gemini_intelligence.py` | `"gold": CHAT_SIMPLE` در `PURPOSE_KIND` |

جدول‌هایش (`gs_ai_doc`، `gs_ai_chat`) داخل `data/gold-shop.sqlite` هستند و با
خود همان فایل می‌روند. هیچ عکسی هم ذخیره نمی‌شود.

دسترسی: هر حسابِ **فعال**. دورهٔ آزمایشیِ دو-حسابه در ۲۰۲۶-۰۹-۰۷ برداشته شد؛
تنها شرطِ باقی‌مانده همان کلیدِ «فعال/غیرفعال» در کنسول مدیر است.

> ربات خودِ عیار (@AyarDevelopBot) توکنش در `.env` است: `GOLD_BOT_TOKEN`.
> اگر آن خط نباشد ربات اصلاً بالا نمی‌آید و بقیهٔ سیستم بی‌خبر می‌ماند.

> نکته: `Dockerfile` فایل‌ها را اسم‌به‌اسم کپی می‌کند، نه با `COPY . .`. اگر
> این خط را اضافه نکنی، ایمیج ساخته می‌شود ولی موقع بالا آمدن
> `ModuleNotFoundError` می‌دهد — همان جایی که `deploy.sh` جلویش را می‌گیرد و
> کانتینر زنده را دست‌نخورده نگه می‌دارد.

بعدش:

```bash
python3 -m py_compile app.py && bash deploy/deploy.sh
```

## چطور مطمئن شوی چیزی جا نمانده

```bash
grep -rn "gold_shop\|gold_ai\|GOLD-SHOP\|/apps/gold\|/api/gold" --exclude-dir=.git .
```

اگر خروجی خالی بود، سیستم کامل رفته.

## چه چیزهایی را دست نزده (و چرا مهم است)

- **`data/mohsen.sqlite`** — هیچ جدولی اضافه نشده. تست
  `test-gold-shop.py` این را جداگانه چک می‌کند («هیچ جدولی به mohsen.sqlite
  اضافه نشده»). دلیلش فقط تمیزی نیست: آن فایل تک‌نویسنده است و کل سیستم روی
  آن صف می‌بندد، پس یک دفتر حسابداری که مدام می‌نویسد نباید داخلش باشد.
- **`public/` و استایل‌های هش‌دار** — هیچ فایل CSS/JS مشترکی عوض نشده. کل اپ
  در همان یک `public/gold.html` است، پس ماجرای «بعد از ویرایش باید دوباره هش
  بگیری وگرنه هیچ‌کس تغییر را نمی‌بیند» اصلاً پیش نمی‌آید.
- **آیکون‌ها** — شش فایل PNG در `public/icons/ayar-*.png` (طرح «عیار») که در
  لیست حذف بالا آمده‌اند. کاشی‌های PWA اگر نباشند fallback داخلی دارند؛ نشان
  شفاف رابط یک asset رسمی و الزامی است. برای
  ساختن دوباره‌شان از روی طرح اصلی و نشان شفاف:
  `python3 scripts/make-gold-icon.py <tile> public/icons <transparent-mark>`.
  فایل باینری بعدی `gold-fonts/` است (وزیرمتن، مجوز SIL OFL) و آن هم
  چاره‌ای نداشت: یک PDF باید فونتش را با خودش ببرد، وگرنه رسید روی هر دستگاهی
  که فونت فارسی نصب ندارد مربع‌مربع باز می‌شود. `gold_pdf.py` برای هر رسید فقط
  همان حروفی را که واقعاً چاپ شده‌اند جدا می‌کند، پس فایل خروجی حدود ۳۰ کیلوبایت
  می‌ماند. این پوشه هم فقط مال همین ماژول است و با `rm -rf gold-fonts` می‌رود.
- **هیچ کتابخانه‌ای به `Dockerfile` اضافه نشده** — ساخت PDF، شکل‌دهی حروف فارسی
  و ترتیب راست‌به‌چپ همه داخل `gold_pdf.py` نوشته شده‌اند. عمدی است: ماژولی که
  قرار است روزی کامل برداشته شود، نباید `reportlab` را برای همیشه در ایمیج جا
  بگذارد.
- **سرویس ورکر** — از سرویس‌ورکر مشترک سیستم استفاده می‌کند و فقط زیر scope
  خودش ثبت می‌شود. مسیر صفحه، آیکون و نشان را برای اجرای PWA نگه می‌دارد؛ API
  و دادهٔ خصوصی هیچ‌وقت وارد کش نمی‌شوند.

## کاربرها و دفترهای جدا

این سیستم ورودِ خودش را دارد (`/apps/gold/login`) که هیچ ربطی به لاگین مدیر
ندارد. هر کاربر **دفتر کاملاً جدای خودش** را می‌بیند: مشتری‌ها، بانک‌ها،
موجودی، نرخ‌ها و تنظیماتش فقط مال خودش است. دفتر مدیر همان `owner = 0` است.

- **ثبت‌نام باز است**: هرکسی می‌تواند حساب بسازد و **۳۰ روز نسخهٔ دمو** بگیرد.
  دمو هیچ محدودیتی جز زمان ندارد — نه سقف مشتری، نه بخش قفل‌شده.
- ثبت‌نام **ایمیل و شمارهٔ موبایل** می‌خواهد، و حسابی که این دو را نداشته باشد
  (مثلاً حساب‌های قدیمی) تا وقتی واردشان نکند نمی‌تواند چیزی ثبت کند. دلیلش
  فقط یکی است: این ماژول هیچ سابقهٔ دیگری از هویت کسی ندارد، پس تنها راه
  برگرداندن حساب به صاحبش همین دو تاست.
- **بعد از ۳۰ روز فقط نوشتن بسته می‌شود، نه خواندن.** دفتر کامل روی صفحه
  می‌ماند و هیچ ردیفی پاک نمی‌شود؛ مدیر با یک دکمه حساب را «حرفه‌ای» می‌کند و
  کار دقیقاً از همان‌جا ادامه پیدا می‌کند.
- رمز با PBKDF2-SHA256 و نمک جداگانه ذخیره می‌شود؛ رمز هیچ کاربری قابل
  بازیابی نیست، حتی برای مدیر. **«رمزم را فراموش کردم»** یک کد شش‌رقمی
  ده‌دقیقه‌ای می‌سازد که آن هم هش‌شده ذخیره می‌شود. کدِ **ایمیلی** را خودِ
  سیستم با Resend می‌فرستد (از `no-reply@auth.ayardevelop.com`) و بعد از
  پذیرفته‌شدن، دیگر در `gs_otp.relay` نمی‌ماند و هیچ‌کس — از جمله مدیر —
  نمی‌تواند بخواندش. **پیامک** هنوز فرستنده ندارد، پس این
  گزینه فعلاً **بسته** است: روی صفحه کم‌رنگ است و اگر بزنی‌اش می‌گوید «ارسال
  پیامک موقتاً در دسترس نیست.» و هیچ کدی ساخته نمی‌شود — سرور هم همین را
  می‌گوید، حتی به درخواستی که دستی فرستاده شده باشد. کافی است روزی که
  فرستنده‌ای اضافه شد، `"phone"` به `_CHANNEL_LIVE` برگردد. کلید در `.env` است و در
  هیچ فایل نسخه‌شده‌ای نیست — `docs/AYAR-PASSWORD-RECOVERY.md`.
- `owner` هیچ‌وقت از بدنهٔ درخواست خوانده نمی‌شود — همیشه از نشست سرور
  می‌آید. برای همین هیچ شکلی از درخواست نمی‌تواند به دفتر کس دیگری برسد. تنها
  استثنا **کنسول مدیریت** است: مدیر می‌تواند عمداً وارد دفتر یک کاربر شود
  (کوکی دوم `gold_viewing`، که فقط بعد از احراز نشست مدیرِ سیستم خوانده
  می‌شود)، و تا وقتی برنگردد بالای هر صفحه نوشته می‌شود در دفتر کیست.

مدیر از تب **ابزار ← کاربران عیار** روی هر حساب این کارها را دارد: ساخت،
تغییر نسخه و مهلت، ویرایش مشخصات، گذاشتن رمز تازه، بستن و باز کردن دسترسی،
پاک کردن دفتر بدون حذف حساب، حذف کامل، و ورود به دفتر همان کاربر.

حذف یک کاربر از همان صفحه، **دفترش را هم کامل پاک می‌کند**.

## اگر فقط می‌خواهی داده‌ها پاک شوند و سیستم بماند

داخل خود اپ: تب **ابزار** ← **پاک کردن کامل دفتر من**. این فقط ردیف‌های
دفتر خودت را می‌برد و به دفتر هیچ کاربر دیگری کار ندارد. «داده نمونه» دیگر
وجود ندارد (۲۱ شهریور ۱۴۰۵ حذف شد)؛ دفتر پاک‌شده خالی می‌ماند تا اولین ردیف
واقعی.
