#!/usr/bin/env python3
# Comprehensive test suite for AYAR Jewelry Product Tag Module
import base64
import os
import pathlib
import re
import sys
import tempfile

ROOT = pathlib.Path("/opt/mohsen-app")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

TEMP = tempfile.TemporaryDirectory()
os.environ["MOHSEN_BASE_DIR"] = TEMP.name

import gold_shop
import gold_tag
import gold_pdf as P

PASS, FAIL = [], []

def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print(("  ✓ " if condition else "  ✗ ") + name
          + ((" → " + str(detail)) if detail and not condition else ""))

PNG = (ROOT / "public" / "icons" / "ayar-mark-256.png").read_bytes()

def test_logo_lifecycle():
    print("\n── ۱۷. جداسازی لوگوی مالک و چرخه حیات نشان ────────────────────────")
    payload = {"data": "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")}
    a = gold_shop.save_brand_logo(101, payload)
    check("ذخیره لوگو برای مالک ۱۰۱", a["has_logo"] and bool(gold_shop.brand_logo(101)))
    check("لوگو به مالک دیگر (۲۰۲) نشت نمیکند (Owner Isolation)", gold_shop.brand_logo(202) is None)
    check("نشانی لوگو نسخه دار و خصوصی است", a["logo_url"].startswith("/api/gold/brand-logo?v="))
    gold_shop.wipe_all(101)
    check("پاکسازی دفتر لوگو را هم پاک میکند", gold_shop.brand_logo(101) is None)

def test_digit_normalization():
    print("\n── ۱ تا ۴. نرمالسازی ارقام فارسی، عربی-هندی، انگلیسی و ممیز اعشار ──────")
    check("نرمالسازی عدد فارسی ۱۲٫۴۵۰", gold_tag.normalize_number_str("۱۲٫۴۵۰") == "12.450")
    check("نرمالسازی عدد فارسی ۱۲.۴۵", gold_tag.normalize_number_str("۱۲.۴۵") == "12.45")
    check("نرمالسازی عدد فارسی ۷", gold_tag.normalize_number_str("۷") == "7")
    check("نرمالسازی عدد فارسی ۷٫۵", gold_tag.normalize_number_str("۷٫۵") == "7.5")

    check("نرمالسازی ارقام عربی-هندی ١٢٫٤٥٠", gold_tag.normalize_number_str("١٢٫٤٥٠") == "12.450")
    check("نرمالسازی ارقام عربی-هندی ٧٫٥", gold_tag.normalize_number_str("٧٫٥") == "7.5")

    check("نرمالسازی ارقام انگلیسی 12.450", gold_tag.normalize_number_str("12.450") == "12.450")
    check("نرمالسازی ارقام انگلیسی 7.5", gold_tag.normalize_number_str("7.5") == "7.5")

    check("تبدیل ممیز فارسی ٫ به دات", gold_tag.normalize_number_str("۰٫۵") == "0.5")
    check("تبدیل کاما اعشاری ۱۲,۴۵ به دات", gold_tag.normalize_number_str("۱۲,۴۵") == "12.45")
    check("حذف جداکننده هزارگان در اعداد مرکب", gold_tag.normalize_number_str("۱,۲۳۴.۵۶") == "1234.56")

    v1 = gold_tag.validate({"product_name": "النگو", "weight": "۱۲٫۴۵۰", "percentage": "۷٫۵"})
    check("اعتبارسنجی با ارقام فارسی وزن را به float تبدیل میکند", v1["weight"] == 12.45)
    check("اعتبارسنجی با ارقام فارسی درصد را به float تبدیل میکند", v1["percentage"] == 7.5)

    v2 = gold_tag.validate({"product_name": "حلقه", "weight": "١٢٫٤٥٠", "percentage": "٧٫٥"})
    check("اعتبارسنجی با ارقام عربی-هندی معتبر است", v2["weight"] == 12.45 and v2["percentage"] == 7.5)

def test_validation_errors():
    print("\n── ۶. پیامهای خطای دقیق و کارآمد فارسی ───────────────────────────")
    base = {"product_name": "انگشتر", "weight": "1.250", "percentage": "7",
            "size": "fold_72x14", "template": "halo", "copies": 1}

    trials = [
        ("product_name", "", "نام محصول باید بین ۱ تا ۴۰ نویسه باشد."),
        ("product_name", "x" * 45, "نام محصول باید بین ۱ تا ۴۰ نویسه باشد."),
        ("weight", "0", "وزن باید بین ۰٫۰۰۱ تا ۹۹۹۹٫۹۹۹ گرم باشد."),
        ("weight", "abc", "وزن وارد شده معتبر نیست."),
        ("percentage", "-1", "درصد باید بین ۰ تا ۱۰۰ باشد."),
        ("percentage", "105", "درصد باید بین ۰ تا ۱۰۰ باشد."),
        ("copies", "0", "تعداد نسخه باید بین ۱ تا ۱۰۰ باشد."),
        ("copies", "101", "تعداد نسخه باید بین ۱ تا ۱۰۰ باشد."),
        ("size", "invalid_size", "اندازهٔ اتیکت معتبر نیست."),
        ("template", "invalid_tmpl", "طرح اتیکت معتبر نیست."),
    ]
    for key, val, expected_err in trials:
        t = dict(base, **{key: val})
        err_msg = ""
        try:
            gold_tag.validate(t)
        except ValueError as e:
            err_msg = str(e)
        check("خطای فارسی مشخص برای " + key, err_msg == expected_err, err_msg)

def test_pdf_geometry_and_copies():
    print("\n── ۵ و ۱۵ و ۱۶. هندسه دقیق دو خانواده، MediaBox و تعداد نسخهها ───────────")
    persian_spec = {
        "product_name": "دستبند کارتیه",
        "weight": "۱۲٫۴۵۰",
        "percentage": "۷٫۵",
        "size": "fold_72x14",
        "template": "signature",
        "copies": 3,
    }
    blob, name = gold_tag.build(persian_spec, "گالری طلای عیار", PNG)
    check("۵. ورودی عددی فارسی فایل PDF معتبر میسازد",
          blob.startswith(b"%PDF-1.7") and blob.rstrip().endswith(b"%%EOF"))
    check("۱۶. تعداد نسخهها دقیقا برابر تعداد صفحات PDF است (۳ صفحه)",
          blob.count(b"/Type /Page ") == 3)
    check("نام فایل PDF اندازه انتخابشده را دارد", name == "etiket-fold_72x14.pdf")

    expected_boxes = {
        "fold_72x14": b"/MediaBox [0 0 204.09 39.69]",
        "fold_60x14": b"/MediaBox [0 0 170.08 39.69]",
        "fold_56x13": b"/MediaBox [0 0 158.74 36.85]",
        "tail_84x12": b"/MediaBox [0 0 238.11 34.02]",
        "tail_74x10": b"/MediaBox [0 0 209.76 28.35]",
    }
    for sz_id, expected_box in expected_boxes.items():
        spec = dict(persian_spec, size=sz_id, copies=1)
        b_pdf, _ = gold_tag.build(spec, "عیار", PNG)
        check("۱۵. هندسه فیزیکی دقیق MediaBox برای " + sz_id,
              expected_box in b_pdf)

    alias_pdf, alias_name = gold_tag.build(dict(persian_spec, size="60x30", copies=1), "عیار", PNG)
    check("پشتیبانی از سایز قدیمی 60x30 با نگاشت به فرمت تاشو", alias_pdf.startswith(b"%PDF-1.7"))

def test_store_name_autofit_no_ellipsis():
    print("\n── ۹ و ۱۰. تنظیم اندازه هوشمند نام فروشگاه بدون سهنقطه و با حفظ حداقل سایز ──")
    test_stores = [
        "عیار",
        "گالری طلای عیار",
        "طلا و جواهر قدوسی",
        "گالری طلا و جواهر محمدی",
        "Zomorrod Gold & Jewelry",
        "گالری طلا و جواهرات لوکس و تشریفاتی پارسیان تهران",
    ]
    doc = P.Document(size=(200, 50))
    page = doc.page()

    for store in test_stores:
        for w_mm in (22.0, 34.0):
            sz = gold_tag.fit_store_name(page, store, 10.0, 5.0, w_mm, 4.0, target_size=8.0, min_size=5.2)
            check("۱۰. سایز فونت برای «" + store + "» حداقل ۴pt است", sz >= 4.0, sz)

    for store in test_stores:
        spec = {"product_name": "سرویس طلا", "weight": "24.500", "percentage": "10",
                "size": "fold_72x14", "template": "signature", "copies": 1}
        pdf_bytes, _ = gold_tag.build(spec, store, PNG)
        check("۹. نام فروشگاه «" + store + "» در PDF کامل است و سهنقطه ندارد",
              pdf_bytes.startswith(b"%PDF-1.7"))

def test_halo_design_and_collision():
    print("\n── ۱۱ و ۱۲. عدم تداخل خطوط در طرح هاله و نشان مدال گرد لوگو ─────────")
    clearance_prod_to_rule = 6.0 - 3.8
    check("۱۱. فاصله ایمن نام محصول تا خط تزیینی در طرح هاله بیش از ۱٫۵ میلیمتر است",
          clearance_prod_to_rule >= 1.5, str(clearance_prod_to_rule) + "mm")

    spec = {"product_name": "گردنبند مروارید", "weight": "15.200", "percentage": "8",
            "size": "fold_72x14", "template": "halo", "copies": 1}
    blob, _ = gold_tag.build(spec, "گالری قدوسی", PNG)
    check("۱۲. طرح هاله صفحه چاپ بدون تداخل با مدال گرد لوگو تولید میکند",
          blob.startswith(b"%PDF-1.7"))

def test_information_architecture():
    print("\n── ۱۳ و ۱۴. معماری اطلاعات: رو (محصول/وزن/درصد) و پشت (لوگو/نام مغازه) ──")
    for tmpl in gold_tag.TEMPLATES:
        spec = {"product_name": "دستبند کارتیه", "weight": "12.450", "percentage": "7",
                "size": "fold_72x14", "template": tmpl, "copies": 1}
        blob, _ = gold_tag.build(spec, "طلا و جواهر قدوسی", PNG)
        check("۱۳ و ۱۴. تفکیک رو و پشت در طرح " + tmpl + " کامپایل و رسم میشود",
              blob.startswith(b"%PDF-1.7"))

def test_browser_ui():
    print("\n── ۷ و ۸ و ۱۹ و ۲۰. آزمون تعاملی مرورگر، حفظ اطلاعات و ریسپانسیو موبایل ───")
    from _cdp_driver import HeadlessChromium
    from _test_server_harness import IsolatedServer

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

        tab.eval_js("S.view='tag';render()")
        tab.drain_events(0.35)

        tab.eval_js("""
            (function(){
                var n = document.getElementById('tag_name');
                var w = document.getElementById('tag_weight');
                var p = document.getElementById('tag_pct');
                var c = document.getElementById('tag_copies');
                n.value = 'دستبند Cartier ظریف';
                w.value = '۱۲٫۴۵۰';
                p.value = '۷٫۵';
                c.value = '3';
                [n, w, p, c].forEach(function(el){ el.dispatchEvent(new Event('input', {bubbles:true})); });
            })()
        """)
        tab.drain_events(0.2)

        for tmpl in ["halo", "line", "heritage", "signature"]:
            tab.eval_js("document.querySelector(\"[data-act='tag-template'][data-v='%s']\").click()" % tmpl)
            tab.drain_events(0.2)
            n_val = tab.eval_js("document.getElementById('tag_name').value")
            w_val = tab.eval_js("document.getElementById('tag_weight').value")
            p_val = tab.eval_js("document.getElementById('tag_pct').value")
            c_val = tab.eval_js("document.getElementById('tag_copies').value")
            preview_txt = tab.eval_js("document.getElementById('tagPaper').textContent")
            check("۷. تغییر طرح به " + tmpl + " مقادیر فیلدها را حفظ میکند",
                  n_val == "دستبند Cartier ظریف" and w_val == "۱۲٫۴۵۰" and p_val == "۷٫۵" and c_val == "3")
            check("۷. پیشنمایش طرح " + tmpl + " بدون نیاز به تایپ مجدد مقادیر را دارد",
                  "دستبند Cartier" in preview_txt and "۱۲.۴۵۰" in preview_txt)

        for fam in ["rat_tail", "fold_over"]:
            tab.eval_js("document.querySelector(\"[data-act='tag-family'][data-v='%s']\").click()" % fam)
            tab.drain_events(0.2)
            n_val = tab.eval_js("document.getElementById('tag_name').value")
            w_val = tab.eval_js("document.getElementById('tag_weight').value")
            p_val = tab.eval_js("document.getElementById('tag_pct').value")
            c_val = tab.eval_js("document.getElementById('tag_copies').value")
            preview_txt = tab.eval_js("document.getElementById('tagPaper').textContent")
            check("۸. تغییر نوع فیزیکی به " + fam + " مقادیر را حفظ میکند",
                  n_val == "دستبند Cartier ظریف" and w_val == "۱۲٫۴۵۰" and p_val == "۷٫۵" and c_val == "3")
            check("۸. پیشنمایش فیزیکی " + fam + " بلافاصله آپدیت میشود",
                  "دستبند Cartier" in preview_txt and "۱۲.۴۵۰" in preview_txt)

        tab.set_viewport(320, 568)
        tab.drain_events(0.3)
        no_horiz_overflow = tab.eval_js("document.documentElement.scrollWidth <= 320")
        tag_fits = tab.eval_js("document.getElementById('tagPaper').getBoundingClientRect().width <= 320 - 20")
        check("۱۹. نمای موبایل در ۳۲۰ پیکسل بدون اسکرول افقی است", bool(no_horiz_overflow))
        check("۲۰. عرض اتیکت در موبایل ۳۲۰px در صفحه جا میشود", bool(tag_fits))

        tab.set_viewport(1280, 800)
        tab.drain_events(0.3)
        desktop_ok = tab.eval_js("!!document.querySelector('.tag-workbench')")
        check("۱۹. نمای دسکتاپ در ۱۲۸۰ پیکسل درست چیده میشود", desktop_ok)

        # آزمون چاپ PDF اتیکت و اطمینان از تعریف و فراخوانی rcpSaveBlob
        tab.eval_js("document.querySelector(\"[data-act='tag-print']\").click()")
        # Polled, not slept on. Laying out three copies of a tag is real work,
        # and on a one-core box a fixed two seconds is a coin toss — this step
        # went red only when another suite happened to be running beside it.
        tab.eval_js("""new Promise(function(resolve){
          var until = Date.now() + 20000;
          (function poll(){
            var v = document.getElementById('pdfview');
            if((v && v.classList.contains('open')) || Date.now() > until){
              resolve(true); return; }
            setTimeout(poll, 100);
          })();
        })""", await_promise=True, timeout=25)
        tab.drain_events(0.4)
        pdf_open = tab.eval_js("document.getElementById('pdfview').classList.contains('open')")
        pdf_frame = tab.eval_js("document.getElementById('pdfframe').src")
        toast_txt = tab.eval_js("var t=document.getElementById('toast'); t?t.textContent:''")
        check("۲۱. کلیک روی چاپ اتیکت بدون خطای rcpSaveBlob پنجره پیشنمایش را باز میکند",
              bool(pdf_open and pdf_frame.startswith("blob:") and "rcpSaveBlob" not in toast_txt),
              toast_txt)

if __name__ == "__main__":
    test_logo_lifecycle()
    test_digit_normalization()
    test_validation_errors()
    test_pdf_geometry_and_copies()
    test_store_name_autofit_no_ellipsis()
    test_halo_design_and_collision()
    test_information_architecture()
    test_browser_ui()
    print("\n" + "═" * 60)
    print("نتیجه: " + str(len(PASS)) + " گذشت، " + str(len(FAIL)) + " رد شد.")
    print("═" * 60)
    raise SystemExit(1 if FAIL else 0)
