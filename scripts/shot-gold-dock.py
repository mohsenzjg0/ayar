#!/usr/bin/env python3
"""Photograph and measure the floating dock — the app's bottom edge.

The dock is a capsule that flies above the floor with the page running under
it, so what has to be proven is the opposite of a welded tab bar:

  • it flies at `--dockgap` in a browser tab, and in a home-screen window at
    HALF the strip iOS reserves — small enough that the band under it is
    barely there, high enough that the system's own indicator bar is not
    drawn across the glass. The inset is read once and spent once, as a
    proportion, never added to anything and never hard-coded;
  • it stays a CAPSULE in every window: one radius on all four corners, its
    own shadow, nothing extending it down to the floor. Landing it on the
    floor to kill the last of the band was tried and reverted;
  • it does not touch the side edges, so it reads as a floating control;
  • the page keeps painting all the way to the floor beneath it — no dead
    band, no black or cream strip, which was the whole complaint;
  • the last card is still reachable above it.

Chromium has no iOS address bar, so the two things iOS Safari does are staged:
the layout viewport is cut short the way its bottom bar cuts it (393×798 out
of a 393×852 screen) and `--win-safe-b` is forced to the 34px env() Safari
keeps reporting on top of that.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-dock.py [outdir]
"""
import base64
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

IOS_INSET = "34px"
SAFARI_W, SAFARI_H = 393, 798
DOCK_GAP = 9                      # --dockgap: the float in an ordinary tab
HOME_IND = 13                     # the 5px indicator, 8px off the floor
DOCK_PAD = 6                      # --dockpad: the glass's own padding
IOS_INSET_PX = 34
SOLO_GAP = IOS_INSET_PX // 2      # half the reserved strip

BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gold-dock")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(SAFARI_W, SAFARI_H)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)
        seed_tab(srv, tab)
        tab.drain_events(2.2)
        tab.eval_js("S.view='stock';render()")
        tab.drain_events(0.9)
        tab.eval_js("document.documentElement.style.setProperty("
                    "'--win-safe-b','%s')" % IOS_INSET)
        tab.drain_events(0.4)

        def shot(name, clip=None):
            png = base64.b64decode(tab.screenshot_png_b64(clip=clip))
            (out / (name + ".png")).write_bytes(png)
            return out / (name + ".png")

        def bottom_strip(name):
            """The last 150px of the screen, where every one of these bugs is."""
            return shot(name, {"x": 0, "y": SAFARI_H - 150,
                               "width": SAFARI_W, "height": 150})

        def dock_zoom(name):
            """The capsule at 3×. A rim, a shadow and a corner radius are a few
            pixels each on a phone — at 1× you are judging a rumour."""
            png = base64.b64decode(tab.screenshot_png_b64(clip={
                "x": 0, "y": SAFARI_H - 100, "width": SAFARI_W,
                "height": 100, "scale": 3}))
            (out / (name + ".png")).write_bytes(png)

        def metrics():
            return tab.eval_js(
                "JSON.stringify((function(){"
                "var n=document.getElementById('nav'),"
                "  r=n.getBoundingClientRect(),"
                "  b=document.querySelectorAll('#navgrid .n,"
                "#navgrid .nav-more-trigger'),low=null;"
                "for(var i=0;i<b.length;i++){"
                "  var d=innerHeight-b[i].getBoundingClientRect().bottom;"
                "  if(low===null||d<low) low=d;}"
                "return {gap:Math.round(innerHeight-r.bottom),"
                " left:Math.round(r.left),right:Math.round(innerWidth-r.right),"
                " h:Math.round(r.height),w:Math.round(r.width),"
                " btnfloor:Math.round(low===null?-1:low),"
                " radius:getComputedStyle(n).borderBottomLeftRadius,"
                " safe:getComputedStyle(document.documentElement)"
                "   .getPropertyValue('--safe-b').trim()};})())")

        import json

        print("\n── iOS Safari tab — the mode Mohsen actually uses ───────")
        tab.eval_js("document.documentElement.classList.remove('standalone')")
        tab.drain_events(0.7)
        m = json.loads(metrics())
        print("     " + str(m) + "  → " + str(shot("01-tab-full")))
        bottom_strip("02-tab-bottom")
        dock_zoom("02b-tab-dock-3x")
        check("داک روی کف نمی‌چسبد، شناور است", m["gap"] == DOCK_GAP, m)
        check("و از لبه‌های چپ و راست هم فاصله دارد",
              m["left"] > 8 and abs(m["left"] - m["right"]) <= 1, m)
        check("عرضش به اندازهٔ محتوایش است، نه تمام صفحه",
              m["w"] < SAFARI_W - 30, m)

        print("\n── iPhone home-screen window ───────────────────────────")
        tab.eval_js("document.documentElement.classList.add('standalone')")
        tab.drain_events(0.7)
        s = json.loads(metrics())
        print("     " + str(s) + "  → " + str(shot("03-standalone-full")))
        bottom_strip("04-standalone-bottom")
        check("اینست فقط یک‌بار حساب می‌شود، نه دوبار",
              s["gap"] == SOLO_GAP, s)
        check("و ارتفاع شیشه همان است — نوار خالیِ زیر آیکن‌ها نیست",
              s["h"] == m["h"], (m["h"], s["h"]))
        check("کپسول هنوز از کف جداست و گوشه‌هایش گرد مانده",
              s["gap"] > 0 and s["radius"] == m["radius"],
              (s["gap"], m["radius"], s["radius"]))
        check("و شیشه‌اش بالای نوارِ خودِ Home Indicator می‌ماند",
              s["gap"] > HOME_IND, (s["gap"], HOME_IND))
        check("و هیچ دکمه‌ای زیر Home Indicator نمی‌رود",
              s["btnfloor"] > HOME_IND, s["btnfloor"])

        tab.eval_js("document.documentElement.classList.remove('standalone')")
        tab.drain_events(0.5)

        # ── the page must keep painting under and beside the dock ───────
        # A pixel read from the gap: if the app really is full-bleed this is
        # the page's own colour, never a body/canvas band.
        probe = tab.eval_js(
            "(function(){var n=document.getElementById('nav').getBoundingClientRect();"
            "var el=document.elementFromPoint(innerWidth/2,"
            "  Math.round(n.bottom+%d/2));"
            "return el?el.id||el.className||el.tagName:'NOTHING';})()" % DOCK_GAP)
        check("زیر داک، خودِ صفحه است نه فضای مرده",
              probe not in ("NOTHING", "BODY", "HTML"), probe)

        # ── scrolled to the end: the last card must clear the dock ───────
        tab.eval_js("var st=document.getElementById('stage');"
                    "st.scrollTop=st.scrollHeight")
        tab.drain_events(0.9)
        shot("05-tab-scrolled-end")
        bottom_strip("06-scrolled-end-bottom")
        clearance = tab.eval_js(
            "(function(){var cards=document.querySelectorAll('#app .card');"
            "if(!cards.length) return 999;"
            "var last=cards[cards.length-1].getBoundingClientRect();"
            "var n=document.getElementById('nav').getBoundingClientRect();"
            "return Math.round(n.top - last.bottom);})()")
        check("آخرین کارت زیر داک گم نمی‌شود", clearance >= 0, clearance)

        # ── the shelf ───────────────────────────────────────────────────
        tab.eval_js("var st=document.getElementById('stage');st.scrollTop=0")
        tab.eval_js("setNavMore(true)")
        tab.drain_events(0.9)
        shot("07-shelf-open")
        shot("08-shelf-detail", {"x": 0, "y": SAFARI_H - 300,
                                 "width": SAFARI_W, "height": 300})
        rows = json.loads(tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'#navmore .n'),function(n){return n.offsetTop;}))"))
        check("شلف تخصصی دو ردیف سه‌تایی است", len(set(rows)) == 2, rows)
        clipped = tab.eval_js(
            "[].some.call(document.querySelectorAll('#navmore .n span:last-child'),"
            "function(s){return s.scrollWidth > s.clientWidth + 1;})")
        check("هیچ اسم مقصدی بریده نمی‌شود", not clipped)
        panel = json.loads(tab.eval_js(
            "JSON.stringify((function(){var p=document.getElementById('navmore')"
            ".getBoundingClientRect();return {top:Math.round(p.top),"
            "bottom:Math.round(p.bottom)};})())"))
        check("شلف داخل صفحه می‌ماند", panel["top"] >= 0, panel)

        # The shelf unfolds rather than appearing: each tile is one beat behind
        # the one before it. Caught mid-flight, they must NOT all be identical.
        tab.eval_js("setNavMore(false)")
        tab.drain_events(0.7)
        tab.eval_js("setNavMore(true)")
        tab.drain_events(0.09)
        shot("07b-shelf-mid-open", {"x": 0, "y": SAFARI_H - 300,
                                    "width": SAFARI_W, "height": 300})
        spread = json.loads(tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'#navmore .n'),function(n){"
            "return Math.round(parseFloat(getComputedStyle(n).opacity)*100);}))"))
        check("کاشی‌ها پشت سر هم باز می‌شوند، نه همه با هم",
              len(set(spread)) > 1, spread)
        tab.drain_events(1.0)

        # ── the wiring: a tile must actually TAKE you there ─────────────
        # The shelf lives outside the dock now, so the dismiss-on-outside-tap
        # rule could have eaten this click. Only a real tap proves it does not.
        tab.eval_js("document.querySelector('#navmore [data-v=ana]')"
                    ".dispatchEvent(new PointerEvent('pointerdown',"
                    "{bubbles:true}));"
                    "document.querySelector('#navmore [data-v=ana]').click()")
        tab.drain_events(1.0)
        check("ضربه روی کاشی شلف، همان‌جا را باز می‌کند",
              tab.eval_js("S.view") == "ana", tab.eval_js("S.view"))
        check("و شلف پشت سرش بسته می‌شود", not tab.eval_js("NAV_OPEN"))
        check("و پنجمین جای داک، همان مقصد را نشان می‌دهد",
              tab.eval_js("document.getElementById('navMoreLabel').textContent")
              == "تحلیل")
        shot("07c-after-shelf-pick")
        tab.eval_js("S.view='stock';render()")
        tab.drain_events(0.6)

        # ── the controls must sit in the MIDDLE of the glass ────────────
        # Bottom-heavy contents are the thing that made the old bar read as
        # "empty space": the eye measures the slack under the labels.
        balance = json.loads(tab.eval_js(
            "JSON.stringify((function(){"
            "var b=document.querySelector('#navgrid .n').getBoundingClientRect(),"
            "  n=document.getElementById('nav').getBoundingClientRect();"
            "return {above:Math.round(b.top-n.top),"
            "        below:Math.round(n.bottom-b.bottom)};})())"))
        check("کنترل‌ها وسط شیشه نشسته‌اند، نه ته آن",
              abs(balance["above"] - balance["below"]) <= 1, balance)

        # ── day theme ───────────────────────────────────────────────────
        tab.eval_js("applyTheme('light',false)")
        tab.drain_events(0.9)
        shot("09-day-full")
        bottom_strip("10-day-bottom")
        dock_zoom("10b-day-dock-3x")
        day = json.loads(metrics())
        check("در تم روز هم دقیقاً همان هندسه است",
              day["gap"] == m["gap"] and day["h"] == m["h"], day)
        tab.eval_js("applyTheme('dark',false)")
        tab.drain_events(0.7)

        # ── other screens ───────────────────────────────────────────────
        # A capsule sized in absolute slots is exactly the kind of thing that
        # is perfect at 393px and overflows a 320px phone.
        for name, (w, h) in (("narrow", (320, 640)), ("wide", (430, 932)),
                             ("landscape", (852, 393))):
            tab.set_viewport(w, h)
            tab.eval_js("syncNavHeight();renderNav()")
            tab.drain_events(0.7)
            g = json.loads(metrics())
            shot("12-" + name)
            check("در %dپیکسل، داک داخل صفحه می‌ماند" % w,
                  g["left"] >= 8 and g["w"] <= w - 16, (name, g))
            check("و در %dپیکسل هم شناور می‌ماند" % w, g["gap"] == DOCK_GAP,
                  (name, g))
        tab.set_viewport(SAFARI_W, SAFARI_H)
        tab.eval_js("syncNavHeight();renderNav()")
        tab.drain_events(0.6)

        # ── a presented sheet must not leave the dock behind ────────────
        tab.eval_js("openSheet('<div class=\"sh-h\">"
                    "آزمایش</div><div class=\"empty\">بدنه</div>')")
        tab.drain_events(1.0)
        shot("11-sheeting")
        # `#navlayer` is what carries the recede — and it has to be MEASURED,
        # not merely non-'none'. Asking nav for a transform that is not 'none'
        # is always true: it is centred with translateX(-50%). That weaker
        # question passed happily while the dock did not move at all.
        layer = tab.eval_js(
            "getComputedStyle(document.getElementById('navlayer')).transform")
        scale = float(layer.split("(")[1].split(",")[0]) if "(" in layer else 1.0
        check("وقتی کارت بالا می‌آید، داک هم با صفحه عقب می‌رود",
              scale < 0.99, layer)
        tab.eval_js("closeSheet()")
        tab.drain_events(0.9)

        errs = list(tab.exceptions) + [t for (kind, t) in tab.console_messages
                                       if kind == "error"]
        errs = [e for e in errs if "favicon" not in str(e).lower()]
        check("هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])

    print("\n  عکس‌ها: " + str(out))
    if BAD:
        print("\n  %d مورد افتاد" % len(BAD))
        return 1
    print("  همه‌چیز درست است")
    return 0


if __name__ == "__main__":
    sys.exit(main())
