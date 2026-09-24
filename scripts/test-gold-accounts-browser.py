#!/usr/bin/env python3
"""Drive «عیار»'s account screens in a real headless browser.

The API suite (test-gold-shop.py) proves the RULES are right: that an expired
demo cannot write, that a code is single-use, that an admin can step into
somebody else's ledger. It proves nothing about whether any of that is
reachable with a thumb — a gate that the server enforces correctly and the app
never shows is an app that says «خطا» and stops.

So this drives the whole shape of it: sign up on the real form, watch the demo
strip count down, get refused and see the wall, be asked for an email and
answer it, then log in as the admin and run somebody else's account from the
console. Every screen it opens is also contrast-audited in both themes, and
any console error anywhere fails the run.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-accounts-browser.py
"""
import json
import pathlib
import re
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

def _contrast_js():
    """Borrow the ledger suite's measured-contrast audit rather than copy it.

    Two definitions of «readable» drift apart, and the one that drifts is
    always the one nobody is looking at. Lifted by slicing the source instead
    of importing the module, because importing that file by path would also
    define its `main()` — and a suite that starts a second server on import is
    a suite that hangs.
    """
    src = pathlib.Path(__file__).with_name(
        "test-gold-shop-browser.py").read_text(encoding="utf-8")
    ns = {}
    exec(src[src.index('CONTRAST_JS = r"""'):src.index("def check(")], ns)
    return ns["CONTRAST_JS"]


try:
    CONTRAST_JS = _contrast_js()
except Exception as exc:                                   # pragma: no cover
    CONTRAST_JS = None
    print("  ! could not load the contrast audit:", exc)

PASS, FAIL = [], []
# The signup form stopped ASKING for a username (2026-09-06): an account is
# its email and its phone, and the name is derived from the number. So the
# fixture no longer types one, and «username» here is what the server will
# make of the phone — which is what the admin console displays.
USER = {"email": "karimi@shop.ir", "phone": "09123456789",
        "password": "mohsen-gold-1404"}
USER["username"] = "u" + USER["phone"]


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


def audit(tab, where, minimum=4.0):
    if not CONTRAST_JS:
        return
    tab.eval_js(CONTRAST_JS)
    bad = json.loads(tab.eval_js(
        "JSON.stringify(contrastAudit(%s))" % minimum))
    check("«%s» همهٔ متن‌هایش خوانا است" % where, not bad, bad[:4])


def text(tab):
    return tab.eval_js("document.body.innerText")


def wait_for(tab, expr, want, timeout=25.0, step=0.25):
    """Poll a JS expression until it equals `want`. Returns the last value.

    Every «did the app get there yet» assertion in this file used to be a
    fixed `drain_events(n)`, which measures the box's mood as much as the
    app's behaviour.
    """
    deadline = time.time() + timeout
    value = None
    while time.time() < deadline:
        try:
            value = tab.eval_js(expr)
        except Exception:
            value = None
        if value == want:
            return value
        time.sleep(step)
    return value


def main():
    # The build customers run today still has the old Pro showroom; «pro_hub»
    # (its replacement) is covered by scripts/test-gold-pro-hub-browser.py.
    with IsolatedServer(extra_env={"AYAR_PREVIEW_HOLD": "pro_hub",
                                   "AYAR_EMAIL_VERIFY_OFF": ""}) as srv, HeadlessChromium() as browser:
        srv.login()                       # the admin lives on the python side
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)

        # ── the front door ──────────────────────────────────────────────
        print("\n── درِ ورودی ────────────────────────────────────────────────")
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(1.4)
        check("صفحهٔ ورود باز می‌شود",
              "عیار" in tab.eval_js("document.title"),
              tab.eval_js("document.title"))
        check("آیکون تازه روی صفحه است و واقعاً بار شده",
              tab.eval_js("(function(){var m=document.querySelector('.mark');"
                          "return !!m && m.naturalWidth > 0;})()"))
        # The official transparent crest, whichever encoding it ships in —
        # the artwork moved from PNG to WebP and the point of the check is
        # that the login page uses the real mark, not which file it is.
        check("صفحهٔ ورود از نشان شفاف رسمی استفاده می‌کند",
              re.search(r"/apps/gold/mark[^\"']*\.(png|webp)",
                        tab.eval_js("document.querySelector('.mark')"
                                    ".getAttribute('src')") or ""),
              tab.eval_js("document.querySelector('.mark').getAttribute('src')"))
        audit(tab, "ورود")

        tab.eval_js("tab('up')")
        tab.drain_events(0.5)
        page = text(tab)
        check("فرم ثبت‌نام ایمیل و موبایل می‌خواهد",
              "ایمیل" in page and "شمارهٔ موبایل" in page)
        check("و دیگر کد دعوت نمی‌خواهد", "کد دعوت" not in page)
        check("و ۳۰ روز دمو را وعده می‌دهد", "۳۰ روز" in page, page[:200])
        audit(tab, "ساخت حساب")

        # The three-step reset, driven end to end.
        tab.eval_js("tab('fg')")
        tab.drain_events(0.5)
        audit(tab, "بازیابی رمز")
        tab.eval_js("$('g_ident').value=%s;$('form-fg').requestSubmit()"
                    % json.dumps("nobody@nowhere.io"))
        tab.drain_events(1.4)
        check("برای حسابِ ناموجود هم صفحهٔ کد باز می‌شود (لو نمی‌دهد)",
              tab.eval_js("document.getElementById('pane-cd')"
                          ".classList.contains('on')"))
        # Two clocks, and they say two different things. The resend wait used
        # to BE the code's ten-minute life wearing the label «اعتبار کد»; it
        # is its own two minutes now, and the code's life is the line under it.
        check("شمارش «زمان باقی‌مانده برای درخواست کد بعدی» راه افتاده",
              "زمان باقی‌مانده برای درخواست کد بعدی" in tab.eval_js(
                  "document.getElementById('t_resend').textContent"),
              tab.eval_js("document.getElementById('t_resend').textContent"))
        check("و اعتبار کد خط جدای خودش را دارد",
              "اعتبار کد" in tab.eval_js(
                  "document.getElementById('t_life').textContent"),
              tab.eval_js("document.getElementById('t_life').textContent"))
        check("«ارسال دوباره» تا پایان مهلت دو دقیقه‌ای غیرفعال است",
              tab.eval_js("document.getElementById('resend').disabled"))
        check("شش خانهٔ کد هست",
              tab.eval_js("document.getElementById('otp').children.length") == 6)
        # A code pasted whole lands in one box; it has to spread itself.
        tab.eval_js("(function(){var b=document.getElementById('otp').children[0];"
                    "b.value='۱۲۳۴۵۶';b.dispatchEvent("
                    "new Event('input',{bubbles:true}));})()")
        tab.drain_events(0.4)
        check("کدِ چسبانده‌شده در شش خانه پخش می‌شود و فارسی هم لاتین می‌شود",
              tab.eval_js("[].map.call(document.getElementById('otp').children,"
                          "function(b){return b.value;}).join('')") == "123456",
              tab.eval_js("[].map.call(document.getElementById('otp').children,"
                          "function(b){return b.value;}).join('')"))
        audit(tab, "خانه‌های کد")

        # ── signup, and the demo that comes with it ─────────────────────
        print("\n── نسخهٔ دمو ────────────────────────────────────────────────")
        tab.eval_js("tab('up')")
        tab.drain_events(0.4)
        tab.eval_js(
            "$('u_email').value=%s;$('u_phone').value=%s;"
            "$('u_pass').value=%s;$('u_pass2').value=%s;"
            "$('form-up').requestSubmit()"
            % tuple(json.dumps(USER[k]) for k in
                    ("email", "phone", "password", "password")))
        # «تأیید ایمیل»: the form mails a code first and the six boxes take
        # it. The isolated server has no mail key, so the admin console (the
        # python side) reads the code out loud, exactly as it would for a
        # shop whose mail did not arrive.
        wait_for(tab, "!!(window.CD && CD.mode === 'signup' && CD.ticket)", True)
        check("ثبت‌نام اول کد تأیید را به ایمیل می‌فرستد",
              tab.eval_js("document.getElementById('pane-cd').classList.contains('on')"))
        ticket = tab.eval_js("CD.ticket")
        code = [r["code"] for r in srv.get("/api/gold/state")["state"]["admin"]["resets"]
                if r["ticket"] == ticket]
        tab.eval_js("otpFill(%s, 0)" % json.dumps(code[0] if code else ""))
        # Polled, not slept on. Signup pays a full PBKDF2 and then navigates,
        # and on a one-core box a fixed 2.4s is a coin toss — this step was
        # failing on master for that reason alone and taking the rest of the
        # suite down with it.
        where = wait_for(tab, "location.pathname", "/apps/gold/")
        check("بعد از ثبت‌نام، خودِ اپ باز می‌شود",
              where == "/apps/gold/", where)
        wait_for(tab, "!!(window.S && S.data && S.data.session)", True)
        check("دفتر تازه دکمهٔ داده نمونه ندارد",
              not tab.eval_js("!!document.querySelector('[data-act=demo]')"))
        seed_tab(srv, tab)
        wait_for(tab, "(S && S.data && S.data.customers"
                      " && S.data.customers.length) >= 5", True)
        check("دفترش پر شد", tab.eval_js("S.data.customers.length") >= 5)

        strip = tab.eval_js(
            "(function(){var b=document.querySelector('.planbar');"
            "return b ? b.textContent : '';})()")
        check("نوار روزهای باقی‌مانده بالای صفحه است",
              "۳۰" in strip and "روز" in strip, strip)
        check("و روزها را هم نشان می‌دهد، نه فقط می‌گوید",
              tab.eval_js("(function(){var i=document.querySelector("
                          "'.planbar .meter i');return i ? i.style.width : '';"
                          "})()") == "100%")
        check("و راهی به نسخهٔ حرفه‌ای دارد",
              tab.eval_js("!!document.querySelector('[data-act=pro-sheet]')"))
        check("نوار دمو روی همهٔ تب‌ها هست",
              tab.eval_js("S.view='bal';render();"
                          "!!document.querySelector('.planbar')"))
        audit(tab, "خانه در نسخهٔ دمو")

        # Nothing is locked while the trial is live.
        tab.eval_js("S.view='home';render();"
                    "push('customer',{name:'مشتری آزمایشی'},'ثبت شد')")
        tab.drain_events(1.8)
        check("در دمو، ثبت کاملاً باز است",
              tab.eval_js("S.data.customers.some(function(c){"
                          "return c.name==='مشتری آزمایشی';})"))

        # ── the sound and motion switches ───────────────────────────────
        # Their own presented card off خانه now — the 🔊 of the four options —
        # rather than a block at the bottom of ابزار.
        print("\n── صدا و حس ────────────────────────────────────────────────")
        tab.eval_js("closeSheet();S.view='home';render();fxSheet()")
        tab.drain_events(1.0)
        check("جلوه‌ها، بخش صدا و لرزش و حرکت دارد",
              "صدا" in tab.eval_js(
                  "document.getElementById('sheetbody').textContent"))
        for act, key in (("fx-sound", "goldFxSound"),
                         ("fx-haptics", "goldFxHaptics"),
                         ("fx-motion", "goldFxMotion")):
            tab.eval_js("document.querySelector('[data-act=%s]').click()" % act)
            tab.drain_events(0.6)
            check("سوییچ %s خاموش می‌شود و می‌ماند" % act,
                  tab.eval_js("localStorage.getItem('%s')" % key) == "off",
                  tab.eval_js("localStorage.getItem('%s')" % key))
            if act == "fx-motion":
                check("خاموشی حرکت همان لحظه روی کل سند اعمال می‌شود",
                      tab.eval_js("document.documentElement.classList"
                                  ".contains('motion-off')"))
            tab.eval_js("document.querySelector('[data-act=%s]').click()" % act)
            tab.drain_events(0.6)
            check("و دوباره روشن می‌شود" ,
                  tab.eval_js("localStorage.getItem('%s')" % key) == "on")
        check("خاموش کردن «حرکت»، انیمیشن‌ها را هم خاموش می‌کند",
              tab.eval_js("(function(){localStorage.setItem('goldFxMotion','off');"
                          "var r=reduced();localStorage.setItem("
                          "'goldFxMotion','on');return r;})()") is True)
        audit(tab, "کارت جلوه‌ها")
        tab.eval_js("closeSheet()")
        tab.drain_events(0.5)

        # ── the trial running out ───────────────────────────────────────
        print("\n── وقتی دمو تمام می‌شود ─────────────────────────────────────")
        uid = [u for u in srv.get("/api/gold/state")["state"]["admin"]["users"]
               if u["username"] == USER["username"]][0]["id"]
        srv.post("/api/gold/admin/user/plan",
                 {"id": uid, "plan": "demo", "until": "2020-01-01"})
        tab.eval_js("S.view='home';render();api('state').then(render)")
        tab.drain_events(1.6)
        check("نوار قرمز می‌شود",
              tab.eval_js("!!document.querySelector('.planbar.hot')"))
        before = tab.eval_js("S.data.customers.length")
        check("ولی هیچ ردیفی پاک نشده", before >= 5, before)
        check("و همهٔ تب‌ها هنوز باز می‌شوند",
              tab.eval_js("(function(){var ok=true;"
                          "['cust','bank','flow','stock','bal','ana'].forEach("
                          "function(v){S.view=v;render();"
                          "if(!document.querySelector('#app .card')) ok=false;});"
                          "S.view='home';render();return ok;})()") is True)

        tab.eval_js("push('customer',{name:'بعد از انقضا'},'ثبت شد')")
        tab.drain_events(2.0)
        wall = text(tab)
        check("تلاش برای ثبت، دیوار «عیار پرو» را می‌آورد",
              "پرو" in wall and "مادام‌العمر" in wall, wall[:200])
        # With «خرید عیار پرو» on (this server runs every update) the footer is
        # the buy button, and with no price set yet it says so on its face.
        check("و می‌گوید چه باید کرد",
              "قیمت‌ها و امکان خرید به‌زودی" in wall
              or ("به‌زودی" in wall and tab.eval_js("!!document.getElementById('pr-buy')")))
        # Mohsen: «اصلاً حرف از نسخه دمو نزنه». An offer that keeps naming the
        # thing you are on reads as a bill, so the word may not appear at all.
        check("و یک کلمه هم از نسخهٔ فعلی حرف نمی‌زند", "دمو" not in wall, wall[:200])
        check("و هیچ ارتقایی از دست نمی‌رود را می‌گوید",
              "به‌روزرسانی‌ها در طول اشتراک" in wall)
        # ── the card must describe the app that exists ──────────────────
        # Mohsen: «هر آپشنی که اضافه می‌کنیم باید حتماً در آپشن‌های عیار
        # حرفه‌ای ذکر بشه… الان آپشن سرمایه‌گذار رو اضافه کردیم اما اضافه
        # نشده»، و «نوشته هشت بخش با اینکه هشت بخش نیست».
        tab.eval_js("document.querySelector('[data-act=pro-features]').click()")
        wall = text(tab)
        check("و سرمایه‌گذار و ذوب هم بین قابلیت‌ها هستند",
              "سرمایه‌گذار" in wall and "ذوب" in wall)
        check("و تعداد بخش‌ها با تعداد واقعی تب‌ها می‌خواند",
              tab.eval_js("gr(TABS.length) + ' بخش کامل'") in wall,
              tab.eval_js("gr(TABS.length)"))
        check("و تم شب و روز دیگر به عنوان قابلیت فروخته نمی‌شود",
              "تم شب و روز" not in wall)
        tab.eval_js("document.querySelector('[data-act=pro-features-back]').click()")
        check("تاج با نشان رسمی و بارشدهٔ عیار جایگزین شده",
              tab.eval_js("(function(){var m=document.querySelector("
                          "'.pro .hero-mark img');return !!m && m.naturalWidth>0"
                          " && !document.querySelector('.pro .crest');})()"))
        check("ورود نشان حرفه‌ای پویانمایی محدود دارد",
              "ayarHero" in tab.eval_js(
                  "getComputedStyle(document.querySelector('.pro .hero-mark'))"
                  ".animationName"))
        check("هر سه پلن، قیمت به‌زودی دارند",
              tab.eval_js("document.querySelectorAll('.pr-price strong').length===3 && [...document.querySelectorAll('.pr-price strong')].every(e=>e.textContent==='به‌زودی')"))
        tab.eval_js("document.querySelector('input[value=lifetime]').click()")
        check("انتخاب پلن پاسخ روشن دارد",
              "پلن دائمی" in tab.eval_js("document.getElementById('pr-status').textContent"))
        check("و واقعاً چیزی ثبت نشد",
              tab.eval_js("S.data.customers.length") == before)
        audit(tab, "دیوار نسخهٔ حرفه‌ای")
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)

        # ── a dated pro account running out ─────────────────────────────
        # A pro account used to say nothing at all until the morning it was
        # simply locked. That was survivable while a month was the shortest
        # plan; with «۱ روز» and «۷ روز» on the admin's screen it is a
        # trapdoor, so the last week is spoken for.
        print("\n── حرفه‌ایِ تاریخ‌دار، رو به پایان ──────────────────────────")
        # «نشان عیار پرو» (2026-09-13): a shop that paid sees no countdown at
        # all — the header badge speaks from three days out, and its card is
        # where «تمدید» lives. Exact dates, because the console now STACKS days
        # the way a purchase does.
        from datetime import date, timedelta
        def pro_until(days):
            srv.post("/api/gold/admin/user/plan",
                     {"id": uid, "plan": "pro",
                      "until": (date.fromisoformat(tab.eval_js("today()")) + timedelta(days=days)).isoformat()})
            tab.eval_js("S.view='home';api('state').then(render)")
            tab.drain_events(1.8)
        pro_until(30)
        check("حرفه‌ایِ ۳۰ روزه هنوز چیزی نمی‌گوید",
              not tab.eval_js("!!document.querySelector('.planbar')")
              and tab.eval_js("document.getElementById('proBadge').className.indexOf(' pro') >= 0"))
        pro_until(5)
        check("پنج روز مانده هم فقط نشان پرو است، بی شمارش",
              not tab.eval_js("!!document.querySelector('.planbar')")
              and "روز" not in tab.eval_js("document.getElementById('proBadge').textContent"))
        pro_until(3)
        strip = tab.eval_js("(function(){var b=document.getElementById('proBadge');"
                            "return b.className+'|'+b.textContent;})()")
        check("ولی سه روز مانده، نشان هشدار می‌دهد", "soon" in strip and "۳" in strip, strip)
        tab.eval_js("document.getElementById('proBadge').click()")
        tab.drain_events(1.4)
        check("و کارتش راه «تمدید» را نشان می‌دهد",
              "تمدید یا ارتقا"
              in tab.eval_js("document.getElementById('sheetbody').innerText"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)

        # ── the contact gate ────────────────────────────────────────────
        print("\n── درِ ایمیل و موبایل ───────────────────────────────────────")
        srv.post("/api/gold/admin/user/plan", {"id": uid, "plan": "pro",
                                               "days": 0})
        srv.post("/api/gold/admin/user/update",
                 {"id": uid, "email": "", "phone": ""})
        tab.eval_js("api('state').then(render).catch(function(){})")
        tab.drain_events(1.6)
        check("به‌جای اپ، فرم مشخصات می‌آید", "یک قدم مانده" in text(tab))
        check("و نوار تب‌ها برداشته می‌شود",
              tab.eval_js("getComputedStyle(document.getElementById("
                          "'navlayer')).display") == "none")
        audit(tab, "درِ ایمیل و موبایل")
        tab.eval_js("document.getElementById('ct_email').value='x';"
                    "document.getElementById('ct_phone').value='09121112233';"
                    "document.querySelector('[data-act=save-contact]').click()")
        tab.drain_events(1.6)
        check("ایمیل بی‌ربط پذیرفته نمی‌شود",
              "یک قدم مانده" in text(tab))
        tab.eval_js("document.getElementById('ct_email').value=%s;"
                    "document.getElementById('ct_phone').value=%s;"
                    "document.querySelector('[data-act=save-contact]').click()"
                    % (json.dumps(USER["email"]), json.dumps(USER["phone"])))
        tab.drain_events(2.0)
        # «the app is back» = the home view's money/gold balance is on screen
        # again. It was a `.scales` grid until 2026-09-01 and is the compact
        # `.balance-tool` since; either spelling is the same fact, and pinning
        # the old class name alone made this check fail for a redesign that had
        # nothing to do with the gate it is testing.
        check("با مشخصات درست، اپ برمی‌گردد",
              tab.eval_js("!!document.querySelector("
                          "'#app .balance-tool, #app .scales')")
              and not tab.eval_js(
                  "!!document.querySelector('[data-act=save-contact]')"))
        check("و نوار تب‌ها هم برمی‌گردد",
              tab.eval_js("getComputedStyle(document.getElementById("
                          "'navlayer')).display") != "none")
        tab.eval_js("push('customer',{name:'بعد از ثبت ایمیل'},'ثبت شد')")
        tab.drain_events(1.8)
        check("و بلافاصله می‌شود ثبت کرد",
              tab.eval_js("S.data.customers.some(function(c){"
                          "return c.name==='بعد از ثبت ایمیل';})"))

        # ── the admin console ───────────────────────────────────────────
        print("\n── کنسول مدیریت ────────────────────────────────────────────")
        # Through the app's own `api()`, which carries the CSRF token. A bare
        # fetch() here is answered with 403 and leaves the previous shopkeeper
        # signed in — after which every «مدیر …» check below is asking a demo
        # user what the admin can see, and failing for a reason that has
        # nothing to do with what it is testing.
        tab.eval_js("api('auth/logout', {})", await_promise=True)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        srv.post("/api/gold/admin/user/create",
                 {"username": "shagerd", "password": "another-one-99",
                  "email": "sh@shop.ir", "plan": "demo", "days": 7})
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.8)
        # The console rides with the account card, in the تنظیمات sheet.
        tab.eval_js("S.view='home';render();settingsSheet()")
        tab.drain_events(1.0)
        check("مدیر کارت «کاربران عیار» را می‌بیند",
              "کاربران عیار" in tab.eval_js(
                  "document.getElementById('sheetbody').textContent"))
        check("مدیر نوار دمو نمی‌بیند",
              not tab.eval_js("!!document.querySelector('.planbar')"))
        check("و شمارشگرها روی صفحه‌اند",
              tab.eval_js("document.querySelectorAll('#sheetbody .tile')"
                          ".length") == 4)

        tab.eval_js("document.querySelector('[data-act=admin-open]').click()")
        tab.drain_events(1.4)
        check("کنسول باز می‌شود", "کنسول مدیریت" in text(tab))
        rows = tab.eval_js("document.querySelectorAll("
                           "'#ad_list [data-act=admin-user]').length")
        check("هر دو حساب در کنسول‌اند", rows == 2, rows)
        tab.eval_js("(function(){var q=document.getElementById('ad_q');"
                    "q.value='shagerd';q.dispatchEvent("
                    "new Event('input',{bubbles:true}));})()")
        tab.drain_events(0.5)
        check("جستجو فهرست را باریک می‌کند",
              tab.eval_js("document.querySelectorAll("
                          "'#ad_list [data-act=admin-user]').length") == 1)
        check("و خودِ کادر جستجو بازنویسی نشده (کاراکتر جا نمی‌ماند)",
              tab.eval_js("document.getElementById('ad_q').value") == "shagerd")
        audit(tab, "کنسول مدیریت")

        # ── the trial every stranger gets ───────────────────────────────
        # Mohsen: «برای کاربری که خودش داره ثبت‌نام می‌کنه پیش‌فرض ۳۰ روزه…
        # می‌خوام در پنل خودم بتونم این پیش‌فرض رو تغییر بدم».
        check("کنسول، مدت نسخهٔ دمو را دارد", "مدت نسخهٔ دمو" in text(tab))
        check("و چند مدت آماده جلوی دست است",
              tab.eval_js("document.querySelectorAll("
                          "'[data-act=adm-choose][data-g=signup]').length") >= 5)
        tab.eval_js("document.querySelector("
                    "'[data-act=adm-choose][data-g=signup][data-v=\"7\"]').click();"
                    "document.querySelector('[data-act=save-signup-days]').click()")
        tab.drain_events(1.8)
        check("و انتخابش روی سرور می‌نشیند",
              srv.get("/api/gold/state")["state"]["admin"]["signup_days"] == 7,
              srv.get("/api/gold/state")["state"]["admin"].get("signup_days"))
        check("و کنسول با عدد تازه دوباره ساخته می‌شود",
              "۷ روز" in text(tab))
        tab.eval_js("document.getElementById('ad_days').value='15';"
                    "document.querySelector('[data-act=save-signup-days]').click()")
        tab.drain_events(1.8)
        check("عدد دلخواه هم قبول می‌شود",
              srv.get("/api/gold/state")["state"]["admin"]["signup_days"] == 15,
              srv.get("/api/gold/state")["state"]["admin"].get("signup_days"))
        audit(tab, "کنسول با مدت دمو")

        tab.eval_js("userSheet(%d)" % uid)
        tab.drain_events(1.2)
        sheet = text(tab)
        check("کارت یک کاربر باز می‌شود", USER["username"] in sheet)
        for want in ("وضعیت", "نسخه و اعتبار", "مشخصات", "رمز و بازیابی",
                     "دسترسی", "خطرناک"):
            check("و بخش «%s» را دارد" % want, want in sheet)
        check("ایمیلش با حروف لاتین نوشته شده", USER["email"] in sheet)
        check("و شماره‌اش هم با رقم لاتین", USER["phone"] in sheet, sheet[:400])
        audit(tab, "کارت کاربر")

        # The plan chooser is two groups over one object.
        tab.eval_js("document.querySelector("
                    "'[data-act=adm-choose][data-g=plan][data-v=demo]').click();"
                    "document.querySelector("
                    "'[data-act=adm-choose][data-g=days][data-v=\"90\"]').click()")
        tab.drain_events(0.4)
        # The two groups over one object, asserted field by field: `ADM` also
        # carries the console's own «مدت نسخهٔ دمو» choice now, which has
        # nothing to do with this user and must not be dragged in by a
        # whole-object comparison.
        check("انتخاب نسخه و مدت روی هم سوار نمی‌شوند",
              tab.eval_js("ADM.plan + '/' + ADM.days") == "demo/90",
              tab.eval_js("JSON.stringify(ADM)"))
        # Counted over the plan chooser's own two groups: the user card also
        # carries «اعتبار کیف عیار» now, whose افزایش/کاهش is a third group.
        check("و فقط یکی از هر گروه روشن است",
              tab.eval_js("document.querySelectorAll('[data-act=adm-choose].on')"
                          ".length") == 2)
        tab.eval_js("document.querySelector('[data-act=save-plan]').click()")
        tab.drain_events(1.8)
        after = [u for u in srv.get("/api/gold/state")["state"]["admin"]["users"]
                 if u["id"] == uid][0]
        check("ثبت نسخه واقعاً روی حساب می‌نشیند",
              after["plan"] == "demo" and after["days_left"] == 90, after)
        check("و کارت خودش را با عدد تازه دوباره می‌سازد",
              "۹۰ روز" in text(tab), text(tab)[:300])

        # Mohsen: «باید ۷ روزه و حتی یک‌روزه هم اضافه کنی». A month used to be
        # the shortest thing that could be handed out.
        chips = tab.eval_js(
            "JSON.stringify(Array.prototype.map.call("
            "document.querySelectorAll('[data-g=days]'),"
            "function(b){return b.textContent;}))")
        check("مدت‌های کوتاه هم هستند", "۱ روز" in chips and "۷ روز" in chips,
              chips)
        check("و چیپ‌ها روی هم نمی‌افتند",
              tab.eval_js("(function(){var s={},n=0;Array.prototype.forEach.call("
                          "document.querySelectorAll('[data-g=days]'),"
                          "function(b){var t=Math.round("
                          "b.getBoundingClientRect().top);"
                          "if(!s[t]){s[t]=1;n++;}});return n;})()") == 2)
        tab.eval_js("document.querySelector("
                    "'[data-g=days][data-v=\"1\"]').click();"
                    "document.querySelector('[data-act=save-plan]').click()")
        tab.drain_events(1.8)
        after = [u for u in srv.get("/api/gold/state")["state"]["admin"]["users"]
                 if u["id"] == uid][0]
        # Since «نشان عیار پرو» the console adds days on top of what is left,
        # the way a purchase does: 90 days of demo + «۱ روز» = 91, never a
        # month and never a reset to one day.
        check("و «۱ روز» دقیقاً یک روز اضافه می‌کند، نه یک ماه",
              after["days_left"] == 91, after)

        # ── inside somebody else's books ────────────────────────────────
        print("\n── دفتر کاربر، از چشم مدیر ─────────────────────────────────")
        tab.eval_js("document.querySelector('[data-act=view-user]').click()")
        tab.drain_events(2.2)
        strip = tab.eval_js(
            "(function(){var b=document.querySelector('.planbar');"
            "return b ? b.textContent : '';})()")
        check("نوار می‌گوید در دفتر کیست",
              USER["username"] in strip and "دفتر" in strip, strip)
        check("و همان دفتر را نشان می‌دهد، نه دفتر مدیر",
              tab.eval_js("S.data.customers.some(function(c){"
                          "return c.name==='بعد از ثبت ایمیل';})"))
        check("و مدیر آن‌جا هم می‌تواند بنویسد",
              tab.eval_js("(function(){push('customer',"
                          "{name:'نوشتهٔ مدیر'},'ثبت شد');return true;})()"))
        tab.drain_events(1.8)
        check("و نوشته‌اش نشست",
              tab.eval_js("S.data.customers.some(function(c){"
                          "return c.name==='نوشتهٔ مدیر';})"))
        check("کنسول مدیریت هم از دست نرفته",
              tab.eval_js("!!(S.data.admin && S.data.admin.users)"))
        audit(tab, "دفتر کاربر از چشم مدیر")
        tab.eval_js("document.querySelector('[data-act=view-exit]').click()")
        tab.drain_events(2.2)
        check("بازگشت به دفتر خودش کار می‌کند",
              not tab.eval_js("!!document.querySelector('.planbar')"))
        check("و دفتر خودش خالی است، نه دفتر او",
              tab.eval_js("S.data.customers.length") == 0,
              tab.eval_js("S.data.customers.length"))

        # ── the day theme, over all of it ───────────────────────────────
        print("\n── تم روز ──────────────────────────────────────────────────")
        tab.eval_js("toggleTheme()")
        tab.drain_events(0.9)
        tab.eval_js("closeSheet();S.view='home';render();settingsSheet()")
        tab.drain_events(0.9)
        audit(tab, "تم روز: کارت کاربران")
        tab.eval_js("document.querySelector('[data-act=admin-open]').click()")
        tab.drain_events(1.2)
        audit(tab, "تم روز: کنسول مدیریت")
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)
        tab.eval_js("userSheet(%d)" % uid)
        tab.drain_events(1.2)
        audit(tab, "تم روز: کارت کاربر")

        errs = tab.eval_js("JSON.stringify(window.__consoleErrors||[])")
        check("هیچ خطای جاوااسکریپتی نداد",
              errs in ("[]", "null", "", None), errs)

    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    if FAIL:
        for f in FAIL:
            print("  ✗ " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
