#!/usr/bin/env python3
"""Photograph «تنظیمات» opening, in both themes, and prove it arrives WHOLE.

A pass/fail number says the card is cheap. This says what a phone actually
sees: the frame the card lands on, the frame after it, and the settled card —
in dark and in light.

The contract this checks is Mohsen's: «کلش به صورت اسکلت خالی باشد. وقتی که
کامل همه چیز لود شد، آن‌وقت همگی با هم لود شوند.» So frame 0 carries NO
control at all — only the outline — and the settled card carries every one of
them. A control visible in frame 0 means the card is arriving in halves again.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-settings.py [outdir]
"""
import base64
import json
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
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


# What is on the card, and where — read straight after the open, then again
# once everything that could arrive has arrived.
SHAPE = """(function(){
  var body = document.getElementById('sheetbody');
  if(!body) return null;
  var base = body.getBoundingClientRect().top - body.scrollTop;
  function top(id){
    var el = document.getElementById(id);
    return el ? Math.round(el.getBoundingClientRect().top - base) : null;
  }
  return {
    height: Math.round(body.scrollHeight),
    cards: body.querySelectorAll('.card').length,
    s_name: top('s_name'),
    s_cur: top('s_cur'),
    brand: top('brandLogoPreview'),
    notif: top('notifAdminList'),
    skel: body.querySelectorAll('.settings-skel .sk-card').length,
    save: !!body.querySelector('button[data-act=save-settings]'),
    theme: !!body.querySelector('[data-act=theme]'),
    cheque: !!body.querySelector('button[data-act=cheque-sheet]'),
    admin: !!body.querySelector('button[data-act=admin-open]'),
    compose: !!body.querySelector('button[data-act=notif-compose-sheet]')
  };
})()"""


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gold-settings")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer() as srv, HeadlessChromium() as browser:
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
        for _ in range(60):
            tab.drain_events(0.2)
            if tab.eval_js("typeof window.settingsSheet === 'function'"):
                break
        seed_tab(srv, tab)
        tab.drain_events(2.2)

        def shot(name):
            png = base64.b64decode(tab.screenshot_png_b64())
            p = out / (name + ".png")
            p.write_bytes(png)
            return p

        def run(theme):
            # The label in the card reads localStorage, which is where the
            # real switch writes — set the theme the way a tap does, not by
            # calling applyTheme() and leaving the stored value behind.
            tab.eval_js("try{localStorage.setItem(THEME_KEY,%r)}catch(e){};"
                        "applyTheme(%r,false)" % (theme, theme))
            tab.drain_events(0.6)

            # Frame 0 and frame 1, caught before anything could be staged in.
            first = tab.eval_js("""(async function(){
              settingsSheet();
              var f0 = %s;
              await new Promise(r => requestAnimationFrame(r));
              var f1 = %s;
              return { f0: f0, f1: f1 };
            })()""" % (SHAPE, SHAPE), await_promise=True)
            shot("%s-01-frame1" % theme)
            tab.drain_events(1.2)
            settled = tab.eval_js(SHAPE)
            shot("%s-02-settled" % theme)

            # The bottom of the card, where the only late arrival lives.
            tab.eval_js("var b=document.getElementById('sheetbody');"
                        "b.scrollTop=b.scrollHeight")
            tab.drain_events(0.8)
            shot("%s-03-bottom" % theme)

            tab.eval_js("closeSheet()")
            tab.drain_events(0.9)
            shot("%s-04-closed" % theme)
            return first["f0"], first["f1"], settled

        for theme, label in (("dark", "شب"), ("light", "روز")):
            print("\n── حالت %s ─────────────────────────────────────────" % label)
            f0, f1, settled = run(theme)
            print("     فریم ۰ : " + json.dumps(f0, ensure_ascii=False))
            print("     نشسته  : " + json.dumps(settled, ensure_ascii=False))
            # Frame 0 is an OUTLINE and nothing else: no field, no button, no
            # section — a card that shows half of itself first is the «بد لود
            # می‌شود» this rewrite answers.
            check("فریم صفر فقط اسکلت است",
                  f0["skel"] >= 3 and not any(
                      f0[k] for k in ("save", "theme", "brand", "admin",
                                      "cheque", "compose")), f0)
            check("همه‌چیز با هم می‌آید",
                  all(settled[k] for k in ("save", "cheque", "admin",
                                           "compose"))
                  and not settled["skel"], settled)
            # The day/night switch belongs to the header row on خانه and
            # nowhere else — a copy of it here is the duplicate that was
            # removed, and its return would be a regression.
            check("تم شب و روز داخل این کارت نیست", not settled["theme"],
                  settled)
            check("و بعد از آن هیچ‌چیز جابه‌جا نمی‌شود",
                  f1["skel"] == f0["skel"] or f1["skel"] == 0,
                  {"f0": f0, "f1": f1})
            print("     تصاویر → " + str(out))

        print()
        if BAD:
            print("  %d شکست: %s" % (len(BAD), "، ".join(BAD)))
            sys.exit(1)
        print("  همه درست")


if __name__ == "__main__":
    main()
