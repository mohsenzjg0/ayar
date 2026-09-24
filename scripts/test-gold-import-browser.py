#!/usr/bin/env python3
"""Drive «ورود اطلاعات از برنامهٔ قبلی» in a real browser, and look at it.

The API suite proves the numbers arrive. This one proves a person can get
them there: the invitation appears on خانه while the ledger is nearly empty
and goes away after the tenth row, the door in تنظیمات is always open, the
file picker takes a real 10MB backup, every stage says what it is doing, the
preview shows what will be created, and the ring reaches 100٪.

Screenshots of each stage land in data/shots/import/ so they can be looked at.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-import-browser.py
"""
import base64
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium            # noqa: E402
from _test_server_harness import IsolatedServer     # noqa: E402

PASS, FAIL = [], []
SAMPLE = os.environ.get("GOLD_IMPORT_SAMPLE") or str(
    pathlib.Path(__file__).resolve().parent.parent / "data" / "test-fixtures"
    / "gold-sample.bak")
SHOTS = pathlib.Path("/opt/mohsen-app/data/shots/import")


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✓ " if ok else "  ✗ ") + name + ("" if ok else "  → %s" % (detail,)))
    return ok


def shot(tab, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    png = base64.b64decode(tab.screenshot_png_b64())
    (SHOTS / (name + ".png")).write_bytes(png)
    return len(png)


def wait_for(tab, js, secs=25, every=0.25):
    end = time.time() + secs
    while time.time() < end:
        try:
            if tab.eval_js(js):
                return True
        except Exception:
            pass
        time.sleep(every)
    return False


def click(tab, selector):
    return tab.eval_js(
        "(function(){var e=document.querySelector(%s);"
        "if(!e) return false; e.click(); return true;})()" % json.dumps(selector))


def text_of(tab, selector):
    return tab.eval_js(
        "(function(){var e=document.querySelector(%s);"
        "return e? e.innerText : '';})()" % json.dumps(selector)) or ""


def main():
    if not os.path.exists(SAMPLE):
        print("نمونهٔ پشتیبان پیدا نشد: %s" % SAMPLE)
        return 2
    os.environ.pop("MOHSEN_BASE_DIR", None)
    errors = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        srv.post("/api/gold/auth/signup", {
            "username": "shopkeeper", "password": "hunter22222",
            "email": "s@test.example", "phone": "09120000333",
            "display": "shopkeeper"})

        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(393, 852)

        def collect():
            """Pump the console, then take anything the page complained about.

            The driver accumulates onto the tab, so the lists are drained
            rather than read — a message counted twice would look like two
            different faults on two different screens."""
            tab.drain_events(0.25)
            for kind, text in tab.console_messages:
                if kind in ("error", "assert"):
                    errors.append(text[:200])
            tab.console_messages.clear()
            for ex in tab.exceptions:
                errors.append(ex[:200])
            tab.exceptions.clear()

        # Sign in through the app's own door so the page holds a real cookie,
        # then let it boot: the wizard is only reachable from a live session.
        tab.navigate(srv.base_url + "/apps/gold/login")
        wait_for(tab, "!!document.getElementById('i_user')", 15)
        tab.eval_js(
            "fetch('/api/gold/auth/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "credentials:'same-origin',"
            # By address: a username reaches no account any more, so this
            # login quietly returned 401 and the page then sat on the login
            # screen with no `S.data` — «برنامه بالا نیامد», one screen away
            # from where the fault actually was.
            "body:JSON.stringify({username:'s@test.example',"
            "password:'hunter22222'})}).then(function(r){return r.json();})",
            await_promise=True, timeout=25)
        tab.navigate(srv.base_url + "/apps/gold/")
        if not wait_for(tab, "!!(window.S && S.data)", 25):
            check("برنامه بالا آمد", False, "S.data نیامد")
            return 1
        collect()

        print("\n── خانه، وقتی دفتر هنوز خالی است ────────────────────────")
        home = text_of(tab, "#app")
        check("کارت «دفتری از قبل داری؟» روی خانه هست",
              "دفتری از قبل داری" in home, home[:160])
        check("دکمهٔ انتخاب فایل روی همان کارت هست",
              tab.eval_js("!!document.querySelector"
                          "('.impinvite [data-act=\\'import-sheet\\']')"))
        shot(tab, "01-home-invite")

        print("\n── همان در، در تنظیمات ──────────────────────────────────")
        click(tab, "[data-act='settings-sheet']")
        wait_for(tab, "!!document.querySelector('.sheet.open')", 8)
        time.sleep(0.6)
        check("«ورود اطلاعات از برنامهٔ قبلی» در تنظیمات هم هست",
              tab.eval_js("!!document.querySelector"
                          "('[data-act=\\'import-sheet\\']')"))
        shot(tab, "02-settings-door")

        print("\n── جادوگر: مرحله به مرحله ───────────────────────────────")
        click(tab, "[data-act='import-sheet']")
        wait_for(tab, "!!document.getElementById('impFile')", 8)
        time.sleep(0.5)
        body = text_of(tab, "#impBody")
        check("سه مرحله از اول توضیح داده می‌شود",
              "فایل را می‌فرستی" in body and "تو تأیید می‌کنی" in body, body[:200])
        check("فرمت‌های پذیرفته‌شده گفته می‌شود", "BAK" in body, body[-200:])
        shot(tab, "03-wizard-intro")

        # Hand the real file to the real <input type=file>.
        node = tab.send("DOM.getDocument", {"depth": -1})
        root = node["root"]["nodeId"]
        got = tab.send("DOM.querySelector",
                       {"nodeId": root, "selector": "#impFile"})
        tab.send("DOM.setFileInputFiles",
                 {"nodeId": got["nodeId"], "files": [SAMPLE]})

        # Stage 1 — the bytes going up. Catch the ring mid-flight.
        seen_upload = wait_for(
            tab, "(function(){var t=document.getElementById('impBody');"
                 "return !!t && /فرستادن/.test(t.innerText);})()", 12, 0.05)
        check("مرحلهٔ ۱ (فرستادن فایل) روی صفحه دیده شد", seen_upload,
              text_of(tab, "#impBody")[:160])
        shot(tab, "04-uploading")

        # Stage 2 — the server narrating what it opens.
        msgs = set()
        end = time.time() + 40
        reached_preview = False
        while time.time() < end:
            t = text_of(tab, "#impBody")
            if "فایل خوانده شد" in t:
                reached_preview = True
                break
            if "خواندن" in t or "حساب" in t:
                msgs.add(t.split("\n")[-1][:60])
            time.sleep(0.12)
        check("مرحلهٔ ۲ (خواندن) پیام‌های واقعی نشان داد", len(msgs) >= 1,
              sorted(msgs)[:3])
        if not check("پیش‌نمایش آمد", reached_preview,
                     text_of(tab, "#impBody")[:200]):
            return 1
        time.sleep(0.5)
        collect()
        shot(tab, "05-preview-top")

        pv = text_of(tab, "#impBody")
        check("برنامهٔ مبدأ نام برده می‌شود", "طلافروشی" in pv, pv[:120])
        check("مغازهٔ داخل فایل نشان داده می‌شود",
              "طلا و سکه طلاساز" in pv, pv[:300])
        check("مقابلهٔ مانده با اسناد به کاربر گفته می‌شود",
              "مقابله" in pv or "تأیید شد" in pv, pv[:400])
        check("واحد پول و دلیلش گفته می‌شود",
              "واحد پول" in pv and "ریال" in pv, pv[:600])
        check("۵۱۷ مشتری در پیش‌نمایش شمرده شده",
              "۵۱۷" in pv, [l for l in pv.split("\n") if "مشتری" in l][:3])
        check("هشدار «اسناد وارد نمی‌شوند» دیده می‌شود",
              "افتتاحیه" in pv and "سند" in pv)

        groups = tab.eval_js(
            "Array.from(document.querySelectorAll('[data-imp-group]'))"
            ".map(function(c){return [c.getAttribute('data-imp-group'),"
            "c.checked];})")
        picked = dict(groups or {})
        check("مشتری‌ها و حساب‌ها پیش‌فرض تیک دارند",
              picked.get("customers") and picked.get("banks"), groups)
        check("حساب‌های داخلی و سکه‌ها پیش‌فرض تیک ندارند",
              picked.get("internal") is False and picked.get("coins") is False,
              groups)

        # scroll the preview so the group cards are in the picture
        tab.eval_js("var b=document.getElementById('sheetbody');"
                    "if(b) b.scrollTop = 760;")
        time.sleep(0.45)
        check("پیش‌نمایش اسکرول شد و کارت دسته‌ها آمد",
              tab.eval_js("(document.getElementById('sheetbody')||{})"
                          ".scrollTop > 300"),
              tab.eval_js("(document.getElementById('sheetbody')||{}).scrollTop"))
        shot(tab, "06-preview-groups")

        # The same preview on a desktop and in daylight. A wizard that is only
        # ever looked at on a dark 393px phone is a wizard that has only been
        # looked at once.
        tab.set_viewport(1280, 900)
        time.sleep(0.5)
        shot(tab, "06b-preview-desktop")
        wide = tab.eval_js(
            "(function(){var b=document.getElementById('impBody');"
            "if(!b) return null; var r=b.getBoundingClientRect();"
            "return {w:Math.round(r.width), over:"
            "document.documentElement.scrollWidth >"
            " document.documentElement.clientWidth};})()")
        check("روی دسکتاپ، کارت پهنای معقول دارد و صفحه افقی اسکرول نمی‌شود",
              wide and wide["w"] <= 900 and not wide["over"], wide)

        tab.eval_js("applyTheme('light', false);")
        time.sleep(0.5)
        shot(tab, "06c-preview-light")
        # Nothing may be painted onto its own colour: a white card on white is
        # a card nobody can read, and it is invisible to every other check.
        dim = tab.eval_js(r"""
          (function(){
            function rgb(s){var m=String(s).match(/rgba?\(([^)]+)\)/);
              if(!m) return null; var p=m[1].split(',').map(parseFloat);
              return {r:p[0],g:p[1],b:p[2],a:p.length>3?p[3]:1};}
            function lum(c){var f=function(v){v/=255;
              return v<=0.03928? v/12.92 : Math.pow((v+0.055)/1.055,2.4);};
              return 0.2126*f(c.r)+0.7152*f(c.g)+0.0722*f(c.b);}
            function bg(el){var n=el,st=[];
              while(n&&n.nodeType===1){var c=rgb(getComputedStyle(n).backgroundColor);
                if(c&&c.a>0.95) {st.push(c); break;} n=n.parentElement;}
              return st[0]||{r:255,g:255,b:255};}
            var bad=[];
            var els=document.querySelectorAll('#impBody b, #impBody span,'
              +' #impBody .tiny, #impBody h3, #impBody .impmsg, #impBody .imphead');
            for(var i=0;i<els.length;i++){
              var e=els[i]; var t=(e.innerText||'').trim();
              if(!t||e.offsetParent===null) continue;
              var cs=getComputedStyle(e);
              if(parseFloat(cs.opacity)<0.5) continue;
              var fg=rgb(cs.color); if(!fg) continue;
              var l1=lum(fg), l2=lum(bg(e));
              var ratio=(Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05);
              if(ratio<2.4) bad.push(t.slice(0,22)+' · '+cs.color+' · '
                +ratio.toFixed(2));
            }
            return bad;})()
        """)
        check("در حالت روز، هر نوشته‌ای روی زمینه‌اش خوانده می‌شود",
              not dim, (dim or [])[:4])
        tab.eval_js("applyTheme('dark', false);")
        tab.set_viewport(393, 852)
        time.sleep(0.5)

        # the unit switch actually re-renders the numbers
        before = text_of(tab, "#impBody")
        click(tab, "[data-act='imp-unit'][data-toman='1']")
        time.sleep(0.4)
        after = text_of(tab, "#impBody")
        check("انتخاب «تومان» عددهای پیش‌نمایش را عوض می‌کند",
              before != after, "بدون تغییر")
        click(tab, "[data-act='imp-unit'][data-toman='0']")
        time.sleep(0.3)

        # ticking a group off greys its card
        click(tab, "[data-imp-group='banks']")
        time.sleep(0.35)
        check("برداشتن تیک، کارت آن دسته را کم‌رنگ می‌کند",
              tab.eval_js(
                  "(function(){var c=document.querySelector"
                  "('[data-imp-group=\\'banks\\']');"
                  "return c && !c.closest('.impgroup').classList"
                  ".contains('on');})()"))
        click(tab, "[data-imp-group='banks']")
        time.sleep(0.35)
        shot(tab, "07-preview-picked")

        print("\n── ثبت ──────────────────────────────────────────────────")
        click(tab, "[data-act='imp-go']")
        seen_write = wait_for(
            tab, "(function(){var t=document.getElementById('impBody');"
                 "return !!t && /وارد کردن اطلاعات/.test(t.innerText);})()",
            10, 0.05)
        check("مرحلهٔ ۳ (وارد کردن) روی صفحه دیده شد", seen_write,
              text_of(tab, "#impBody")[:160])
        shot(tab, "08-writing")

        # Deliberately NOT a text match: the progress footer says «تا تمام
        # شدن این مرحله صفحه را نبند», which contains the very phrase the
        # finished screen shows, and a substring test passes at 62٪.
        t0 = time.time()
        done = wait_for(tab, "!!document.querySelector('.impring.done')",
                        120, 0.2)
        check("ثبت تمام شد و گزارش آمد (%.0f ثانیه)" % (time.time() - t0),
              done, text_of(tab, "#impBody")[:200])
        time.sleep(0.5)
        collect()
        shot(tab, "09-done")

        # The tick inside the green disc is drawn by a glyph over a painted
        # background, and «the element exists with color:#fff» is not the same
        # claim as «you can see a tick». Photograph the disc and look for
        # near-white pixels inside it.
        box = tab.eval_js(
            "(function(){var r=document.querySelector('.impring.done');"
            "if(!r) return null; var b=r.getBoundingClientRect();"
            "return {x:b.x, y:b.y, width:b.width, height:b.height};})()")
        if check("حلقهٔ سبزِ پایان روی صفحه هست", bool(box), box):
            png = base64.b64decode(tab.screenshot_png_b64(
                clip=dict(box, scale=2)))
            (SHOTS / "09b-ring.png").write_bytes(png)
            from PIL import Image                       # noqa: PLC0415
            import io as _io                            # noqa: PLC0415
            im = Image.open(_io.BytesIO(png)).convert("RGB")
            w, hgt = im.size
            pale = 0
            for yy in range(int(hgt * 0.3), int(hgt * 0.7)):
                for xx in range(int(w * 0.3), int(w * 0.7)):
                    r_, g_, b_ = im.getpixel((xx, yy))
                    if r_ > 200 and g_ > 200 and b_ > 200:
                        pale += 1
            check("تیکِ سفید واقعاً داخل حلقه دیده می‌شود", pale > 40, pale)

        rep = text_of(tab, "#impBody")
        check("گزارش می‌گوید چند مشتری ساخته شد",
              "مشتری" in rep and "۵۱۷" in rep, rep[:300])
        check("هم‌نام‌های جدا شده گزارش می‌شوند", "هم‌نام" in rep, rep[:400])

        print("\n── بعد از ورود ──────────────────────────────────────────")
        click(tab, "[data-act='imp-close-go']")
        wait_for(tab, "S.view==='cust'", 8)
        time.sleep(0.8)
        cust = text_of(tab, "#app")
        check("صفحهٔ مشتری‌ها پر است",
              "زاهدي" in cust or "۵۱۷" in cust or len(cust) > 400, cust[:200])
        shot(tab, "10-customers")

        tab.eval_js("S.view='home'; render();")
        time.sleep(0.7)
        home2 = text_of(tab, "#app")
        check("کارت دعوت از خانه رفت، چون دفتر دیگر خالی نیست",
              "دفتری از قبل داری" not in home2, home2[:200])
        check("ولی در تنظیمات هنوز هست",
              tab.eval_js("settingsCoreHTML(S.data)+settingsAdminHTML(S.data)")
              .find("import-sheet") > 0)
        shot(tab, "11-home-after")

        collect()
        check("هیچ خطای کنسولی در تمام مسیر نبود", not errors, errors[:2])

    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("  عکس‌ها: %s" % SHOTS)
    print("═" * 62)
    for f in FAIL:
        print("  ✗ " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
