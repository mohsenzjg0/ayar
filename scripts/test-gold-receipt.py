#!/usr/bin/env python3
"""«چاپ رسید» — the PDF a gold shop hands to a customer.

Three layers, and the middle one is the reason this file exists:

  1. SHAPING. Persian is cursive and bidirectional. A receipt can be right in
     every number and still print «مشتری» as six unjoined letters, or print
     ۱٬۲۰۰ as ۰۰۲٬۱ — which does not look broken, it looks like a different
     amount. Asserted against the visual order the page actually receives.
  2. READ-BACK. The finished PDF is parsed, its glyph ids looked back up
     through its own ToUnicode map, and the resulting text compared with what
     the ledger holds. This is the only check that can fail when the generator
     is self-consistently wrong, and it is also what keeps the receipt
     searchable and copyable in a reader.
  3. THE LEDGER RULES. Which rows a receipt may contain, whose they are, and
     that the debit and credit columns say what the books say.

Run: python3 scripts/test-gold-receipt.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import date, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _test_server_harness import IsolatedServer, post_as   # noqa: E402
from _gold_demo_fixture import seed_isolated      # noqa: E402
import _pdf_read                                   # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def visual(text):
    """What the page receives, as a string, so an assertion can be READ.

    In VISUAL order — left to right, the order the glyphs are painted in. So
    a Persian word reads backwards here, and the first letter of the word is
    the LAST character of this string.
    """
    import gold_pdf
    return "".join(chr(cp) for cp, _ in gold_pdf.layout(text))


def has(haystack, needle):
    """«does the receipt say this», with the half-space ignored on both sides.

    A ZWNJ is a shaping instruction, not a letter: it decides that «می» and
    «رود» do not join and then contributes no glyph. So it cannot come back
    off the page, and an assertion that insists on finding one is asserting
    about the source string rather than about the receipt.
    """
    z = "‌"
    return needle.replace(z, "") in haystack.replace(z, "")


def rowcount_says(text, n, R):
    """«the receipt claims n rows» — in either of the two ways it may say so.

    The شرح column is whatever the other columns leave over, and a statement
    that carries a وزن AND a تعهد column leaves it very little. The receipt
    deliberately drops to «۲ سطر» when «۲ سطر در این رسید» will not fit (see
    `gold_receipt`), so insisting on the long form is asserting about the
    column widths of whichever demo rows happened to be picked — which is how
    this test broke when the sample data changed and nothing about receipts
    did.
    """
    return (has(text, "%s سطر در این رسید" % R.fa_digits(n))
            or has(text, "%s سطر" % R.fa_digits(n)))


# ══════════════════════════════════════════════════════════════════════════
# Part 1 — the script itself
# ══════════════════════════════════════════════════════════════════════════
def test_shaping():
    print("\n── شکل حروف ──────────────────────────────────────────────────")
    import gold_pdf

    # Every letter picks its form from its NEIGHBOURS. Read the expected
    # strings right-to-left: they are in visual order, the order they are
    # painted in.
    check("«مشتری» به هم می‌چسبد", visual("مشتری") == "ﯼﺮﺘﺸﻣ", visual("مشتری"))
    check("«آقای کریمی» درست شکل می‌گیرد",
          visual("آقای کریمی") == "ﯽﻤﯾﺮﮐ ﯼﺎﻗﺁ", visual("آقای کریمی"))

    # ر د ذ ز ژ و ا never join to the LEFT, which is why «رود» has a gap in it.
    out = visual("رود")
    check("حروف یک‌طرفه به بعدی نمی‌چسبند",
          out == "ﺩﻭﺭ" and 0xFEED in [ord(c) for c in out], out)

    # A half-space is a real letter-shaping instruction in Persian, not a space.
    check("نیم‌فاصله اتصال را می‌شکند", visual("می‌رود") == "ﺩﻭﺭﯽﻣ",
          visual("می‌رود"))

    # لا is ONE glyph. Two letters there is the mistake a reader sees first.
    # It is the LAST character of the visual string, because «لا» starts the
    # word and a right-to-left word starts at the right-hand end.
    lam_alef = visual("لاله")
    check("«لا» یک حرف می‌شود",
          len(lam_alef) == 3 and ord(lam_alef[-1]) == 0xFEFB,
          [hex(ord(c)) for c in lam_alef])
    kolah = visual("کلاه")
    check("«لا» بعد از حرف چسبان شکل پایانی می‌گیرد",
          len(kolah) == 3 and ord(kolah[1]) == 0xFEFC,
          [hex(ord(c)) for c in kolah])

    # Marks sit on a letter and must be invisible to the joining rules.
    check("اعراب اتصال را خراب نمی‌کند",
          visual("مَشتری").replace("َ", "") == visual("مشتری"),
          visual("مَشتری"))


def test_bidi():
    print("\n── چپ و راست ─────────────────────────────────────────────────")
    # The whole point: a number inside a Persian line reads left to right,
    # and sits where the sentence puts it — not where the reversal does.
    out = visual("بدهکار ۱٬۲۰۰ دلار")
    check("عدد داخل جملهٔ فارسی وارونه نمی‌شود", "۱٬۲۰۰" in out, out)
    check("واحد پول سمت چپِ عدد می‌ماند",
          out.index("۱٬۲۰۰") > out.index(visual("دلار")[0]), out)

    check("تاریخ دست‌نخورده می‌ماند", visual("۱۴۰۵/۰۶/۰۳") == "۱۴۰۵/۰۶/۰۳",
          visual("۱۴۰۵/۰۶/۰۳"))
    check("عدد اعشاری نمی‌شکند", visual("۱۰٫۵۵") == "۱۰٫۵۵", visual("۱۰٫۵۵"))
    check("ساعت درست می‌ماند", "۱۴:۲۲" in visual("ساعت ۱۴:۲۲"),
          visual("ساعت ۱۴:۲۲"))

    # A Latin run inside a Persian line goes to the LEFT of it and stays
    # forwards.
    mixed = visual("سلام Invoice A-12")
    check("متن لاتین داخل فارسی برعکس نمی‌شود", "Invoice A-12" in mixed, mixed)

    # L4: a bracket in a right-to-left run is drawn mirrored, so the pair
    # still looks like a pair.
    par = visual("گرم (عیار ۹۹۵)")
    check("پرانتز آینه می‌شود", par[0] == "(" and par.count(")") == 1, par)

    # A serial is not a Persian sentence: it must not be treated as
    # right-to-left just because Persian digits live in the Arabic block.
    import gold_pdf
    check("شمارهٔ رسید راست‌به‌چپ حساب نمی‌شود",
          gold_pdf._has_strong_rtl("۱۴۰۵۰۶۰۳-C۵-۲۲۵۵") is not True)
    check("عدد تنها جهت قوی ندارد",
          gold_pdf._has_strong_rtl("۱۲۳۴") is None)


# ══════════════════════════════════════════════════════════════════════════
# Part 2 — the file that comes out
# ══════════════════════════════════════════════════════════════════════════
def test_pdf_structure():
    print("\n── ساختار فایل ───────────────────────────────────────────────")
    import gold_pdf

    doc = gold_pdf.Document(title="آزمایش")
    p = doc.page()
    p.text("مشتری آقای کریمی", 500, 700, 12, "B")
    p.text("۱٬۲۳۴٬۵۶۷ ریال", 500, 680, 10)
    blob = doc.build()

    check("فایل PDF است", blob.startswith(b"%PDF-1.7"))
    check("پایان فایل درست است", blob.rstrip().endswith(b"%%EOF"))
    check("فونت جاسازی شده", b"/FontFile2" in blob and b"/Identity-H" in blob)
    check("نقشهٔ یونی‌کد هست", b"/ToUnicode" in blob and b"beginbfchar" in blob)

    # A cross-reference table that points anywhere but at an object header is
    # a file a reader will either repair silently or refuse.
    import re
    tail = blob.rsplit(b"startxref", 1)[1]
    start = int(tail.split(b"%%EOF")[0].strip())
    body = blob[start:].split(b"trailer")[0]
    lines = [l for l in body.split(b"\n") if l.endswith(b" n ")]
    offsets = [int(l.split()[0]) for l in lines]
    good = all(re.match(rb"\d+ 0 obj", blob[o:o + 24]) for o in offsets)
    check("جدول xref به شیءها اشاره می‌کند", good and len(lines) > 5,
          [blob[o:o + 12] for o in offsets[:3]])
    check("هر شیء دقیقاً یک بار در xref است",
          len(set(offsets)) == len(offsets))

    # Only the glyphs actually used, and each with a width — a missing /W
    # entry silently falls back to 1000 and the line comes out spaced wrong.
    for key, name in (("R", b"F1"), ("B", b"F2")):
        font = doc.font(key)
        check("فونت %s فقط حروف استفاده‌شده را دارد" % name.decode(),
              0 < len(font.used) < 60, len(font.used))
        block = re.search(rb"/BaseFont /" + name
                          + rb" /CIDSystemInfo.*?/W \[(.*?)\] /CIDToGIDMap",
                          blob, re.S)
        check("هر حرف فونت %s عرض دارد" % name.decode(),
              block and all(("%d [" % g).encode() in block.group(1)
                            for g in font.used))
    check("فایل کوچک می‌ماند", len(blob) < 90_000, len(blob))


def test_round_trip():
    print("\n── همان چیزی که نوشتیم ───────────────────────────────────────")
    import gold_pdf

    lines = ["زرگری مظفر", "آقای کریمی", "بدهکار ۱٬۲۰۰ دلار",
             "طلای آبشده ۹۹۵", "می‌رود", "۱۴۰۵/۰۶/۰۳",
             "خرید، ۸٫۹ گرم عیار ۷۰۵، نرخ ۷٬۴۵۰٬۰۰۰"]
    doc = gold_pdf.Document()
    p = doc.page()
    y = 700
    for s in lines:
        p.text(s, 540, y, 11)
        y -= 20
    blob = doc.build()

    got = [r[4] for r in _pdf_read.runs(blob)]
    for want in lines:
        # The half-space is a shaping instruction with no glyph, so it is the
        # one character that cannot come back out of the page.
        check("«%s» همان‌طور خوانده می‌شود" % want[:24],
              any(has(g, want) for g in got),
              got)


def test_jalali_matches_the_app():
    print("\n── تاریخ شمسی، همان تاریخِ اپ ────────────────────────────────")
    import gold_receipt

    check("۱ فروردین ۱۴۰۴", gold_receipt.g2j(2025, 3, 21) == (1404, 1, 1),
          gold_receipt.g2j(2025, 3, 21))
    check("۲۹ اسفند ۱۴۰۳", gold_receipt.g2j(2025, 3, 19) == (1403, 12, 29),
          gold_receipt.g2j(2025, 3, 19))
    check("قالب کوتاه", gold_receipt.jdate("2026-08-25") == "۱۴۰۵/۰۶/۰۳",
          gold_receipt.jdate("2026-08-25"))
    check("قالب بلند", gold_receipt.jdate_long("2026-08-25") == "۳ شهریور ۱۴۰۵",
          gold_receipt.jdate_long("2026-08-25"))
    # The Persian week starts on Saturday, so the offset off Python's Monday=0
    # is the kind of thing that is right for five days out of seven.
    check("روز هفته",
          [gold_receipt.jweekday(d) for d in
           ("2026-08-22", "2026-08-23", "2026-08-25")]
          == ["شنبه", "یک‌شنبه", "سه‌شنبه"],
          [gold_receipt.jweekday(d) for d in
           ("2026-08-22", "2026-08-23", "2026-08-25")])

    # The paper and the phone must agree to the DAY. `gold.html` carries its
    # own copy of the conversion, checked against ICU when it was written; the
    # receipt carries a Python port. Two implementations of a calendar drift,
    # so they are compared here directly — several years, day by day.
    page = pathlib.Path("/opt/mohsen-app/public/gold.html").read_text("utf-8")
    js = page[page.index("var GDM ="):page.index("function jOf(")]
    probe = js + """
var out = [];
var d = new Date(Date.UTC(2024,0,1));
for (var i = 0; i < 2600; i++) {
  out.push(g2j(d.getUTCFullYear(), d.getUTCMonth()+1, d.getUTCDate()).join('-'));
  d = new Date(d.getTime() + 86400000);
}
console.log(JSON.stringify(out));
"""
    try:
        raw = subprocess.run(["node", "-e", probe], capture_output=True,
                             timeout=60, text=True)
        from_js = json.loads(raw.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        check("مقایسه با تقویم اپ", False, "node: %s" % e)
        return
    day = date(2024, 1, 1)
    bad = []
    for want in from_js:
        got = "-".join(str(n) for n in gold_receipt.g2j(day.year, day.month,
                                                        day.day))
        if got != want:
            bad.append((day.isoformat(), want, got))
        day += timedelta(days=1)
    check("۲۶۰۰ روز پیاپی با تقویم اپ یکی است", not bad, bad[:3])


def test_money_format():
    print("\n── شکل عددها ─────────────────────────────────────────────────")
    import gold_receipt as R
    check("سه‌رقم سه‌رقم", R.money(1234567) == "۱٬۲۳۴٬۵۶۷", R.money(1234567))
    check("منفی، علامتِ خودش را چاپ نمی‌کند", R.money(-9000) == "۹٬۰۰۰",
          R.money(-9000))
    check("گرم تا سه رقم اعشار", R.grams(10.5) == "۱۰٫۵", R.grams(10.5))
    check("اعشار صفر حذف می‌شود", R.grams(12) == "۱۲", R.grams(12))
    check("بدهکار و طلبکار", (R.side_word(5), R.side_word(-5), R.side_word(0))
          == ("بدهکار", "طلبکار", "تسویه"))
    # «۰ —» in a balance column reads as a missing value, not a settled one.
    check("مانده صفر دنباله نمی‌گیرد", R.signed("۰", 0) == "۰", R.signed("۰", 0))

    # Summing floats drifts. Taking the whole part off an unrounded value and
    # formatting the remainder separately let a carry vanish: 12.999999999998
    # printed «۱۲», a whole gram short, looking like an ordinary number.
    check("گرمِ روی مرز، بالا گرد می‌شود",
          R.grams(12.999999999999998) == "۱۳", R.grams(12.999999999999998))
    check("و ۱۲٫۹۹۹ همان ۱۲٫۹۹۹ می‌ماند", R.grams(12.999) == "۱۲٫۹۹۹",
          R.grams(12.999))
    check("ریالِ روی مرز هم", R.money(4_999_999.9999) == "۵٬۰۰۰٬۰۰۰",
          R.money(4_999_999.9999))


# ══════════════════════════════════════════════════════════════════════════
# Part 3 — the receipt, against a real ledger over HTTP
# ══════════════════════════════════════════════════════════════════════════
class Client(object):
    def __init__(self, srv):
        import http.cookiejar
        self.srv = srv
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def post(self, path, body):
        return post_as(self.op, self.srv.base_url, path, body)

    def get(self, path):
        return json.loads(self.op.open(self.srv.base_url + path).read())

    def raw(self, path):
        r = self.op.open(self.srv.base_url + path)
        return r.read(), dict(r.headers)


def test_over_http():
    print("\n── رسیدِ واقعی ───────────────────────────────────────────────")
    import gold_receipt as R

    with IsolatedServer() as srv:
        c = Client(srv)
        c.post("/api/login", {"username": srv.username,
                              "password": srv.password})
        seed_isolated(srv, 0)
        state = c.get("/api/gold/state")["state"]
        cust = sorted(state["customers"],
                      key=lambda x: -abs(x["money"]))[0]
        st = c.get("/api/gold/statement?customer=%d" % cust["id"])
        rows = st["rows"]

        base = "/api/gold/receipt.pdf?kind=customer&id=%d" % cust["id"]
        blob, head = c.raw(base)

        check("پاسخ PDF است", head.get("Content-Type") == "application/pdf",
              head.get("Content-Type"))
        check("به‌عنوان فایل دانلود می‌شود",
              head.get("Content-Disposition", "").startswith("attachment;"))
        check("نام فارسی فایل هم می‌آید",
              "filename*=UTF-8''" in head.get("Content-Disposition", ""))
        check("در حافظه نمی‌ماند", head.get("Cache-Control") == "no-store")

        text = _pdf_read.text(blob)
        check("نام مشتری روی رسید هست", cust["name"] in text, text[:200])
        check("عنوان پیش‌فرض هست", "صورتحساب مشتری" in text)
        check("نام مغازه هست", "زرگری" in text)
        check("ستون‌ها فارسی‌اند",
              "بدهکار" in text and "بستانکار" in text and "مانده" in text)
        check("تاریخ سطر شمسی است", R.jdate(rows[0]["day"]) in text,
              R.jdate(rows[0]["day"]))
        check("امضا هست", "امضای مشتری" in text)
        check("پانویس و شمارهٔ صفحه هست",
              has(text, "عیار . سیستم حسابداری آنلاین") and
              "AyarDevelop.com" in text and "صفحهٔ ۱ از ۱" in text)

        # The totals are the receipt's own claim about the rows on it.
        want_debit = sum(r["money"] for r in rows if r["money"] > 0)
        check("جمع بدهکار با دفتر می‌خواند", R.money(want_debit) in text,
              R.money(want_debit))
        check("مانده نهایی با کارت مشتری یکی است",
              R.money(st["money"]) in text, R.money(st["money"]))

        # ── the options actually do something ────────────────────────────
        off, _ = c.raw(base + "&signature=0&summary=0&totals=0")
        t2 = _pdf_read.text(off)
        check("خاموش‌کردن امضا امضا را برمی‌دارد", "امضای مشتری" not in t2)
        check("خاموش‌کردن خلاصه ترازوها را برمی‌دارد", "ترازوی پول" not in t2)
        check("خلاصه به‌طور پیش‌فرض هست", "ترازوی پول" in text)

        draft, _ = c.raw(base + "&draft=1")
        check("مهر پیش‌نویس چاپ می‌شود", has(_pdf_read.text(draft), "پیش‌نویس"))
        check("بدون درخواست، مهر پیش‌نویس نیست", not has(text, "پیش‌نویس"))

        land, _ = c.raw(base + "&landscape=1")
        check("کاغذ افقی واقعاً افقی است", b"/MediaBox [0 0 841.89 595.28]"
              in land, land[:0])

        phone_on, _ = c.raw(base + "&phone=1")
        if cust.get("phone"):
            check("شماره تماس فقط وقتی خواسته شد چاپ می‌شود",
                  "تماس" in _pdf_read.text(phone_on) and "تماس" not in text)

        # Phone formatting: + on left next to country code, English digits
        ph_spec = {
            "party": {"name": "تست", "phone": "+989123456789"},
            "title": "رسید",
            "shop": "عیار",
            "today": "2026-09-06",
            "rows": [],
            "opts": {"phone": True}
        }
        ph_txt = _pdf_read.text(R.Receipt(ph_spec).build())
        check("علامت + سمت چپ پیش‌شماره و رقم‌ها انگلیسی است",
              "+989123456789" in ph_txt and "989123456789+" not in ph_txt)

        ph_fa_spec = {
            "party": {"name": "تست", "phone": "+۹۸۹۱۲۳۴۵۶۷۸۹"},
            "title": "رسید",
            "shop": "عیار",
            "today": "2026-09-06",
            "rows": [],
            "opts": {"phone": True}
        }
        ph_fa_txt = _pdf_read.text(R.Receipt(ph_fa_spec).build())
        check("شماره با رقم فارسی هم به انگلیسی با + در چپ تبدیل می‌شود",
              "+989123456789" in ph_fa_txt and "989123456789+" not in ph_fa_txt)

        # ── which rows ───────────────────────────────────────────────────
        pick = [r["id"] for r in rows[:2]]
        sel, _ = c.raw(base + "&ids=" + ",".join(str(i) for i in pick))
        tsel = _pdf_read.text(sel)
        check("فقط سطرهای انتخاب‌شده چاپ می‌شوند",
              rowcount_says(tsel, len(pick), R),
              [l for l in tsel.split("\n") if "سطر" in l])
        check("رسید می‌گوید انتخابی بوده", has(tsel, "سطر انتخاب‌شده از"))

        # A row id this owner does not have must simply not appear — never
        # reach across, and never 500.
        try:
            c.raw(base + "&ids=999999")
            check("شناسهٔ بیگانه رسید نمی‌سازد", False, "no error raised")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            check("شناسهٔ بیگانه رسید نمی‌سازد", e.code == 400)
            check("خطا برای آدم خوانا است (نه JSON)",
                  "text/html" in e.headers.get("Content-Type", "")
                  and "رسید ساخته نشد" in body, body[:120])

        # ── «نقل از قبل» ─────────────────────────────────────────────────
        #
        # The line that makes a mid-year statement readable: where the account
        # stood before the first row on the page. Asserting it APPEARS proves
        # nothing — a brought-forward that disagrees with the column beside it
        # is worse than none — so what is checked is that it reconciles.
        check("بدون درخواست، «نقل از قبل» روی رسید نیست",
              not has(text, "نقل از قبل"))

        # A range starting after the account opened, so there is genuinely
        # something to bring forward.
        days = sorted({r["day"] for r in rows})
        cut = days[len(days) // 2] if len(days) > 2 else days[-1]
        later = [r for r in rows if r["day"] >= cut]
        # rows come newest-first, so the earliest printed row is the last one
        first = min(later, key=lambda r: (r["day"], r["id"]))
        want = first["run_money"] - first["money"]

        cbase = base + "&from=%s&order=old" % cut
        plain, _ = c.raw(cbase)
        carry, _ = c.raw(cbase + "&carry=1")
        tc = _pdf_read.text(carry)
        check("«نقل از قبل» با درخواست چاپ می‌شود", has(tc, "نقل از قبل"))
        check("و مبلغش، مانده‌ی پیش از اولین سطر است",
              R.money(want) in tc, (R.money(want), want))
        check("و ردیف نمی‌گیرد — سطرشمار عوض نمی‌شود",
              ("%s سطر" % R.fa_digits(len(later))) in tc, len(later))
        check("و در «چند سطر از چند سطر» هم شمرده نمی‌شود",
              ("%s سطر از" % R.fa_digits(len(later))) in tc,
              [l for l in tc.split("\n") if "سطر از" in l])

        # With the brought-forward in the columns, بدهکار − بستانکار IS the
        # closing balance. That is the whole reason to print one, and it is a
        # claim the page makes that can be checked against the ledger.
        d_want = sum(r["money"] for r in later if r["money"] > 0)
        d_want += want if want > 0 else 0
        check("و در جمع ستون‌ها حساب می‌شود",
              R.money(d_want) in tc, R.money(d_want))
        check("بدون آن، جمع ستون فقط سطرهای همین بازه است",
              R.money(sum(r["money"] for r in later if r["money"] > 0))
              in _pdf_read.text(plain))

        # A folder has no running balance at all, so it can have nothing to
        # bring forward — asking for one must not put a zero line on the page.
        # (Checked below, once the folder receipts are built.)

        # ── a date range narrows what is shown ───────────────────────────
        newest = max(r["day"] for r in rows)
        one_day, _ = c.raw(base + "&from=%s&to=%s" % (newest, newest))
        n_expected = len([r for r in rows if r["day"] == newest])
        check("بازهٔ تاریخ سطرها را کم می‌کند",
              rowcount_says(_pdf_read.text(one_day), n_expected, R),
              n_expected)

        # ── the other two kinds of account ───────────────────────────────
        bank = state["banks"][1]
        bblob, _ = c.raw("/api/gold/receipt.pdf?kind=bank&id=%d" % bank["id"])
        btext = _pdf_read.text(bblob)
        check("رسید بانک ساخته می‌شود", bank["name"] in btext, btext[:120])
        check("رسید بانک نام خودش را دارد", has(btext, "صورت‌حساب بانکی"))

        # A bank's two sides are واریز and برداشت. «بدهکار/بستانکار» there is
        # a question about whose books you are reading, and a deposit landing
        # under «بستانکار» reads as a withdrawal to anyone who does not stop
        # to work out the perspective.
        check("ستون‌های بانک به زبان بانک‌اند",
              "واریز" in btext and "برداشت" in btext
              and "بدهکار" not in btext, btext[:200])

        # A folder is not an account: every row runs the same way, there is no
        # running balance, and nobody countersigns the shop's own electricity
        # bill. Split columns put every row on one side and left the other
        # permanently empty; the مانده column printed a zero on every line;
        # and the totals row announced the shop was «طلبکار» of its own bill.
        for side, word in (("expense", "هزینه"), ("income", "درآمد")):
            cat = [k for k in state["cats"]
                   if k.get("count") and k.get("side") == side][0]
            kblob, _ = c.raw("/api/gold/receipt.pdf?kind=cat&id=%d" % cat["id"])
            ktext = _pdf_read.text(kblob)
            check("رسید پوشهٔ %s ساخته می‌شود" % word, cat["name"] in ktext)
            check("و ستونش «%s» است، نه بدهکار/بستانکار" % word,
                  word in ktext and "بستانکار" not in ktext, ktext[:200])
            check("و ستون ماندهٔ بی‌معنی ندارد (%s)" % word,
                  "مانده" not in ktext, ktext[:200])
            check("و نمی‌گوید مغازه بابت قبض خودش طلبکار است (%s)" % word,
                  " طلب" not in ktext and " بد" not in ktext, ktext[:200])
            check("و جای امضای مشتری هم ندارد (%s)" % word,
                  "امضای مشتری" not in ktext)


def test_many_pages():
    print("\n── رسیدِ چندصفحه‌ای ──────────────────────────────────────────")
    import gold_receipt as R
    rows = []
    run = 0.0
    for i in range(90):
        run += 1_000_000
        rows.append({"n": i + 1, "day": "2026-06-%02d" % (1 + i % 28),
                     "desc": "فروش", "detail": "انگشتر ۷۵۰، ۴٫۲ گرم",
                     "money": 1_000_000, "gold": 0, "pend": 0,
                     "run_money": run, "run_gold": 0})
    blob = R.build({
        "shop": "زرگری مظفر", "currency": "ریال", "title": "صورتحساب",
        "serial": "۱-۲", "issued_day": "2026-08-25", "issued_time": "10:00",
        "party": {"name": "آقای کریمی", "kind": "مشتری"},
        "rows": rows,
        "totals": {"debit": run, "credit": 0, "net": run, "gold": 0},
        "opts": {},
    })
    runs = _pdf_read.runs(blob)
    pages = max(r[0] for r in runs)
    check("سطرها روی چند صفحه پخش می‌شوند", pages >= 3, pages)

    text = _pdf_read.text(blob)
    check("شمارهٔ آخرین صفحه درست است",
          ("صفحهٔ %s از %s" % (R.fa_digits(pages), R.fa_digits(pages))) in text)
    for p in range(1, pages + 1):
        got = _pdf_read.text(blob, page=p)
        if not check("صفحهٔ %d پانویس و سرصفحه دارد" % p,
                     "زرگری مظفر" in got and "صفحهٔ" in got, got[:80]):
            break
    # A table that carries its header only on the first page is a table nobody
    # can read on the second.
    check("سرستون‌ها روی صفحهٔ دوم هم هستند",
          "بدهکار" in _pdf_read.text(blob, page=2))
    check("هیچ سطری گم نشده",
          ("%s سطر در این رسید" % R.fa_digits(len(rows))) in text)


def test_rates_labels_and_logo():
    print("\n── نرخ واقعی، تفکیک پولی، و لوگوی رسمی ───────────────────────")
    import gold_receipt as R

    with IsolatedServer() as srv:
        c = Client(srv)
        c.post("/api/login", {"username": srv.username,
                              "password": srv.password})

        # 1. Set distinct shop rates: gold = 7,450,000, usd = 92,000
        c.post("/api/gold/rate", {"day": "2026-09-01", "gram18": 7_450_000, "usd": 92_000})

        # Create a customer
        cust_res = c.post("/api/gold/customer", {"name": "مشتری آزمون نرخ", "kind": "مشتری"})
        cid = cust_res["id"]
        # خرید و فروش (not پولی) move a real piece now, so the receipt has one
        # to name.
        shelf = c.post("/api/gold/item", {"name": "قفسهٔ رسید", "cls": "gold",
                                          "purity": 750, "weight": 200})["id"]

        # A. Delivered gold buy at historical rate 7,410,000
        t_buy_deliv = c.post("/api/gold/txn", {
            "kind": "buy", "trade": "item", "cash": 0, "item_id": shelf,
            "customer_id": cid,
            "weight": 10.0, "purity": 750, "rate": 7_410_000, "total": 74_100_000, "day": "2026-09-01",
        })["id"]

        # B. Monetary gold buy (undelivered) at historical rate 7,420,000
        t_buy_monetary = c.post("/api/gold/txn", {
            "kind": "buy", "trade": "gold", "cash": 1, "customer_id": cid,
            "weight": 5.0, "purity": 750, "rate": 7_420_000, "total": 37_100_000, "day": "2026-09-01",
        })["id"]

        # C. Delivered gold sell at historical rate 7,480,000
        t_sell_deliv = c.post("/api/gold/txn", {
            "kind": "sell", "trade": "item", "cash": 0, "item_id": shelf,
            "customer_id": cid,
            "weight": 8.0, "purity": 750, "rate": 7_480_000, "total": 59_840_000, "day": "2026-09-01",
        })["id"]

        # D. Monetary gold sell (undelivered) at historical rate 7,490,000
        t_sell_monetary = c.post("/api/gold/txn", {
            "kind": "sell", "trade": "gold", "cash": 1, "customer_id": cid,
            "weight": 4.0, "purity": 750, "rate": 7_490_000, "total": 29_960_000, "day": "2026-09-01",
        })["id"]

        # Delivered currency trades need a real shelf, just like the gold
        # trades above. Keep this rate regression fixture self-contained.
        currency_shelf = c.post("/api/gold/item", {
            "name": "دلار آزمون رسید", "cls": "currency", "unit": "cur:USD",
            "count": 0})
        assert currency_shelf.get("id"), currency_shelf

        # E. Currency buy: 1,500 USD at trade rate 91,800
        t_usd_buy = c.post("/api/gold/txn", {
            "kind": "buy", "trade": "currency", "unit": "cur:USD", "customer_id": cid,
            "count": 1500, "unit_price": 91_800, "total": 137_700_000, "day": "2026-09-01",
        })["id"]

        # F. Currency sell: 500 USD at trade rate 92,500
        t_usd_sell = c.post("/api/gold/txn", {
            "kind": "sell", "trade": "currency", "unit": "cur:USD", "customer_id": cid,
            "count": 500, "unit_price": 92_500, "total": 46_250_000, "day": "2026-09-01",
        })["id"]

        # Fetch full statement receipt
        blob, _ = c.raw("/api/gold/receipt.pdf?kind=customer&id=%d" % cid)
        text = _pdf_read.text(blob)

        # 1. Test official AYAR logo
        check("لوگوی رسمی عیار در هدر رسید قرار دارد", b"/XObject" in blob and b"/SMask" in blob and b"/Im1" in blob)

        # 2. Test title distinction:
        check("خرید تحویل‌شده دارای عنوان «خرید» است", "خرید" in text)
        check("خرید تحویل‌نشده دارای عنوان «خرید پولی» است", "خرید پولی" in text)
        check("فروش تحویل‌شده دارای عنوان «فروش» است", "فروش" in text)
        check("فروش تحویل‌نشده دارای عنوان «فروش پولی» است", "فروش پولی" in text)

        # 3. Test exact rates per transaction:
        check("خرید تحویل‌شده نرخ تاریخی طلا (۷٬۴۱۰٬۰۰۰) را چاپ می‌کند", "۷٬۴۱۰٬۰۰۰" in text)
        check("خرید پولی نرخ تاریخی طلا (۷٬۴۲۰٬۰۰۰) را چاپ می‌کند", "۷٬۴۲۰٬۰۰۰" in text)
        check("فروش تحویل‌شده نرخ تاریخی طلا (۷٬۴۸۰٬۰۰۰) را چاپ می‌کند", "۷٬۴۸۰٬۰۰۰" in text)
        check("فروش پولی نرخ تاریخی طلا (۷٬۴۹۰٬۰۰۰) را چاپ می‌کند", "۷٬۴۹۰٬۰۰۰" in text)
        check("خرید دلار نرخ معامله ارز (۹۱٬۸۰۰) را چاپ می‌کند", "۹۱٬۸۰۰" in text)
        check("فروش دلار نرخ معامله ارز (۹۲٬۵۰۰) را چاپ می‌کند", "۹۲٬۵۰۰" in text)

        # 4. Test isolation: single-row selection
        usd_blob, _ = c.raw("/api/gold/receipt.pdf?kind=customer&id=%d&ids=%d" % (cid, t_usd_buy))
        usd_text = _pdf_read.text(usd_blob)
        check("رسید تک‌سطری ارز نرخ دلار را دارد", "۹۱٬۸۰۰" in usd_text)
        check("رسید تک‌سطری ارز نرخ طلا را به اشتباه چاپ نمی‌کند",
              "۷٬۴۵۰٬۰۰۰" not in usd_text and "۷٬۴۱۰٬۰۰۰" not in usd_text)
        check("رسید تک‌سطری ارز وزن طلای ساختگی ندارد",
              "وزن:" not in usd_text and "وزن طلا" not in usd_text)

        gold_blob, _ = c.raw("/api/gold/receipt.pdf?kind=customer&id=%d&ids=%d" % (cid, t_buy_deliv))
        gold_text = _pdf_read.text(gold_blob)
        check("رسید تک‌سطری طلا نرخ طلای معامله را دارد", "۷٬۴۱۰٬۰۰۰" in gold_text)
        check("رسید تک‌سطری طلا نرخ دلار را ندارد",
              "۹۱٬۸۰۰" not in gold_text and "۹۲٬۰۰۰" not in gold_text)


def main():
    os.environ.setdefault("MOHSEN_BASE_DIR", tempfile.mkdtemp(prefix="rcp-"))
    test_shaping()
    test_bidi()
    test_pdf_structure()
    test_round_trip()
    test_jalali_matches_the_app()
    test_money_format()
    test_many_pages()
    test_over_http()
    test_rates_labels_and_logo()

    print("\n" + "═" * 62)
    print("  %d گذشت، %d افتاد" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("   ✗ " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
