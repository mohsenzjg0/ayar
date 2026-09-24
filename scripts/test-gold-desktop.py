#!/usr/bin/env python3
"""«عیار» on a laptop is a desktop app, not a phone in the middle of a screen.

Mohsen: «حتی اگر با لپ‌تاپ باز بکنیم، باز هم نسخه موبایل می‌آد بالا و خیلی
چیز ساده‌ای هست برای مرورگر لپ‌تاپ». What he was looking at was a 760px column
stranded in 1280px of empty screen with a thumb-sized dock floating at the
bottom of it.

Everything asserted here is geometry, because every one of these was a way
the layout could look finished and be wrong:

  • the rail reaches the full height of the window and sits on the RIGHT —
    the page is Persian and that is the side a hand starts from;
  • ALL ten destinations are on it. On a phone six of them hide behind
    «بیشتر» because a thumb has five slots; a mouse does not;
  • the dock is not floating anywhere. `navup` is declared with `both`, so
    its finished entrance keeps re-applying `translateX(-50%)` from the
    animation origin — which outranks every ordinary rule in the desktop
    block. Forget to silence it and the rail lays out correctly and is then
    dragged back to the middle of the floor;
  • opening the shelf cannot move the rail. Its trigger is hidden, but
    `setNavMore()` is still reachable, and `.nav-more-panel.open` carries a
    phone transform with more specificity than the reset;
  • the page really is in two columns, and the cards clear the rail;
  • and none of it happens on a phone.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-desktop.py
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

DESKTOP_W, DESKTOP_H = 1280, 900
PHONE_W, PHONE_H = 393, 852

BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def rect(tab, sel):
    return tab.eval_js(
        "(function(){var e=document.querySelector(%r);if(!e)return null;"
        "var r=e.getBoundingClientRect();"
        "return {x:r.left,y:r.top,w:r.width,h:r.height,r:r.right,b:r.bottom};"
        "})()" % sel)


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(DESKTOP_W, DESKTOP_H)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.4)
        seed_tab(srv, tab)
        tab.drain_events(2.4)

        print("\n── روی لپ‌تاپ ۱۲۸۰ پیکسلی ──────────────────────────────")

        rail = rect(tab, "#navlayer")
        check("ریل تمام‌قدِ پنجره است",
              rail and rail["h"] >= DESKTOP_H - 2, rail)
        check("ریل سمت راست است",
              rail and abs(rail["r"] - DESKTOP_W) < 2, rail)
        check("ریل عرض معقولی دارد",
              rail and 180 < rail["w"] < 300, rail and rail["w"])

        # The trap this whole block turns on.
        nav = rect(tab, "#nav")
        check("داکِ شناور دیگر شناور نیست (navup خفه شده)",
              nav and nav["r"] <= DESKTOP_W + 1
              and nav["x"] > DESKTOP_W - 320,
              nav)

        check("دکمهٔ «بیشتر» روی ریل نیست",
              tab.eval_js("getComputedStyle(document.querySelector("
                          "'.nav-more-trigger')).display") == "none")

        vis = tab.eval_js("""
          (function(){
            var out = 0, w = window.innerWidth;
            document.querySelectorAll('#navlayer .n').forEach(function(n){
              var r = n.getBoundingClientRect();
              if(r.width > 0 && r.height > 0 && r.left >= 0 && r.right <= w+1)
                out++;
            });
            return out;
          })()""")
        # Counted from the page's own TABS rather than written out here: the
        # rail gains a destination now and then (اتیکت was the last one), and
        # the fault this check exists for is «one of them is clipped off the
        # rail», not «somebody added a tab».
        want = tab.eval_js("TABS.length")
        check("هر %d مقصد روی ریل دیده می‌شوند" % want, vis == want,
              (vis, want))

        # `.nav-more-panel.open` outranks the reset; it used to slide the six
        # specialist tiles halfway out of the rail and over the page.
        tab.eval_js("setNavMore(true)")
        tab.drain_events(0.6)
        after = tab.eval_js("""
          (function(){
            var w = window.innerWidth, bad = 0;
            document.querySelectorAll('.nav-more-panel .n').forEach(function(n){
              var r = n.getBoundingClientRect();
              if(r.left < w - 300 || r.right > w + 1) bad++;
            });
            return bad;
          })()""")
        check("باز کردن قفسه ریل را جابه‌جا نمی‌کند", after == 0,
              "%s تایل از ریل بیرون زد" % after)
        tab.eval_js("setNavMore(false)")
        tab.drain_events(0.4)

        cols = tab.eval_js(
            "getComputedStyle(document.getElementById('app')).columnCount")
        check("محتوا دو ستونه است", cols == "2", cols)

        # Two columns is only true if the cards actually sit side by side.
        side = tab.eval_js("""
          (function(){
            var cards = document.querySelectorAll('#app > .card'), seen = {};
            for(var i=0;i<cards.length;i++){
              var r = cards[i].getBoundingClientRect();
              seen[Math.round(r.left/10)] = 1;
            }
            return Object.keys(seen).length;
          })()""")
        check("کارت‌ها واقعاً کنار هم نشسته‌اند", side >= 2,
              "%s ستون متمایز" % side)

        app = rect(tab, "#app")
        check("محتوا زیر ریل نمی‌رود",
              app and rail and app["r"] <= rail["x"] + 1,
              "app.right=%s rail.left=%s" % (app and app["r"],
                                             rail and rail["x"]))

        print("\n── و روی گوشی هیچ‌کدام از این‌ها نیست ──────────────────")
        tab.set_viewport(PHONE_W, PHONE_H)
        tab.drain_events(0.8)

        nav = rect(tab, "#nav")
        check("داک دوباره شناور و وسط است",
              nav and abs((nav["x"] + nav["r"]) / 2 - PHONE_W / 2) < 3
              and nav["b"] < PHONE_H, nav)
        check("«بیشتر» برگشت",
              tab.eval_js("getComputedStyle(document.querySelector("
                          "'.nav-more-trigger')).display") != "none")
        cols = tab.eval_js(
            "getComputedStyle(document.getElementById('app')).columnCount")
        check("محتوا تک‌ستونه است", cols in ("auto", "1"), cols)

        errs = tab.eval_js(
            "JSON.stringify(window.__errs||[])") or "[]"
        check("هیچ خطای جاوااسکریپتی نداد", errs == "[]", errs)

    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
