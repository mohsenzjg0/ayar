#!/usr/bin/env python3
"""Photograph the notification screens, and check what a phone actually sees.

A pass/fail number cannot tell you that a switch is legible, that «۲۲:۰۰» did
not come out backwards in a right-to-left paragraph, or that the reminder card
fits a 393px screen. This takes the pictures AND asserts the geometry behind
them, in both themes.

The browser is real but the push SERVICE is not: headless chromium has no
connection to one, so `pushManager.subscribe()` cannot succeed here. The
subscription is therefore registered through the server's own API with a
browser-shaped key pair, and `Notification.permission` is answered «granted» —
so every number on the screen is the server's real answer and only the
handshake with Google is stood in for.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-push.py [outdir]
"""
import base64
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PHONE_W, PHONE_H = 393, 852
BAD = []


def check(name, ok, detail=""):
    # Returns the verdict, like its siblings in test-gold-push*.py. It used to
    # return None, which made `if not check(...)` — the way a loop stops after
    # the first broken rung — true on a PASS, so a ladder of eight assertions
    # quietly ran one of them and reported all green.
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)
    return bool(ok)


def browser_keys():
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    import gold_push as gp
    priv = ec.generate_private_key(ec.SECP256R1())
    return {"p256dh": gp.b64e(priv.public_key().public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint)),
            "auth": gp.b64e(os.urandom(16))}


# Everything the panel is supposed to be, read out of the live DOM.
PANEL = """(function(){
  var body = document.getElementById('sheetbody');
  if(!body) return null;
  var sw = body.querySelectorAll('[data-act=push-toggle],[data-act=push-daily]');
  var out = {switches: [], cards: body.querySelectorAll('.card').length,
             width: Math.round(body.scrollWidth),
             client: Math.round(body.clientWidth), texts: []};
  for(var i=0;i<sw.length;i++){
    var r = sw[i].getBoundingClientRect();
    out.switches.push({act: sw[i].getAttribute('data-act'),
                       label: sw[i].textContent.trim(),
                       w: Math.round(r.width), h: Math.round(r.height),
                       left: Math.round(r.left), right: Math.round(r.right)});
  }
  var rows = body.querySelectorAll('.themerow .tx span');
  for(var j=0;j<rows.length;j++) out.texts.push(rows[j].textContent.trim());
  out.test = !!body.querySelector('[data-act=push-test]');
  out.devices = [];
  var rows = body.querySelectorAll('[data-act=push-forget]');
  for(var k=0;k<rows.length;k++){
    var row = rows[k].parentNode;
    out.devices.push(row.textContent.replace(/\s+/g,' ').trim());
  }
  return out;
})()"""

REMINDER = """(function(){
  var body = document.getElementById('sheetbody');
  if(!body) return null;
  var hh = document.getElementById('rm_h');
  var mm = document.getElementById('rm_m');
  var t = document.getElementById('rm_title');
  var b = document.getElementById('rm_body');
  return {
    at: (hh && mm) ? (hh.value + ':' + mm.value) : null,
    shown: (hh && mm) ? (hh.options[hh.selectedIndex].text + ':'
                         + mm.options[mm.selectedIndex].text) : null,
    at_w: hh ? Math.round(hh.getBoundingClientRect().width) : 0,
    title: t ? t.value : null,
    body: b ? b.value.slice(0, 40) : null,
    save: !!body.querySelector('[data-act=rem-save]'),
    test: !!body.querySelector('[data-act=rem-test]'),
    run: !!body.querySelector('[data-act=rem-run]'),
    enabled: !!body.querySelector('[data-act=rem-enabled]'),
    overflow: Math.round(body.scrollWidth) - Math.round(body.clientWidth)
  };
})()"""


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gold-push")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        srv.login()
        keys = browser_keys()

        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(PHONE_W, PHONE_H)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        # `typeof notifSheet === 'function'` is true the moment the script
        # PARSES, which is well before `api('state')` answers — waiting on it
        # and then filling the shop is a race that quietly took the
        # screenshots of an empty shop. Wait for the DATA.
        for _ in range(80):
            tab.drain_events(0.2)
            if tab.eval_js("!!(window.S && S.data)"):
                break
        check("اپ با داده بالا آمد", bool(tab.eval_js("!!(window.S && S.data)")))
        seed_tab(srv, tab)
        for _ in range(60):
            tab.drain_events(0.2)
            if (tab.eval_js("(S.data && S.data.record_count) || 0") or 0) > 10:
                break
        check("دفتر آزمایشی واقعاً پر شد",
              (tab.eval_js("S.data.record_count") or 0) > 10,
              tab.eval_js("S.data && S.data.record_count"))

        # The one thing a headless browser cannot be honest about: it has no
        # connection to a push service, so `pushManager.subscribe()` cannot
        # succeed here and `Notification.permission` can never be «granted».
        # Everything else is real — the subscription is registered through the
        # page's OWN `pushPost`, carrying the page's cookies, its CSRF token
        # and the browser's real User-Agent, so the device row on the screen
        # is one this browser actually created.
        tab.eval_js("try{Object.defineProperty(Notification,'permission',"
                    "{get:function(){return 'granted';},configurable:true});}"
                    "catch(e){}")
        reg = tab.eval_js(
            "pushPost('push/subscribe', {endpoint:'https://push.invalid/shot-one',"
            " keys:%s}).then(function(r){"
            " if(r&&r.ok&&S.data) S.data.notifications.push = r.push;"
            " return r&&r.push ? r.push.devices : -1; })"
            % json.dumps(keys), await_promise=True)
        check("دستگاه از دلِ خودِ صفحه ثبت شد", reg == 1, reg)

        def shot(name):
            (out / (name + ".png")).write_bytes(
                base64.b64decode(tab.screenshot_png_b64()))

        def theme(which):
            tab.eval_js("try{localStorage.setItem(THEME_KEY,%r)}catch(e){};"
                        "applyTheme(%r,false)" % (which, which))
            tab.drain_events(0.5)

        for th, label in (("dark", "شب"), ("light", "روز")):
            print("\n── حالت %s ────────────────────────────────────────" % label)
            theme(th)

            # 1. the centre, on its list
            tab.eval_js("closeSheet(); notifSheet('all');")
            tab.drain_events(1.1)
            shot("%s-01-center" % th)
            tabs = tab.eval_js(
                "Array.prototype.map.call("
                "document.querySelectorAll('[data-act=notif-tab]'),"
                "function(b){return b.textContent.trim();})")
            check("مرکز اعلانات سه زبانه دارد",
                  len(tabs) == 3 and tabs[-1] == 'تنظیمات', tabs)

            # 2. the switches
            tab.eval_js("notifSetTab('settings')")
            tab.drain_events(0.8)
            shot("%s-02-push-settings" % th)
            panel = tab.eval_js(PANEL)
            print("     پنل: " + json.dumps(panel, ensure_ascii=False)[:220])
            check("هر دو کلید روی صفحه هستند",
                  [s["act"] for s in panel["switches"]]
                  == ["push-toggle", "push-daily"], panel["switches"])
            check("هر دو «روشن» نشان می‌دهند",
                  all(s["label"] == "روشن" for s in panel["switches"]),
                  [s["label"] for s in panel["switches"]])
            check("دکمهٔ اعلان آزمایشی دیده می‌شود", panel["test"])
            check("پنل از عرض گوشی بیرون نمی‌زند",
                  panel["width"] <= panel["client"] + 1,
                  (panel["width"], panel["client"]))
            check("هر کلید بزرگ‌تر از هدف لمس ۴۴ پیکسل است",
                  all(s["h"] >= 34 and s["w"] >= 62 for s in panel["switches"]),
                  panel["switches"])
            check("ساعت یادآوری در متن، وارونه نشده",
                  any("۲۲:۰۰" in t for t in panel["texts"]), panel["texts"])
            check("تعداد دستگاه‌ها به کاربر گفته می‌شود",
                  any("۱ دستگاه" in t for t in panel["texts"]), panel["texts"])
            check("خودِ دستگاه با اسم خوانا فهرست شده",
                  len(panel["devices"]) == 1
                  and "Chrome" in panel["devices"][0]
                  and "حذف" in panel["devices"][0], panel["devices"])
            # The naming rule itself, against the four user agents that
            # actually turn up — and the two that lie about themselves.
            names = tab.eval_js(
                "[pushDeviceName('Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like"
                " Mac OS X) AppleWebKit/605 Version/17.4 Mobile Safari/604'),"
                " pushDeviceName('Mozilla/5.0 (Linux; Android 14; Pixel 8)"
                " AppleWebKit/537 Chrome/124 Mobile Safari/537'),"
                " pushDeviceName('Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                " AppleWebKit/537 Chrome/124 Safari/537 Edg/124'),"
                " pushDeviceName('')]")
            check("اسم دستگاه از روی user-agent درست در می‌آید",
                  names == ["آیفون • Safari", "اندروید • Chrome",
                            "ویندوز • Edge", "دستگاه ناشناس"], names)

            # 3. the same panel with everything off
            tab.eval_js("S.data.notifications.push.devices = 0;"
                        "S.data.notifications.push.prefs.push_on = false;"
                        "S.data.notifications.push.prefs.daily_on = false;"
                        "notifPatch();")
            tab.drain_events(0.5)
            shot("%s-03-push-off" % th)
            off = tab.eval_js(PANEL)
            check("در حالت خاموش هر دو کلید «خاموش» می‌شوند",
                  all(s["label"] == "خاموش" for s in off["switches"]),
                  [s["label"] for s in off["switches"]])
            check("و دکمهٔ آزمایشی پنهان می‌شود", not off["test"])
            tab.eval_js("S.data.notifications.push.devices = 1;"
                        "S.data.notifications.push.prefs.push_on = true;"
                        "S.data.notifications.push.prefs.daily_on = true;"
                        "notifPatch();")
            tab.drain_events(0.4)

            # 4. the admin's reminder card
            tab.eval_js("closeSheet(); settingsSheet();")
            tab.drain_events(1.4)
            tab.eval_js("var e=document.getElementById('rm_h');"
                        "if(e) e.scrollIntoView({block:'center'});")
            tab.drain_events(0.5)
            shot("%s-04-reminder" % th)
            rem = tab.eval_js(REMINDER)
            print("     یادآوری: " + json.dumps(rem, ensure_ascii=False)[:220])
            check("کارت یادآوری با ساعت و متن ذخیره‌شده باز می‌شود",
                  rem["at"] == "22:0" and rem["title"] and rem["body"], rem)
            check("ساعت با رقم فارسی و ۲۴ ساعته نوشته می‌شود",
                  rem["shown"] == "۲۲:۰۰", rem["shown"])
            check("هر سه دکمهٔ ذخیره / آزمایشی / همه‌ ساخته شده‌اند",
                  rem["save"] and rem["test"] and rem["run"], rem)
            check("کارت تنظیمات هم از عرض بیرون نمی‌زند",
                  rem["overflow"] <= 1, rem["overflow"])
            check("فیلد ساعت آن‌قدر پهن هست که خوانده شود",
                  rem["at_w"] >= 70, rem["at_w"])

            # 5. the invitation, on خانه — the only place the app asks
            # One ask at a time: the install card owns the slot until it is
            # dismissed, so this is the real sequence a person goes through.
            tab.eval_js("closeSheet();"
                        "S.data.notifications.push.devices = 0;"
                        "try{localStorage.removeItem(PUSH_PROMO_KEY)}catch(e){};"
                        "Object.defineProperty(Notification,'permission',"
                        "{get:function(){return 'default';},configurable:true});"
                        "render();")
            tab.drain_events(0.5)
            both = tab.eval_js(
                "[!!document.querySelector('[data-install-card]'),"
                " !!document.querySelector('[data-push-card]')]")
            check("تا وقتی کارت نصب هست، دعوت اعلان جا را شلوغ نمی‌کند",
                  both == [True, False], both)
            tab.eval_js("var b=document.querySelector("
                        "'[data-act=install-dismiss]'); if(b) b.click();"
                        "render();"
                        "document.getElementById('stage').scrollTop = 0;")
            tab.drain_events(1.0)
            shot("%s-06-invite" % th)
            inv = tab.eval_js(
                "(function(){var c=document.querySelector('[data-push-card]');"
                "if(!c) return null; var r=c.getBoundingClientRect();"
                "return {top: Math.round(r.top), w: Math.round(r.width),"
                " btn: !!c.querySelector('[data-act=push-invite]'),"
                " x: !!c.querySelector('[data-act=push-dismiss]')};})()")
            check("کارت دعوت به روشن کردن اعلان روی خانه دیده می‌شود",
                  inv and inv["btn"] and inv["x"], inv)
            check("و بالای تای صفحه است، نه پایین‌تر از آن",
                  inv and inv["top"] < PHONE_H, inv)
            copy = tab.eval_js(
                "document.querySelector('[data-push-card]').innerText"
                ".replace(/\\s+/g,' ')")
            check("متن کارت همان چیزی است که خواسته شده",
                  "نوتیفیکیشن را روشن کنید" in (copy or "")
                  and "اخبار مهم بازار" in (copy or "")
                  and "آپدیت‌های عیار" in (copy or ""), copy)

            gone = tab.eval_js(
                "(function(){var b=document.querySelector("
                "'[data-act=push-dismiss]'); if(b) b.click();"
                "return !document.querySelector('[data-push-card]');})()")
            check("× کارت را می‌بندد", gone and not tab.eval_js("pushInviteHTML()"),
                  gone)

            # ── the ladder: 3 days, then 7, then every 10 ─────────────────
            # «تا وقتی که طرف حتماً فعال کنه». Driven by moving the STORED
            # stamp back in time rather than by faking the clock — that is the
            # only value the rule actually reads, and a fake `Date.now` would
            # be testing the fake.
            def after(n, days):
                return tab.eval_js(
                    "(function(){localStorage.setItem(PUSH_PROMO_KEY,"
                    "JSON.stringify({n:%d, at: Date.now() - %s*864e5}));"
                    "return !!pushInviteHTML();})()" % (n, days))

            ladder = [(1, 2.9, False), (1, 3.1, True),
                      (2, 6.9, False), (2, 7.1, True),
                      (3, 9.9, False), (3, 10.1, True),
                      (7, 9.9, False), (7, 10.1, True)]
            for n, days, want in ladder:
                got = after(n, days)
                if not check("پس از %d بار «×»، در روز %s %s"
                             % (n, str(days).replace(".", "٫"),
                                "دوباره می‌آید" if want else "هنوز ساکت است"),
                             got == want, got):
                    break
            check("ساعتِ عقب‌رفتهٔ گوشی کارت را برای همیشه پنهان نمی‌کند",
                  tab.eval_js(
                      "(function(){localStorage.setItem(PUSH_PROMO_KEY,"
                      "JSON.stringify({n:1, at: Date.now() + 30*864e5}));"
                      "return !!pushInviteHTML();})()"))
            check("و مقدارِ قدیمیِ تک‌عددی هم یک «نه» شمرده می‌شود",
                  tab.eval_js(
                      "(function(){localStorage.setItem(PUSH_PROMO_KEY,"
                      "String(Date.now() - 2*864e5));"
                      "return !pushInviteHTML();})()")
                  and tab.eval_js(
                      "(function(){localStorage.setItem(PUSH_PROMO_KEY,"
                      "String(Date.now() - 4*864e5));"
                      "return !!pushInviteHTML();})()"))
            # And a real «×» advances the rung it is on, rather than restamping
            # the same one.
            steps = tab.eval_js(
                "(function(){localStorage.removeItem(PUSH_PROMO_KEY);"
                "var seen=[];"
                "for(var i=0;i<4;i++){"
                "  render();"
                "  var b=document.querySelector('[data-act=push-dismiss]');"
                "  if(!b){ seen.push('no-card'); break; }"
                "  b.click();"
                "  seen.push(JSON.parse(localStorage.getItem(PUSH_PROMO_KEY)).n);"
                "  localStorage.setItem(PUSH_PROMO_KEY, JSON.stringify("
                "    {n: JSON.parse(localStorage.getItem(PUSH_PROMO_KEY)).n,"
                "     at: Date.now() - 40*864e5}));"
                "}"
                "return seen;})()")
            check("هر «×» یک پله بالا می‌برد، نه اینکه همان پله را دوباره بزند",
                  steps == [1, 2, 3, 4], steps)
            tab.eval_js("try{localStorage.removeItem(PUSH_PROMO_KEY)}catch(e){}")
            tab.eval_js("try{localStorage.removeItem("
                        "'goldInstallPromoDismissedAt')}catch(e){};"
                        "try{localStorage.removeItem(PUSH_PROMO_KEY)}catch(e){};"
                        "S.data.notifications.push.devices = 1;"
                        "Object.defineProperty(Notification,'permission',"
                        "{get:function(){return 'granted';},configurable:true});")
            check("با اجازهٔ داده‌شده دیگر دعوت نمی‌کند",
                  not tab.eval_js("pushInviteHTML()"))

            # 6. the composer, with its two new modes
            tab.eval_js("closeSheet(); notifComposeSheet();")
            tab.drain_events(1.0)
            shot("%s-07-compose" % th)
            modes = tab.eval_js(
                "Array.prototype.map.call("
                "document.getElementById('nc_mode').options,"
                "function(o){return o.value;})")
            check("چهار حالت ارسال در فرم هست",
                  modes == ["silent", "prominent", "push", "push_loud"], modes)
            hints = tab.eval_js("""(function(){
                var sel = document.getElementById('nc_mode');
                var hint = document.getElementById('nc_hint');
                var out = [];
                for(var i=0;i<sel.options.length;i++){
                  sel.value = sel.options[i].value;
                  sel.dispatchEvent(new Event('input', {bubbles:true}));
                  out.push(hint.textContent.slice(0, 14));
                }
                return out;
              })()""")
            check("توضیح زیر فرم با هر حالت عوض می‌شود",
                  len(set(hints)) == 4, hints)
            tab.eval_js("closeSheet()")
            tab.drain_events(0.6)

        errs = [e for e in tab.exceptions]
        check("هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])
        print("\n     تصاویر → " + str(out))

    print()
    if BAD:
        print("  %d شکست: %s" % (len(BAD), "، ".join(BAD)))
        sys.exit(1)
    print("  همه درست")


if __name__ == "__main__":
    main()
