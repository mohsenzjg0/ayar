#!/usr/bin/env python3
"""عیار's bottom edge on an iPhone: the capsule, the safe area, and the band.

This file guards a compromise, and the compromise is the point. Three things
are wanted and only two of them fit:

  1. the dock is a FLOATING CAPSULE — round on all four corners, clear of the
     floor, the page running underneath. This is the app's identity and it
     wins every tie.
  2. nothing interactive sits under the home indicator.
  3. the band of page visible under the capsule is as small as possible.

(1) and (3) cannot both be perfect. A capsule in the air always has the page
beneath it, and iOS draws the home indicator on that page, so the band can be
made small but never zero. It WAS made zero once, in 4adea49, by landing the
dock on the floor and spending the inset as padding inside it — and that is
exactly what stopped it being a capsule: two square bottom corners and a
surface welded to the bottom of the screen. Reverted. The band stays, as small
as it can be.

How small is decided WITHOUT hard-coding Apple's geometry. The only thing iOS
tells a web page is `env(safe-area-inset-bottom)`, so `--dock-drop` is a
proportion of that and nothing else: `max(--dockgap, --safe-b / 2)`. Half the
reserved strip is the smallest simple proportion that still leaves the system
somewhere to draw its bar that is not across the glass.

Measured on a 34px inset: capsule bottom edge at 17px, the indicator's own bar
ends at 13px, so 4px of air; the controls ride `--dockpad`+border above the
capsule's edge and sit at 24px, a clear 11px above the bar.

The two numbers this file keeps apart, because confusing them is the whole
history of this bug:

  visual band     — from the bottom of the dock's PAINT down to the floor, read
                    up the centre line. Small, never zero, never more than iOS
                    itself asked for.
  touch clearance — from the lowest INTERACTIVE control down to the top of the
                    indicator's bar. Must stay comfortably positive.

What is checked:

  STRUCTURE (no browser)
    1. viewport-fit=cover, the apple-mobile-web-app-* metas, display:standalone
       — without these iOS reports every inset as 0 and none of this runs.
    2. `env(safe-area-inset-bottom)` is read in exactly ONE place and spent in
       exactly one, as a proportion, never summed.
    3. NO hard-coded indicator geometry anywhere in the CSS.
    4. the dock keeps ONE radius on all four corners and uniform padding —
       the two declarations 4adea49 changed.
    5. no 100vh/-webkit-fill-available shell, no per-model spacer.

  GEOMETRY (five iPhone sizes, both window modes, every dock-bearing screen)
    6. it is still floating: a positive band, and NO part of the dock — box,
       background, ::before or ::after — reaches the floor.
    7. all four corners still carry the full capsule radius.
    8. the band is never larger than the inset iOS reported, and is exactly
       the proportion the stylesheet promises.
    9. touch clearance stays positive everywhere.
   10. the scroller's tail matches the real surface; the last card is reachable.
   11. the document never outgrows the window.
   12. a browser tab, an old iPhone, Android and the desktop rail are
       untouched — all of them reserve nothing, so all of them still float at
       exactly `--dockgap`.
   13. the keyboard (iOS drops the inset to 0 while it is up) opens no band.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-safe-area.py [outdir]
"""
import base64
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab           # noqa: E402

ROOT = pathlib.Path("/opt/mohsen-app")
GOLD = ROOT / "public" / "gold.html"

# iOS's own constants. They live HERE and nowhere in the stylesheet — that is
# the point of the rule the app uses. The test is allowed to know them because
# the test is the independent check: if the CSS ever drifts down onto the
# indicator, this is what notices.
IND_H, IND_OFF = 5, 8
HOME_IND = IND_H + IND_OFF                 # 13px — top edge of the bar
DOCKGAP = 9                                # --dockgap, with nothing reserved
DOCKPAD = 6                                # --dockpad
DOCKR = 34                                 # --dockr, the capsule's radius
PORTRAIT_INSET = 34
LANDSCAPE_INSET = 21

VIEWS = ("home", "cust", "stock", "bal", "ai", "bank", "ana")

# label, width, height, inset iOS reports there
PHONES = [
    ("iPhone 13 mini", 375, 812, PORTRAIT_INSET),
    ("iPhone 15",      393, 852, PORTRAIT_INSET),
    ("iPhone 15 Pro Max", 430, 932, PORTRAIT_INSET),
    ("iPhone SE (no indicator)", 375, 667, 0),
    ("iPhone 15 landscape", 852, 393, LANDSCAPE_INSET),
]

BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def expected_gap(inset):
    """What the stylesheet promises: max(--dockgap, inset / 2)."""
    return max(DOCKGAP, inset / 2.0)


# ═══ 1. structure — read off the file, no browser needed ══════════════════
def structure():
    src = GOLD.read_text(encoding="utf-8")
    # Comments in this file TALK about the arithmetic — naming `--dockpad-b`
    # or quoting `env(safe-area-inset-bottom)` while explaining why they are
    # gone. Anything that asserts a thing is ABSENT, or counted once, has to
    # read code rather than prose.
    code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    print("\n── ساختار viewport و safe-area ─────────────────────────")

    vp = re.search(r'<meta name="viewport" content="([^"]+)"', src)
    check("متای viewport فقط یکی است",
          len(re.findall(r'<meta name="viewport"', src)) == 1)
    check("viewport-fit=cover هست — بدون آن iOS هر اینستی را صفر می‌دهد",
          bool(vp) and "viewport-fit=cover" in vp.group(1),
          vp.group(1) if vp else None)
    check("width=device-width هست",
          bool(vp) and "width=device-width" in vp.group(1))
    check("apple-mobile-web-app-capable روشن است",
          '<meta name="apple-mobile-web-app-capable" content="yes">' in src)
    check("status-bar-style تعیین شده است",
          re.search(r'apple-mobile-web-app-status-bar-style" content="[^"]+"',
                    src) is not None)

    sys.path.insert(0, str(ROOT))
    import gold_shop                                    # noqa: E402
    man = json.loads(gold_shop.manifest(True).decode("utf-8"))
    check("manifest می‌گوید standalone", man.get("display") == "standalone",
          man.get("display"))

    # ── the inset is read once, spent once ──────────────────────────────
    reads = re.findall(r"env\(safe-area-inset-bottom[^)]*\)", code)
    check("اینست پایین فقط یک جا خوانده می‌شود، نه چند جا",
          len(reads) == 1, reads)
    check("و آن یک جا --win-safe-b است",
          re.search(r"--win-safe-b:\s*env\(safe-area-inset-bottom", src)
          is not None)
    check("--safe-b پیش‌فرض صفر است (تبِ مرورگر، اندروید، دسکتاپ)",
          re.search(r"^\s*--safe-b:\s*0px;", src, re.M) is not None)
    for name, gate in (("html.standalone",
                        r"html\.standalone\{--safe-b:var\(--win-safe-b\)\}"),
                       ("display-mode:standalone",
                        r"@media \(display-mode:standalone\)\{:root\{"
                        r"--safe-b:var\(--win-safe-b\)\}\}"),
                       ("display-mode:fullscreen",
                        r"@media \(display-mode:fullscreen\)\{:root\{"
                        r"--safe-b:var\(--win-safe-b\)\}\}")):
        check("و فقط پشت گیت «%s» باز می‌شود" % name,
              re.search(gate, src) is not None)

    drop = re.search(r"--dock-drop:\s*([^;]+);", src)
    body = " ".join(drop.group(1).split()) if drop else ""
    check("فاصله نسبتی از همان اینستِ گزارش‌شده است، نه عدد ثابت",
          body == "max(var(--dockgap),calc(var(--safe-b) / 2))", body)

    # ── no hard-coded indicator geometry, anywhere ──────────────────────
    check("هیچ ثابتِ هندسیِ Home Indicator در CSS نیست",
          "--home-ind" not in code)
    for bad in ("--dockpad-b", "--dockr-b", "--navh-min"):
        check("و «%s» (میراث نوارِ چسبیده) هم نمانده" % bad, bad not in code)

    # ── the capsule's own two declarations ──────────────────────────────
    nav = code[code.index("\nnav{"):code.index("\nnav::before")]
    check("داک یک پدینگِ یکنواخت دارد، نه پدینگِ پایینِ جدا",
          re.search(r"padding:var\(--dockpad\);", nav) is not None, nav[:200])
    check("و یک شعاع برای هر چهار گوشه",
          re.search(r"border-radius:var\(--dockr\);", nav) is not None)
    check("هیچ ::after ای زیر داک کشیده نشده",
          re.search(r"nav::after", src) is None)

    # ── no shell on viewport units, no hand-written spacer ──────────────
    check("پوستهٔ اپ روی 100vh/fill-available سوار نیست",
          re.search(r"#stage[^{]*\{[^}]*position:fixed;inset:0", src)
          is not None)
    check("و هیچ‌جای فایل -webkit-fill-available نیست",
          "-webkit-fill-available" not in code)
    hard = re.findall(r"(?:padding|margin)-bottom:\s*(?:34|21|44|83)px", code)
    check("هیچ اسپیسر عددیِ مخصوص یک مدل آیفون در فایل نیست", not hard, hard)
    check("و هیچ مارجین منفی‌ای داک را پایین نمی‌کشد",
          re.search(r"nav\{[^}]*margin-bottom:\s*-", src) is None)
    check("ته اسکرولر از روی --dock-top نوشته شده، نه یک عدد دوم",
          re.search(r"padding-bottom:calc\(var\(--dock-top\) \+ 16px\)", src)
          is not None)


# ═══ 2. geometry — the real layout, measured ══════════════════════════════
MEASURE = """
JSON.stringify((function(){
  var st=document.getElementById('stage'),
      nav=document.getElementById('nav'),
      n=nav.getBoundingClientRect(),
      ns=getComputedStyle(nav),
      sp=getComputedStyle(st),
      x=Math.round(innerWidth/2);
  function mine(el){ return !!el && (el===nav || nav.contains(el)); }
  /* ── the VISUAL band ─────────────────────────────────────────────────
     Walk up the centre line from the floor: the first row the dock paints
     ends it. Read from the PAINT, not the box, so a rounded corner or any
     underlay is measured for what it actually covers. */
  var band=0;
  for(var y=innerHeight-1;y>innerHeight-200;y--){
    if(mine(document.elementFromPoint(x,y))) break;
    band++;
  }
  /* ── the TOUCH clearance ─────────────────────────────────────────── */
  var btns=document.querySelectorAll('#navgrid .n,#navgrid .nav-more-trigger');
  var low=null;
  for(var i=0;i<btns.length;i++){
    var d=innerHeight-btns[i].getBoundingClientRect().bottom;
    if(low===null||d<low) low=d;
  }
  if(low===null) low=-1;
  /* Nothing of the dock may reach the floor — not the box, not a pseudo. */
  var floorEl=document.elementFromPoint(x,innerHeight-1);
  var before=getComputedStyle(nav,'::before'),
      after=getComputedStyle(nav,'::after');
  var cards=st.querySelectorAll('.card'), last=cards.length?
      cards[cards.length-1].getBoundingClientRect():null;
  return {
    vh:innerHeight, vw:innerWidth,
    band:band,
    navBottom:Math.round(innerHeight-n.bottom),
    navH:Math.round(n.height),
    padT:ns.paddingTop, padB:ns.paddingBottom,
    padL:ns.paddingLeft, padR:ns.paddingRight,
    rTL:parseFloat(ns.borderTopLeftRadius),
    rTR:parseFloat(ns.borderTopRightRadius),
    rBL:parseFloat(ns.borderBottomLeftRadius),
    rBR:parseFloat(ns.borderBottomRightRadius),
    hasShadow:ns.boxShadow!=='none'&&ns.boxShadow.length>20,
    afterContent:after.content,
    /* `bottom` resolves to a USED value even when declared `auto`, so it says
       nothing. What proves the rim is a rim is its height and its anchor. */
    beforeH:before.height, beforeTop:before.top,
    floorIsDock:mine(floorEl),
    floorEl:floorEl?(floorEl.id||String(floorEl.className)||floorEl.tagName):'NONE',
    touchFloor:Math.round(low),
    padBstage:parseFloat(sp.paddingBottom),
    slack:Math.round(st.scrollHeight-st.clientHeight-st.scrollTop),
    docOver:Math.round(document.scrollingElement.scrollHeight-innerHeight),
    lastToDock:last?Math.round(n.top-last.bottom):null
  };})())
"""


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else "/tmp/gold-safe-area")
    out.mkdir(parents=True, exist_ok=True)

    structure()

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(393, 852)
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

        def mode(solo, inset):
            tab.eval_js("document.documentElement.style.setProperty("
                        "'--win-safe-b','%dpx')" % inset)
            tab.eval_js("document.documentElement.classList.%s('standalone')"
                        % ("add" if solo else "remove"))
            # A real device fires `resize` whenever the reserved strip changes.
            tab.eval_js("window.dispatchEvent(new Event('resize'))")
            tab.drain_events(0.45)

        def look(view=None, to_end=True):
            if view:
                tab.eval_js("S.view=%r;render()" % view)
                tab.drain_events(0.75)
            if to_end:
                tab.eval_js("var st=document.getElementById('stage');"
                            "st.scrollTop=st.scrollHeight")
                tab.drain_events(0.5)
            return json.loads(tab.eval_js(MEASURE))

        def capsule(label, m):
            """Still a floating capsule — the thing that wins every tie."""
            check("%s — کپسول شناور است، به کف نچسبیده" % label,
                  m["band"] > 0 and not m["floorIsDock"],
                  (m["band"], m["floorEl"]))
            check("%s — هر چهار گوشه کاملاً گرد است" % label,
                  m["rTL"] == m["rTR"] == m["rBL"] == m["rBR"] == DOCKR,
                  (m["rTL"], m["rTR"], m["rBL"], m["rBR"]))
            check("%s — پدینگ از هر طرف یکسان است" % label,
                  m["padT"] == m["padB"] == m["padL"] == m["padR"]
                  == "%dpx" % DOCKPAD,
                  (m["padT"], m["padB"], m["padL"], m["padR"]))
            check("%s — سایهٔ شناور سر جایش است" % label, m["hasShadow"])
            # Nothing may extend the capsule down to the floor.
            # A pseudo-element's pixels hit-test as its originating element,
            # so if ::before reached the floor the paint-walk would find the
            # dock lower than its own box. That is the real check; the rest
            # just pins down what ::before is allowed to be.
            check("%s — هیچ سطح/شبه‌عنصری تا کف کشیده نشده" % label,
                  m["afterContent"] in ("none", "normal")
                  and m["beforeH"] == "1px" and m["beforeTop"] == "1px"
                  and abs(m["band"] - m["navBottom"]) <= 1,
                  (m["afterContent"], m["beforeH"], m["beforeTop"],
                   m["band"], m["navBottom"]))

        def geometry(label, m, inset):
            want = expected_gap(inset)
            check("%s — فاصله زیر کپسول %sپیکسل است" % (label, want),
                  abs(m["navBottom"] - want) <= 1, m["navBottom"])
            check("%s — و از چیزی که خود iOS خواسته بیشتر نیست" % label,
                  m["navBottom"] <= max(inset, DOCKGAP), (m["navBottom"], inset))
            check("%s — هیچ دکمه‌ای زیر Home Indicator نمی‌افتد (%dپیکسل فاصله)"
                  % (label, m["touchFloor"] - HOME_IND),
                  m["touchFloor"] > HOME_IND, m["touchFloor"])
            check("%s — ته اسکرولر با قدِ واقعی کپسول می‌خواند" % label,
                  abs(m["padBstage"] - (m["navH"] + m["navBottom"] + 16)) <= 1,
                  (m["padBstage"], m["navH"], m["navBottom"]))
            check("%s — بعد از آخرین کارت فضای اسکرول جاخالی نمی‌ماند" % label,
                  m["slack"] == 0, m["slack"])
            check("%s — خودِ سند از پنجره بلندتر نشده" % label,
                  m["docOver"] <= 0, m["docOver"])

        # ── every phone, in the home-screen window ──────────────────────
        print("\n── پنجرهٔ نصب‌شده روی صفحهٔ خانه ────────────────────────")
        for label, w, h, inset in PHONES:
            tab.set_viewport(w, h)
            mode(inset > 0, inset)
            m = look("home")
            print("     %-26s %s" % (label, json.dumps(
                {k: m[k] for k in ("band", "navBottom", "navH", "rBL",
                                   "touchFloor", "floorIsDock", "padBstage")},
                ensure_ascii=False)))
            capsule(label, m)
            geometry(label, m, inset)

        # ── the two numbers, stated ─────────────────────────────────────
        print("\n── همان چیزی که گزارش شد، به عدد ───────────────────────")
        tab.set_viewport(393, 852)
        mode(True, PORTRAIT_INSET)
        solo = look("home")
        mode(False, PORTRAIT_INSET)          # a tab: iOS still reports the inset
        browsertab = look("home")
        check("در تبِ مرورگر هیچ چیز عوض نشده — همان %dپیکسل شناور" % DOCKGAP,
              browsertab["navBottom"] == DOCKGAP
              and browsertab["rBL"] == DOCKR, browsertab)
        check("روی آیفون نصب‌شده، باند از ۳۴ به ۱۷ رسیده",
              solo["navBottom"] == 17, solo["navBottom"])
        check("و شیشهٔ کپسول بالای نوارِ خودِ Home Indicator می‌ماند",
              solo["navBottom"] > HOME_IND, (solo["navBottom"], HOME_IND))
        check("و کنترل‌ها ۱۱ پیکسل بالاتر از آن نوارند",
              solo["touchFloor"] - HOME_IND == 11,
              solo["touchFloor"] - HOME_IND)

        # ── every screen that carries the dock ──────────────────────────
        print("\n── همهٔ صفحه‌هایی که همین نوار پایین را دارند ───────────")
        mode(True, PORTRAIT_INSET)
        seen = {}
        for v in VIEWS:
            m = look(v)
            seen[v] = (m["band"], m["navBottom"], m["rBL"])
            check("%s — کپسول، همان فاصله، آخرین محتوا در دسترس" % v,
                  m["navBottom"] == 17 and m["rBL"] == DOCKR
                  and not m["floorIsDock"]
                  and (m["lastToDock"] is None or m["lastToDock"] >= 0), m)
        check("ظاهر و فاصله با عوض شدن تب ثابت می‌ماند",
              len(set(seen.values())) == 1, seen)

        # ── the keyboard: iOS drops the inset to 0 while it is up ───────
        print("\n── باز و بسته شدن کیبورد ───────────────────────────────")
        mode(True, PORTRAIT_INSET)
        rest = look("cust")
        mode(True, 0)
        typing = look("cust", to_end=False)
        mode(True, PORTRAIT_INSET)
        back = look("cust", to_end=False)
        check("کیبورد که بالا می‌آید، باند تازه‌ای باز نمی‌شود",
              typing["navBottom"] == DOCKGAP, typing["navBottom"])
        check("و کپسول همان کپسول می‌ماند", typing["rBL"] == DOCKR,
              typing["rBL"])
        check("و با بسته شدنش دقیقاً سر جای اولش برمی‌گردد",
              back["navBottom"] == rest["navBottom"]
              and back["navH"] == rest["navH"], (rest["navBottom"],
                                                 back["navBottom"]))

        # ── Android and the desktop must not have moved ─────────────────
        print("\n── اندروید و دسکتاپ ────────────────────────────────────")
        tab.set_viewport(412, 915)
        mode(True, 0)
        andro = look("home")
        check("اندروید (اینست صفر) همان %dپیکسل شناور قبلی است" % DOCKGAP,
              andro["navBottom"] == DOCKGAP and andro["rBL"] == DOCKR, andro)
        tab.set_viewport(1440, 900)
        mode(False, 0)
        tab.drain_events(0.6)
        rail = tab.eval_js(
            "getComputedStyle(document.getElementById('navlayer')).position")
        padb = tab.eval_js("getComputedStyle(document.getElementById('stage'))"
                           ".paddingBottom")
        check("روی دسکتاپ ریل سر جایش است", rail == "fixed", rail)
        check("و ته صفحهٔ دسکتاپ هنوز جای داکی را که ندارد نگه نمی‌دارد",
              float(padb.rstrip("px")) <= 16 + 1, padb)

        # ── the picture, with the indicator drawn where iOS puts it ─────
        print("\n── عکس‌ها ──────────────────────────────────────────────")
        tab.set_viewport(393, 852)
        for theme, ink in (("dark", "#fff"), ("light", "#000")):
            tab.eval_js("document.documentElement.classList.%s('theme-light')"
                        % ("add" if theme == "light" else "remove"))
            for solo_mode, inset, name in ((True, PORTRAIT_INSET, "standalone"),
                                           (False, 0, "tab")):
                mode(solo_mode, inset)
                look("home")
                if inset:
                    tab.eval_js(
                        "(function(){var d=document.getElementById('__ind')||"
                        "document.createElement('div');d.id='__ind';"
                        "d.style.cssText='position:fixed;left:50%%;bottom:%dpx;"
                        "transform:translateX(-50%%);width:134px;height:%dpx;"
                        "border-radius:99px;background:%s;opacity:.85;"
                        "z-index:99999;pointer-events:none';"
                        "document.body.appendChild(d);})()"
                        % (IND_OFF, IND_H, ink))
                    tab.drain_events(0.3)
                png = base64.b64decode(tab.screenshot_png_b64(
                    clip={"x": 0, "y": 852 - 140, "width": 393,
                          "height": 140, "scale": 3}))
                (out / ("%s-%s.png" % (theme, name))).write_bytes(png)
                tab.eval_js("var d=document.getElementById('__ind');"
                            "if(d) d.remove()")
                print("     " + str(out / ("%s-%s.png" % (theme, name))))
        tab.eval_js("document.documentElement.classList.remove('theme-light')")

        errs = list(tab.exceptions) + [t for (kind, t) in tab.console_messages
                                       if kind == "error"]
        errs = [e for e in errs if "favicon" not in str(e).lower()]
        check("هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])

    if BAD:
        print("\n  %d مورد افتاد" % len(BAD))
        return 1
    print("\n  همه‌چیز درست است")
    return 0


if __name__ == "__main__":
    sys.exit(main())
