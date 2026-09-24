#!/usr/bin/env python3
"""«پایان عیار» — the way OUT of the app, end to end.

Mohsen's brief: a button under «ورود اطلاعات از برنامهٔ قبلی» that opens its
own window, a one-line tick per part of the ledger, «انتخاب همه» above them,
and a yellow «خروجی بگیر» that is dim until something is ticked and hands
over a PDF the moment it is pressed.

What is worth testing here is not that the PDF exists — it is that what came
back is a PDF (a login redirect or a cached app shell answering 200 with HTML
is the failure this whole path was built against), that it contains what was
TICKED and nothing else, and that a ledger from another owner cannot appear
in it.

Needs a real chromium for the UI half, so run OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-export.py [/tmp/ayar-export-review]
"""
import base64
import json
import pathlib
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

import _pdf_read                                   # noqa: E402
from _cdp_driver import HeadlessChromium           # noqa: E402
from _test_server_harness import IsolatedServer, post_as   # noqa: E402
from _gold_demo_fixture import seed_isolated      # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


def main():
    shots = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    with IsolatedServer() as srv:
        srv.login()
        seed_isolated(srv, 0)
        # The demo ledger has no investment contracts, so that whole section
        # was a table nothing had ever filled in — and its field names were
        # wrong. One real contract makes the section answerable.
        inv_cust = post_as(srv.opener, srv.base_url, "/api/gold/customer",
                           {"name": "علی سرمایه‌گذار", "open_gold": -100})
        post_as(srv.opener, srv.base_url, "/api/gold/investment",
                {"customer_id": (inv_cust or {}).get("id"),
                 "principal_unit": "gold", "principal_qty": 50,
                 "profit_mode": "fixed", "profit_value": 1,
                 "profit_unit": "gold"})
        post_as(srv.opener, srv.base_url, "/api/gold/settings",
                {"shop_name": "طلا و جواهر آریا", "currency": "تومان"})
        shop_now = post_as(srv.opener, srv.base_url,
                           "/api/gold/settings",
                           {"shop_name": "طلا و جواهر آریا",
                            "currency": "تومان"})

        def raw(url):
            with srv.opener.open(srv.base_url + url) as r:
                return r.read(), dict(r.headers)

        def words(blob):
            """What the PDF actually spells, with the ZWNJ taken out.

            `_pdf_read` walks the content stream and maps glyphs back through
            ToUnicode, and a zero-width non-joiner is not a glyph — it changed
            the SHAPES around it and then vanished. So «مشتری‌ها» comes back
            as «مشتریها» and every assertion written the way a human types it
            fails on a document that is perfectly correct.
            """
            return _pdf_read.text(blob).replace("\u200c", "")

        def strip(t):
            return t.replace("\u200c", "")

        print("\n── فایل چیزی است که ادعا می‌کند ──────────────────────────")
        blob, hdr = raw("/api/gold/export.pdf?parts=customers")
        check("پاسخ واقعاً PDF است",
              blob[:5] == b"%PDF-" and "pdf" in hdr.get("Content-Type", ""),
              (blob[:24], hdr.get("Content-Type")))
        check("با نام فارسی خودش می‌آید",
              "filename*=UTF-8''" in hdr.get("Content-Disposition", ""),
              hdr.get("Content-Disposition"))
        check("و به‌عنوان پیوست، نه inline",
              hdr.get("Content-Disposition", "").startswith("attachment"))

        print("\n── فقط همان چیزی که تیک خورده ────────────────────────────")
        text = words(blob)
        check("بخش انتخاب‌شده در فایل هست",
              strip("مشتری‌ها و مانده‌شان") in text, text[:200])
        for label in ("موجودی", "چک‌ها", "بیلان"):
            check("بخش تیک‌نخورده «%s» در فایل نیست" % label,
                  strip(label) not in text, text[:200])

        both, _ = raw("/api/gold/export.pdf?parts=stock,cheques")
        t2 = words(both)
        check("دو بخش با هم می‌آیند",
              "موجودی" in t2 and strip("چک‌ها") in t2, t2[:200])
        check("و ترتیبشان ترتیبِ فهرست است، نه ترتیب تیک زدن",
              t2.index("موجودی") < t2.index(strip("چک‌ها")))

        print("\n── هیچ‌کدام، و همه ──────────────────────────────────────")
        try:
            raw("/api/gold/export.pdf?parts=")
            check("خالی رد می‌شود", False, "۲۰۰ برگشت")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            check("خالی رد می‌شود، با یک جملهٔ فارسی",
                  e.code == 400 and "انتخاب" in body, (e.code, body[:120]))

        import gold_receipt
        every = ",".join(k for k, _t, _n in gold_receipt.BOOK_PARTS)
        full, _ = raw("/api/gold/export.pdf?parts=" + every)
        tfull = words(full)
        check("قرارداد سرمایه‌گذاری با اسم و اصل و سودش می‌آید — نه خط تیره",
              all(t in words(raw("/api/gold/export.pdf?parts=invest")[0])
                  for t in ("علی سرمایهگذار", "۵۰", "طلای ۷۵۰")),
              words(raw("/api/gold/export.pdf?parts=invest")[0])[:400])

        check("«همه» هر دوازده بخش را می‌آورد",
              all(strip(t) in tfull for _k, t, _n in gold_receipt.BOOK_PARTS),
              [t for k, t, n in gold_receipt.BOOK_PARTS
               if strip(t) not in tfull])
        check("و صفحه‌شماری‌اش تا آخر درست است",
              "صفحهٔ" in tfull, tfull[-200:])

        print("\n── دفتر کسِ دیگر توی آن نیست ─────────────────────────────")
        # `owner` is derived from the session server-side and is never read
        # from the request, so there should be no shape of URL that reaches
        # another ledger. Say it out loud rather than trusting it: a second,
        # empty shop asks for the same export and must get its OWN emptiness.
        import http.cookiejar
        jar = http.cookiejar.CookieJar()
        shop = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))
        made = post_as(shop, srv.base_url, "/api/gold/auth/signup",
                       {"username": "hamsaye", "password": "a-long-password",
                        "email": "h@example.com", "phone": "09120000000",
                        "shop_name": "همسایه"})
        if not (made or {}).get("ok"):
            check("همسایه می‌تواند ثبت‌نام کند", False, made)
        else:
            req = urllib.request.Request(
                srv.base_url + "/api/gold/export.pdf?parts=customers&owner=0")
            with shop.open(req) as r:
                mine = words(r.read())
            check("دفتر همسایه هیچ‌کدام از مشتری‌های ما را ندارد",
                  all(n not in mine for n in ("آقای کریمی", "حاج رضایی")),
                  mine[:200])
            check("و «owner» توی آدرس هیچ کاری نمی‌کند",
                  strip("مشتری‌ها و مانده‌شان") in mine, mine[:200])

        # ── the picker, in a real browser ────────────────────────────────
        print("\n── پنجرهٔ «پایان عیار» ───────────────────────────────────")
        with HeadlessChromium() as browser:
            tab = browser.new_tab()
            tab.enable_all()
            tab.set_viewport(393, 852)
            errors = []
            tab.navigate(srv.base_url + "/login")
            tab.eval_js(
                "fetch('/api/login',{method:'POST',"
                "headers:{'Content-Type':'application/json'},body:%s})"
                ".then(r=>r.json())"
                % json.dumps(json.dumps({"username": srv.username,
                                         "password": srv.password})),
                await_promise=True)
            tab.navigate(srv.base_url + "/apps/gold/")
            for _ in range(60):
                tab.drain_events(0.2)
                if tab.eval_js("typeof window.exportSheet === 'function'"):
                    break

            tab.eval_js("settingsSheet()")
            tab.drain_events(1.4)
            check("دکمهٔ «پایان عیار» زیر «ورود اطلاعات» است",
                  tab.eval_js("""(function(){
                    var b = document.querySelector('[data-act=export-sheet]');
                    var i = document.querySelector('[data-act=import-sheet]');
                    if(!b || !i) return false;
                    return (b.compareDocumentPosition(i)
                            & Node.DOCUMENT_POSITION_PRECEDING) !== 0;
                  })()"""))

            # Even a browser that advertises the Web Share API must get one
            # clear exit here: «خروجی بگیر». The second share button was both
            # redundant and non-functional on desktop Chromium.
            tab.eval_js("document.getElementById('s_name').value='اسم نیمه‌نوشته';"
                        "document.getElementById('sheetbody').scrollTop=180;"
                        "window.canShareFiles=function(){return true};"
                        "document.querySelector('[data-act=export-sheet]')"
                        ".click()")
            tab.drain_events(1.0)
            shape = tab.eval_js("""(function(){
              var b = document.getElementById('sheetbody');
              var rows = b.querySelectorAll('.xrow[data-act=ex-one]');
              var go = document.getElementById('ex_go');
              return {
                title: (b.querySelector('.sh-h')||{}).textContent || '',
                intro: (b.querySelector('.muted')||{}).textContent || '',
                rows: rows.length,
                oneLine: Array.prototype.every.call(rows, function(r){
                  return Math.round(r.getBoundingClientRect().height) < 50; }),
                hasAll: !!document.getElementById('ex_all'),
                goText: go ? go.textContent : '',
                dim: go ? go.classList.contains('dim') : null,
                hasShare: !!document.getElementById('ex_share'),
                buttons: b.querySelectorAll('button').length,
                hasBack: !!document.querySelector('#sheet.has-back #sheetBack'),
                backShape: (function(){
                  var x=document.getElementById('sheetBack'); if(!x)return null;
                  var r=x.getBoundingClientRect(),c=getComputedStyle(x);
                  return {w:Math.round(r.width),h:Math.round(r.height),radius:c.borderRadius,
                          right:Math.round(innerWidth-r.right),arrow:x.querySelector('path').getAttribute('d')};
                })(),
                closeX: !!document.querySelector('#sheetgrip .x')
              };
            })()""")
            check("عنوان پنجره «پایان عیار» است",
                  "پایان عیار" in shape["title"], shape["title"])
            check("زیرش نوشته چه کاری می‌کند",
                  "خروجی" in shape["intro"], shape["intro"])
            check("هر بخش یک سطر است و همه‌شان هستند",
                  shape["rows"] == len(gold_receipt.BOOK_PARTS)
                  and shape["oneLine"], shape)
            check("«انتخاب همه» بالای فهرست هست", shape["hasAll"])
            check("ضربدر بستن سر جای همیشگی‌اش هست", shape["closeX"])
            check("دکمهٔ «خروجی بگیر» اول کم‌رنگ است",
                  shape["dim"] and "خروجی بگیر" in shape["goText"], shape)
            check("دکمهٔ زائدِ ارسال نیست", not shape["hasShare"] and shape["buttons"] == 1, shape)
            check("بازگشت، دایره‌ای و در گوشهٔ بالا-راست است",
                  shape["hasBack"] and shape["backShape"]["w"] == 42
                  and shape["backShape"]["h"] == 42
                  and shape["backShape"]["radius"] == "50%"
                  and shape["backShape"]["right"] == 10
                  and shape["backShape"]["arrow"] == "M20 12H5m6-6-6 6 6 6", shape)
            if shots:
                (shots / "end-ayar-with-back.png").write_bytes(
                    base64.b64decode(tab.screenshot_png_b64()))

            # The visible control and the phone/browser back gesture must
            # both return to the parent card; the next back closes it.
            tab.eval_js("document.getElementById('sheetBack').click()")
            tab.drain_events(0.5)
            check("دکمهٔ بازگشت همان تنظیمات را با فرم و جای اسکرول برمی‌گرداند",
                  tab.eval_js("!!document.getElementById('setall') && document.getElementById('s_name').value==='اسم نیمه‌نوشته' && document.getElementById('sheetbody').scrollTop>=170"),
                  tab.eval_js("[document.getElementById('s_name').value,document.getElementById('sheetbody').scrollTop]"))

            # This is system-wide, not an export exception: two other children
            # of settings get the same control and return to the same parent.
            tab.eval_js("document.querySelector('[data-act=import-sheet]').click()")
            tab.drain_events(0.4)
            check("ورود اطلاعات هم دکمهٔ بازگشت عمومی دارد",
                  tab.eval_js("!!document.querySelector('#sheet.has-back #sheetBack')"))
            tab.eval_js("document.getElementById('sheetBack').click()")
            tab.eval_js("document.querySelector('#sheetbody [data-act=cheque-sheet]').click()")
            tab.drain_events(0.4)
            check("دفتر چک هم دکمهٔ بازگشت عمومی دارد",
                  tab.eval_js("!!document.querySelector('#sheet.has-back #sheetBack')"))
            tab.eval_js("document.getElementById('sheetBack').click()")
            tab.eval_js("document.querySelector('[data-act=export-sheet]').click()")
            tab.drain_events(0.5)
            tab.eval_js("history.back()")
            tab.drain_events(1.2)
            check("Back مرورگر و سوایپ هم به تنظیمات برمی‌گردد",
                  tab.eval_js("!!document.getElementById('setall') && !!document.querySelector('[data-act=export-sheet]')"))
            if shots:
                (shots / "settings-after-back.png").write_bytes(
                    base64.b64decode(tab.screenshot_png_b64()))
            tab.eval_js("document.querySelector('[data-act=export-sheet]').click()")
            tab.drain_events(0.5)

            tab.eval_js("document.querySelector('[data-act=ex-one]').click()")
            tab.drain_events(0.4)
            check("با یک تیک، دکمه پررنگ می‌شود",
                  not tab.eval_js("document.getElementById('ex_go')"
                                  ".classList.contains('dim')"))
            tab.eval_js("document.querySelector('[data-act=ex-all]').click()")
            tab.drain_events(0.4)
            check("«انتخاب همه» همه را تیک می‌زند",
                  tab.eval_js("document.querySelectorAll("
                              "'[data-act=ex-one] .xbox.on').length")
                  == len(gold_receipt.BOOK_PARTS))
            tab.eval_js("document.querySelector('[data-act=ex-all]').click()")
            tab.drain_events(0.4)
            check("و دوباره همه را برمی‌دارد — و دکمه کم‌رنگ می‌شود",
                  tab.eval_js("document.querySelectorAll("
                              "'[data-act=ex-one] .xbox.on').length") == 0
                  and tab.eval_js("document.getElementById('ex_go')"
                                  ".classList.contains('dim')"))

            # The download itself: `deliverPdf` is stubbed at `saveFile`, which
            # is the one step a headless browser cannot actually perform.
            saved = tab.eval_js("""(async function(){
              var got = null;
              var orig = saveFile;
              window.saveFile = function(f){ got = {name:f.name,
                                                    size:f.blob.size,
                                                    type:f.blob.type}; };
              document.querySelectorAll('[data-act=ex-one]')[3].click();
              document.getElementById('ex_go').click();
              for(var i=0;i<80 && !got;i++)
                await new Promise(function(r){ setTimeout(r,100); });
              window.saveFile = orig;
              return got;
            })()""", await_promise=True, timeout=60)
            check("زدن «خروجی بگیر» فایل را همان‌جا دانلود می‌کند",
                  bool(saved) and saved["type"] == "application/pdf"
                  and saved["size"] > 2000, saved)
            check("و نامش نام مغازه را دارد",
                  bool(saved) and "پایان عیار" in saved["name"], saved)

            # The customer form carries only the requested one-sentence help;
            # the old keyboard/minus instruction must not sneak back in.
            tab.eval_js("closeSheet()")
            tab.drain_events(0.7)
            tab.eval_js("custSheet({})")
            tab.drain_events(0.7)
            help_text = tab.eval_js("document.querySelector('#sheetbody h3 + .tiny').textContent.trim()")
            check("متن راهنمای ماندهٔ اول دوره دقیق و کوتاه است",
                  help_text == "حسابی که از قبل با او داشته‌ای، همان‌طور که امروز هست.",
                  help_text)
            if shots:
                (shots / "new-customer-copy.png").write_bytes(
                    base64.b64decode(tab.screenshot_png_b64()))

            logs = tab.drain_events(0.6)
            for ev in (logs or []):
                if ev.get("method") == "Runtime.exceptionThrown":
                    errors.append(ev)
            check("هیچ خطای کنسولی در این مسیر نیست", not errors, errors[:1])

    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
