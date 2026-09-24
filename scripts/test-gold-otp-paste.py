#!/usr/bin/env python3
"""The six recovery boxes: a pasted code has to arrive as six digits, not one.

Mohsen: the mail arrives, the code is right, and pasting it into the boxes
leaves a single «1» behind. The cause was not the paste handler — there was
one, and it was correct. It was `maxlength="1"` on each box: the browser
truncates a pasted string to the field's maximum BEFORE any script can read
it, so the handler that was supposed to spread the code across the row was
handed one character and faithfully spread one character.

So the length is enforced in JavaScript now and the row owns the paste. This
suite drives BOTH doors a real code comes through:

  • Input.insertText — what the browser itself does after a native paste or an
    autofill. This is the door `maxlength` used to shut, and it is asserted
    with the digits still in one box before the handler runs;
  • a real ClipboardEvent carrying a DataTransfer — the paste handler proper,
    including `preventDefault` so the browser cannot write its own truncated
    version over the top.

And the things a fix like this quietly breaks: typing one digit at a time,
Backspace, the arrow keys in an RTL page, a partial paste, a paste of
something that is not a code at all, and the exact string the form submits.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-otp-paste.py
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def boxes(tab):
    return tab.eval_js(
        "JSON.stringify([].map.call(document.getElementById('otp').children,"
        "function(b){ return b.value; }))")


def reset(tab):
    tab.eval_js("otpClear(); document.getElementById('otp').children[0].blur()")


def focus_box(tab, idx):
    tab.eval_js("document.getElementById('otp').children[%d].focus()" % idx)


def paste_event(tab, idx, text):
    """A real ClipboardEvent with a real DataTransfer, on box `idx`."""
    return tab.eval_js("""(function(){
      var box = document.getElementById('otp').children[%d];
      var dt = new DataTransfer();
      dt.setData('text/plain', %s);
      var ev = new ClipboardEvent('paste', {clipboardData: dt,
        bubbles: true, cancelable: true});
      box.focus();
      box.dispatchEvent(ev);
      return ev.defaultPrevented;
    })()""" % (idx, json.dumps(text)))


SPECIAL = {"Backspace": (8, "Backspace"),
           "ArrowLeft": (37, "ArrowLeft"),
           "ArrowRight": (39, "ArrowRight")}


def type_key(tab, key):
    """A real key, through the browser's own editing pipeline.

    Setting `.value` and firing a synthetic `input` proves nothing about the
    caret, about `maxlength`, or about a keydown handler that has to run
    BEFORE the character is inserted — which is exactly where this row does
    its work.
    """
    if key in SPECIAL:
        vk, code = SPECIAL[key]
        base = {"key": key, "code": code, "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk}
        tab.send("Input.dispatchKeyEvent", dict(base, type="rawKeyDown"))
        tab.send("Input.dispatchKeyEvent", dict(base, type="keyUp"))
        return
    vk = ord(key)
    base = {"key": key, "code": "Digit" + key,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
    # A keyDown that carries `text` also inserts the character, which is what
    # a real keyboard does — and it fires `keydown` with `ev.key` first.
    tab.send("Input.dispatchKeyEvent",
             dict(base, type="keyDown", text=key, unmodifiedText=key))
    tab.send("Input.dispatchKeyEvent", dict(base, type="keyUp"))


def open_code_pane(tab, base):
    tab.navigate(base + "/apps/gold/login")
    tab.drain_events(0.7)
    tab.eval_js("tab('cd')")
    tab.drain_events(0.4)


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        open_code_pane(tab, srv.base_url)

        print("\n── شکل خودِ خانه‌ها ────────────────────────────────────")
        shape = tab.eval_js("""(function(){
          return [].map.call(document.getElementById('otp').children,
            function(b){ return {max: b.getAttribute('maxlength'),
              type: (b.getAttribute('type')||'').toLowerCase(),
              mode: b.getAttribute('inputmode'),
              ac: b.getAttribute('autocomplete'),
              label: b.getAttribute('aria-label')}; });
        })()""")
        check("هیچ خانه‌ای دیگر maxlength ندارد",
              all(b["max"] is None for b in shape), shape)
        check("هر شش خانه ورودی متنی با صفحه‌کلید عددی‌اند",
              all(b["type"] == "text" and b["mode"] == "numeric"
                  for b in shape), shape)
        check("«one-time-code» فقط روی خانهٔ نخست است",
              shape[0]["ac"] == "one-time-code"
              and all(b["ac"] == "off" for b in shape[1:]), shape)
        check("و هر خانه نامی برای صفحه‌خوان دارد",
              all(b["label"] for b in shape), shape)

        print("\n── چسباندن، همان‌طور که مرورگر انجامش می‌دهد ───────────")
        # Input.insertText is literally what Chromium does to the focused
        # field on a native paste. With maxlength this arrived as "1".
        reset(tab)
        focus_box(tab, 0)
        tab.send("Input.insertText", {"text": "123456"})
        tab.drain_events(0.35)
        check("چسباندن در خانهٔ اول، هر شش رقم را پر می‌کند",
              json.loads(boxes(tab)) == list("123456"), boxes(tab))
        check("و مقدار ارسالی دقیقاً همان شش رقم است",
              tab.eval_js("otpValue()") == "123456",
              tab.eval_js("otpValue()"))

        reset(tab)
        focus_box(tab, 3)
        tab.send("Input.insertText", {"text": "123456"})
        tab.drain_events(0.35)
        check("چسباندن در خانهٔ چهارم هم از اولین خانه پر می‌کند",
              json.loads(boxes(tab)) == list("123456"), boxes(tab))

        print("\n── و رویدادِ paste واقعی ───────────────────────────────")
        for idx in (0, 2, 5):
            reset(tab)
            prevented = paste_event(tab, idx, "123456")
            tab.drain_events(0.3)
            check("paste روی خانهٔ %d همه را پر می‌کند" % (idx + 1),
                  json.loads(boxes(tab)) == list("123456"), boxes(tab))
            check("و جلوی نوشتنِ خودِ مرورگر را می‌گیرد (خانهٔ %d)" % (idx + 1),
                  prevented is True, prevented)

        print("\n── ورودی‌های کثیف، همان کد ─────────────────────────────")
        for raw, want in ((" 123 456 ", "123456"),
                          ("12-34-56", "123456"),
                          ("۱۲۳۴۵۶", "123456"),
                          ("کد: 123456", "123456"),
                          ("۱۲۳-۴۵۶\n", "123456")):
            reset(tab)
            paste_event(tab, 0, raw)
            tab.drain_events(0.25)
            check("«%s» → %s" % (raw.strip(), want),
                  tab.eval_js("otpValue()") == want,
                  tab.eval_js("otpValue()"))

        print("\n── چسباندن ناقص و بی‌ربط ──────────────────────────────")
        reset(tab)
        paste_event(tab, 2, "12")
        tab.drain_events(0.25)
        check("دو رقم در خانهٔ سوم، از همان‌جا می‌نشیند",
              json.loads(boxes(tab)) == ["", "", "1", "2", "", ""], boxes(tab))
        check("و مکان‌نما روی خانهٔ خالیِ بعدی است",
              tab.eval_js("[].indexOf.call(document.getElementById('otp')"
                          ".children, document.activeElement)") == 4,
              tab.eval_js("[].indexOf.call(document.getElementById('otp')"
                          ".children, document.activeElement)"))
        reset(tab)
        prevented = paste_event(tab, 0, "سلام")
        tab.drain_events(0.25)
        check("چسباندن چیزی که رقم ندارد، خانه‌ها را دست نمی‌زند",
              tab.eval_js("otpValue()") == "" and prevented is False,
              (tab.eval_js("otpValue()"), prevented))

        print("\n── تایپ دستی، هنوز همان است ───────────────────────────")
        reset(tab)
        focus_box(tab, 0)
        for ch in "9182":
            type_key(tab, ch)
            tab.drain_events(0.12)
        check("رقم‌ها یکی‌یکی جلو می‌روند",
              json.loads(boxes(tab)) == ["9", "1", "8", "2", "", ""],
              boxes(tab))
        check("و مکان‌نما روی خانهٔ پنجم است",
              tab.eval_js("[].indexOf.call(document.getElementById('otp')"
                          ".children, document.activeElement)") == 4)

        # The ladder this row has always had: from an empty box, Backspace
        # steps back AND clears — so each press costs exactly one digit.
        type_key(tab, "Backspace")
        tab.drain_events(0.2)
        check("Backspace از خانهٔ خالی، رقم قبلی را پاک می‌کند",
              json.loads(boxes(tab)) == ["9", "1", "8", "", "", ""],
              boxes(tab))
        check("و مکان‌نما روی همان خانه می‌ایستد",
              tab.eval_js("[].indexOf.call(document.getElementById('otp')"
                          ".children, document.activeElement)") == 3)
        type_key(tab, "Backspace")
        tab.drain_events(0.2)
        check("هر Backspace دقیقاً یک رقم می‌برد، نه بیشتر",
              json.loads(boxes(tab)) == ["9", "1", "", "", "", ""],
              boxes(tab))

        # LTR boxes in an RTL page: «previous» is to the right on screen.
        focus_box(tab, 2)
        type_key(tab, "ArrowRight")
        tab.drain_events(0.15)
        check("فلش راست به خانهٔ قبلی می‌رود",
              tab.eval_js("[].indexOf.call(document.getElementById('otp')"
                          ".children, document.activeElement)") == 1)
        type_key(tab, "ArrowLeft")
        tab.drain_events(0.15)
        check("و فلش چپ به بعدی",
              tab.eval_js("[].indexOf.call(document.getElementById('otp')"
                          ".children, document.activeElement)") == 2)

        print("\n── تایپ روی خانهٔ پر، جایگزین می‌کند ───────────────────")
        reset(tab)
        paste_event(tab, 0, "111111")
        tab.drain_events(0.25)
        focus_box(tab, 2)
        tab.drain_events(0.2)
        type_key(tab, "7")
        tab.drain_events(0.25)
        check("خانهٔ پر با رقم تازه عوض می‌شود، دو رقمی نمی‌شود",
              tab.eval_js("otpValue()") == "117111",
              tab.eval_js("otpValue()"))

        print("\n── و همان کد است که به سرور می‌رود ────────────────────")
        reset(tab)
        paste_event(tab, 0, "  4 0 7 3 1 9  ")
        tab.drain_events(0.25)
        sent = tab.eval_js("""(function(){
          var body = null;
          var real = window.fetch;
          window.fetch = function(u, o){
            if(String(u).indexOf('auth/reset') >= 0) body = o && o.body;
            return Promise.reject(new Error('blocked-by-test'));
          };
          document.getElementById('c_pass').value = 'a-long-enough-pass';
          document.getElementById('c_pass2').value = 'a-long-enough-pass';
          CD = {ticket:'t-test', ident:'x', chan:'email',
                resendAt:0, expiresAt:0};
          document.getElementById('form-cd').dispatchEvent(
            new Event('submit', {bubbles:true, cancelable:true}));
          window.fetch = real;
          return body;
        })()""")
        tab.drain_events(0.4)
        payload = json.loads(sent) if sent else {}
        check("بدنهٔ درخواست دقیقاً شش رقم می‌برد",
              payload.get("code") == "407319", payload)

        print("\n── و روی موتور وبکیت هم همین است ──────────────────────")
        # No WebKit engine on this box, so what is asserted is the thing that
        # made the old code engine-specific: nothing here reads the UA, and
        # the row is plain ES5 with a `window.clipboardData` fallback for the
        # engines that never exposed `event.clipboardData`.
        tab.send("Emulation.setUserAgentOverride", {"userAgent":
                 "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                 "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 "
                 "Safari/605.1.15"})
        open_code_pane(tab, srv.base_url)
        paste_event(tab, 0, "246813")
        tab.drain_events(0.3)
        check("با شناسهٔ سافاری هم شش رقم پر می‌شود",
              tab.eval_js("otpValue()") == "246813",
              tab.eval_js("otpValue()"))
        src = pathlib.Path("/opt/mohsen-app/public/gold-login.html").read_text()
        # The install helper legitimately detects iOS from the UA.  This test
        # is about the OTP implementation only, so keep its portability check
        # bounded to the code before that independent helper.
        otp_src = src.split("/* ── «نصب عیار روی این دستگاه»", 1)[0]
        check("پشتیبان window.clipboardData هست",
              "window.clipboardData" in otp_src)
        check("و کدِ رمز به User-Agent نگاه نمی‌کند",
              "userAgent" not in otp_src)

        check("هیچ استثنای جاوااسکریپتی رخ نداده", not tab.exceptions,
              tab.exceptions[:3])
        noisy = [t for (kind, t) in tab.console_messages if kind == "error"]
        check("و کنسول خطایی ثبت نکرده", not noisy, noisy[:3])

    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
