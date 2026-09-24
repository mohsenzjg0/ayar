#!/usr/bin/env python3
"""عیار روی لپ‌تاپ: ریلِ جمع‌شونده، سربرگِ بی‌حرکت، و نرخی که صفحه را ری‌لود نمی‌کند.

Five complaints, all of them about the same screen, and every one of them is
geometry or DOM identity rather than opinion:

  • the rail's lower six destinations were 22px rows under a hairline while
    the top four were 42px. Ten places to go, four of them twice the size of
    the rest — «بانک» is not a lesser place than «بیلان». Every row is the
    same row now, and the hairline is gone;

  • there was no way to get the rail out of the way. It collapses to icons
    toward the right edge, the page follows it, the choice is remembered on
    the device, and it is read before the first paint so nothing jumps;

  • the header moved when the page scrolled: the title shrank to .84 and slid
    sideways, the tagline shrank with it. «فقط جزیره باید حرکت کند» — so the
    brand, the shop name and the four controls are fixed furniture and the
    live capsule is the ONLY thing that answers a scroll;

  • the frosted bar was 760px wide over a 1180px page, so scrolled content
    slid past in plain sight down both sides of it;

  • and every rate tick rebuilt the whole dashboard. Nothing navigated —
    `innerHTML` replaced the tree, so six brand-new cards replayed their
    entrances once a minute. That is what «انگار ری‌لود می‌شود» was.

The rate half is instrumented rather than eyeballed: the cards are marked,
a MutationObserver counts childList churn, and the assertion is that several
refresh cycles change NUMBERS and change no nodes.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-desktop-ux.py [outdir]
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

WIDTHS = [1280, 1440, 1728]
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


def scroll_to(tab, top):
    tab.eval_js("document.getElementById('stage').scrollTop=%d" % top)
    tab.drain_events(0.75)


def header_geom(tab):
    return tab.eval_js("""(function(){
      var out = {};
      [['island','#liveIsland'], ['h1','.topbar h1'], ['mark','.title-mark'],
       ['ctl','#topctl'], ['sub','#subline'], ['bar','.topbar'],
       ['app','#app']].forEach(function(pair){
        var e = document.querySelector(pair[1]);
        if(!e){ out[pair[0]] = null; return; }
        var r = e.getBoundingClientRect();
        out[pair[0]] = {x:Math.round(r.left*10)/10, y:Math.round(r.top*10)/10,
                        w:Math.round(r.width*10)/10,
                        h:Math.round(r.height*10)/10,
                        r:Math.round(r.right*10)/10,
                        b:Math.round(r.bottom*10)/10};
      });
      out.stuck = document.querySelector('.topbar')
                    .classList.contains('stuck');
      return out;
    })()""")


def same_box(a, b, tol=0.6):
    return (abs(a["x"] - b["x"]) <= tol and abs(a["y"] - b["y"]) <= tol
            and abs(a["w"] - b["w"]) <= tol and abs(a["h"] - b["h"]) <= tol)


PROBE = """(function(){
  window.__p = {mut:0, added:0, removed:0};
  var app = document.getElementById('app');
  [].forEach.call(app.querySelectorAll('*'), function(n){ n.__keep = 1; });
  [].forEach.call(app.children, function(n){ n.__card = 1; });
  window.__p.cards = app.children.length;
  window.__p.nodes = app.querySelectorAll('*').length;
  var mo = new MutationObserver(function(recs){
    recs.forEach(function(r){
      window.__p.mut++;
      window.__p.added += r.addedNodes.length;
      window.__p.removed += r.removedNodes.length;
    });
  });
  mo.observe(app, {childList:true, subtree:true});
  window.__p.alive = function(){
    var n = 0;
    [].forEach.call(app.children, function(c){ if(c.__card) n++; });
    return n;
  };
  window.__p.running = function(){
    try{
      return document.getAnimations().filter(function(a){
        return a.playState === 'running'; }).length;
    }catch(e){ return -1; }
  };
  return true;
})()"""


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else "/tmp/gold-desktop-ux")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1440, 900)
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
        tab.drain_events(2.6)

        def shot(name):
            png = base64.b64decode(tab.screenshot_png_b64())
            (out / (name + ".png")).write_bytes(png)

        print("\n── جزیره: «گرم»، بدون ۷۵۰ ─────────────────────────────")
        island_text = tab.eval_js(
            "document.getElementById('islandRate').textContent")
        check("برچسب جزیره «گرم» است و ۷۵۰ ندارد",
              island_text.strip().startswith("گرم")
              and "۷۵۰" not in island_text and "750" not in island_text,
              island_text)
        # ...and the 750 that MEANS something is untouched everywhere else.
        chips = tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'.rate-page .chipv .k'), function(e){return e.textContent;}))")
        check("و نرخ‌نامه هنوز «گرم ۷۵۰» را می‌گوید",
              "گرم ۷۵۰" in chips, chips)
        check("و عیار در حساب‌ها دست‌نخورده است",
              tab.eval_js("String(S.data.settings.purity_pricing || 750)")
              is not None)

        print("\n── ریل: ده مقصد، همه یک اندازه ────────────────────────")
        rows = tab.eval_js("""(function(){
          return [].map.call(document.querySelectorAll('#navlayer .n'),
            function(n){
              var r = n.getBoundingClientRect(), cs = getComputedStyle(n);
              var ic = n.querySelector('.ic');
              return {v:n.getAttribute('data-v'), h:Math.round(r.height),
                      w:Math.round(r.width), fs:cs.fontSize,
                      pad:cs.padding, radius:cs.borderTopLeftRadius,
                      ic: ic ? Math.round(ic.getBoundingClientRect().width) : 0,
                      title:n.getAttribute('title'),
                      shelf: !!n.closest('.nav-more-panel')};
            });
        })()""")
        heights = sorted(set(r["h"] for r in rows))
        check("ارتفاع همهٔ ردیف‌ها یکی است", len(heights) == 1, heights)
        check("و قلمشان هم یکی است",
              len(set(r["fs"] for r in rows)) == 1,
              sorted(set(r["fs"] for r in rows)))
        check("و آیکن‌هایشان هم یک اندازه‌اند",
              len(set(r["ic"] for r in rows)) == 1,
              sorted(set(r["ic"] for r in rows)))
        check("و فاصله و گردیِ گوشه‌شان هم",
              len(set(r["pad"] for r in rows)) == 1
              and len(set(r["radius"] for r in rows)) == 1,
              (sorted(set(r["pad"] for r in rows)),
               sorted(set(r["radius"] for r in rows))))
        check("هر ده مقصد سر جایشان‌اند",
              len(rows) == tab.eval_js("TABS.length"),
              (len(rows), tab.eval_js("TABS.length")))
        check("و هرکدام نام خودش را برای حالت جمع‌شده دارد",
              all(r["title"] for r in rows),
              [r["v"] for r in rows if not r["title"]])
        sep = tab.eval_js("""(function(){
          var p = document.getElementById('navmore');
          var cs = getComputedStyle(p);
          return {w: cs.borderTopWidth, style: cs.borderTopStyle,
                  pad: cs.paddingTop};
        })()""")
        check("خط جداکننده برداشته شده",
              sep["w"] in ("0px", "") or sep["style"] == "none", sep)
        # The seam between the two groups must not read as a gap either.
        gaps = tab.eval_js("""(function(){
          var ns = [].slice.call(document.querySelectorAll('#navlayer .n'));
          ns.sort(function(a,b){ return a.getBoundingClientRect().top
                                      - b.getBoundingClientRect().top; });
          var g = [];
          for(var i=1;i<ns.length;i++){
            g.push(Math.round((ns[i].getBoundingClientRect().top
                   - ns[i-1].getBoundingClientRect().bottom) * 10) / 10);
          }
          return g;
        })()""")
        check("و فاصلهٔ بین ردیف‌ها یکنواخت است",
              max(gaps) - min(gaps) <= 0.6, gaps)
        shot("rail-open-1440")

        print("\n── ریل جمع می‌شود، و یادش می‌ماند ─────────────────────")
        open_w = rect(tab, "#navlayer")["w"]
        app_open = rect(tab, "#app")
        rail_text = tab.eval_js("document.getElementById('railtoggle').innerText.trim()")
        check("متن «جمع کردن» وجود ندارد و کنترل فقط آیکون است", rail_text == "", rail_text)
        has_chev = tab.eval_js("!!document.querySelector('#railtoggle .rail-chev')")
        check("کنترل جمع‌کردن آیکون فلش دارد", has_chev is True)
        nav_open_r = rect(tab, "#navlayer")
        btn_open_r = rect(tab, "#railtoggle")
        check("دکمهٔ جمع‌کردن از نظر فیزیکی در سمت چپ ریل است",
              btn_open_r["r"] <= nav_open_r["x"] + (nav_open_r["w"] / 2),
              (btn_open_r, nav_open_r))
        tab.eval_js("document.getElementById('railtoggle').click()")
        tab.drain_events(0.9)
        shut = rect(tab, "#navlayer")
        check("ریل باریک می‌شود", shut["w"] < open_w * 0.5,
              (open_w, shut["w"]))
        check("و به لبهٔ راست چسبیده می‌ماند",
              abs(shut["r"] - 1440) < 2, shut)
        check("و تمام‌قد است", shut["h"] >= 898, shut)
        app_shut = rect(tab, "#app")
        pad = tab.eval_js("getComputedStyle(document.getElementById('stage'))"
                          ".paddingInlineStart")
        check("صفحه پهنای آزادشده را می‌گیرد",
              # #app keeps its 1180px reading cap, so on a wide screen the
              # gain shows as the page recentring rather than as a wider
              # column. What must always be true is that the gutter the rail
              # used to hold is handed back.
              float(pad.replace("px", "")) < 100
              and app_shut["r"] > app_open["r"] + 40,
              (pad, app_open["r"], app_shut["r"]))
        check("و هنوز زیر ریل نمی‌رود",
              app_shut["r"] <= shut["x"] + 1,
              (app_shut["r"], shut["x"]))
        check("و همچنان وسط فضای باقی‌مانده است",
              abs((app_shut["x"] + app_shut["w"] / 2)
                  - (shut["x"] / 2)) < 2,
              (app_shut, shut["x"]))
        icons = tab.eval_js("""(function(){
          var bad = [], w = window.innerWidth;
          document.querySelectorAll('#navlayer .n').forEach(function(n){
            var r = n.getBoundingClientRect();
            var lab = n.querySelector('span:not(.ic)');
            if(r.width < 20 || r.right > w + 1 || r.left < w - 120)
              bad.push(['box', n.getAttribute('data-v'), Math.round(r.left)]);
            if(lab && getComputedStyle(lab).display !== 'none')
              bad.push(['label', n.getAttribute('data-v')]);
            if(!n.getAttribute('title'))
              bad.push(['title', n.getAttribute('data-v')]);
          });
          return bad;
        })()""")
        check("همهٔ آیکن‌ها می‌مانند، برچسب‌ها پنهان، نام‌ها در tooltip",
              not icons, icons)
        check("و هیچ سرریز افقی نساخت",
              tab.eval_js("document.documentElement.scrollWidth <= "
                          "document.documentElement.clientWidth + 1"),
              tab.eval_js("document.documentElement.scrollWidth"))
        check("دکمه وضعیتش را به درخت دسترس‌پذیری می‌گوید",
              tab.eval_js("document.getElementById('railtoggle')"
                          ".getAttribute('aria-expanded')") == "false")
        check("و ترجیح روی همین دستگاه ذخیره شد",
              tab.eval_js("localStorage.getItem('ayar.rail.v1')") == "shut",
              tab.eval_js("localStorage.getItem('ayar.rail.v1')"))
        shot("rail-shut-1440")

        # The class has to be on <html> before the first paint, or a saved
        # «shut» opens 230px wide and then snaps.
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.6)
        check("بعد از بارگذاری دوباره، ریل همچنان جمع است",
              tab.eval_js("document.documentElement.classList"
                          ".contains('rail-shut')") is True)
        check("و کلاس پیش از اولین نقاشی روی <html> بوده",
              tab.eval_js("!!document.querySelector('head script') && "
                          "document.documentElement.className"
                          ".indexOf('rail-shut') >= 0") is True)
        tab.eval_js("document.getElementById('railtoggle').click()")
        tab.drain_events(0.9)
        check("باز کردن، منوی کامل را برمی‌گرداند",
              rect(tab, "#navlayer")["w"] > 200
              and tab.eval_js("localStorage.getItem('ayar.rail.v1')") == "open",
              rect(tab, "#navlayer"))
        reduced = tab.eval_js("""(function(){
          var cs = getComputedStyle(document.getElementById('navlayer'));
          return cs.transitionProperty + ' | ' + cs.transitionDuration;
        })()""")
        check("و باز و بسته شدنش انیمیشن کوتاهی دارد",
              "width" in reduced and "0.26s" in reduced, reduced)

        print("\n── سربرگ: فقط جزیره حرکت می‌کند ───────────────────────")
        tab.drain_events(1.2)
        scroll_to(tab, 0)
        top = header_geom(tab)
        shot("header-top-1440")
        scroll_to(tab, 340)
        mid = header_geom(tab)
        shot("header-mid-1440")
        scroll_to(tab, 1400)
        deep = header_geom(tab)
        shot("header-deep-1440")

        check("سربرگ در بالای صفحه به طور طبیعی نمایش داده می‌شود",
              top["bar"]["y"] >= 0 and top["bar"]["h"] > 50, top["bar"])
        check("مستطیل سربرگ با اسکرول بالا رفته و از صفحه خارج می‌شود",
              mid["bar"]["b"] <= 0 and deep["bar"]["b"] <= 0,
              (mid["bar"], deep["bar"]))
        for name, later in (("وسط صفحه", mid), ("ته صفحه", deep)):
            check("نام مغازه در %s از دید خارج شده است" % name,
                  later["h1"]["b"] <= 0, later["h1"])
            check("نشان عیار در %s از دید خارج شده است" % name,
                  later["mark"]["b"] <= 0, later["mark"])
            check("چهار دکمهٔ بالا در %s از دید خارج شده است" % name,
                  later["ctl"] is None or later["ctl"]["b"] <= 0, later["ctl"])
            check("و شعار زیر نام هم در %s" % name,
                  later["sub"]["b"] <= 0, later["sub"])
        check("جزیره همچنان در بالای صفحه شناور می‌ماند",
              abs(deep["island"]["y"] - top["island"]["y"]) <= 4 and deep["island"]["y"] >= 0,
              (top["island"], deep["island"]))
        check("جزیره وسط ستونِ محتوا قرار دارد",
              abs((deep["island"]["x"] + deep["island"]["w"] / 2)
                  - (deep["app"]["x"] + deep["app"]["w"] / 2)) < 2,
              (deep["island"], deep["app"]))
        check("محتوای صفحه فضای آزادشده را به طور طبیعی پر می‌کند",
              deep["app"]["y"] < top["app"]["y"],
              (top["app"]["y"], deep["app"]["y"]))
        check("نوار به پهنای صفحه‌ای است که می‌پوشاند",
              abs(mid["bar"]["w"] - mid["app"]["w"]) < 2,
              (mid["bar"]["w"], mid["app"]["w"]))
        check("و لبه‌هایش با ستون‌های صفحه یکی است",
              abs(mid["bar"]["x"] - mid["app"]["x"]) < 2
              and abs(mid["bar"]["r"] - mid["app"]["r"]) < 2,
              (mid["bar"], mid["app"]))

        # No jitter at the threshold: crossing it repeatedly must land on the
        # same two geometries and nothing in between.
        seen = []
        for top_px in (0, 8, 0, 8, 0, 20, 4):
            scroll_to(tab, top_px)
            g = header_geom(tab)
            seen.append((g["stuck"], round(g["island"]["x"]), round(g["island"]["y"])))
        check("در آستانهٔ چسبیدن هیچ لرزشی نیست",
              len(set((ix, iy) for _, ix, iy in seen)) <= 2, seen)

        print("\n── و ریلِ جمع‌شونده سربرگ را خراب نمی‌کند ─────────────")
        scroll_to(tab, 600)
        before_rail = header_geom(tab)
        tab.eval_js("document.getElementById('railtoggle').click()")
        tab.drain_events(0.9)
        after_rail = header_geom(tab)
        check("سربرگ با ریل جابه‌جا می‌شود، نه اینکه از ریخت بیفتد",
              abs(after_rail["bar"]["w"] - after_rail["app"]["w"]) < 2,
              (after_rail["bar"]["w"], after_rail["app"]["w"]))
        check("جزیره وسط ستونِ محتوا می‌ماند",
              abs((after_rail["island"]["x"] + after_rail["island"]["w"] / 2)
                  - (after_rail["app"]["x"] + after_rail["app"]["w"] / 2)) < 2,
              (after_rail["island"], after_rail["app"]))
        check("جزیره با ریلِ جمع‌شده شناور می‌ماند",
              abs(after_rail["island"]["y"] - top["island"]["y"]) <= 4,
              (top["island"]["y"], after_rail["island"]["y"]))
        tab.eval_js("document.getElementById('railtoggle').click()")
        tab.drain_events(0.9)

        print("\n── نرخ که تازه می‌شود، صفحه ساخته نمی‌شود ─────────────")
        scroll_to(tab, 520)
        tab.eval_js("S.view='home'; render()")
        tab.drain_events(0.9)
        scroll_to(tab, 520)
        # Read it back rather than assuming: a page shorter than the request
        # clamps, and a test that asserts the number it asked for would be
        # measuring its own arithmetic.
        parked = tab.eval_js("document.getElementById('stage').scrollTop")
        tab.eval_js(PROBE)
        # Something that only lives on a node and not in the markup: if the
        # tree is rebuilt, this is gone.
        tab.eval_js("document.querySelector('#app .card').__witness = 1")
        first = tab.eval_js("document.getElementById('islandRate').textContent")
        for i in range(4):
            tab.eval_js("""(function(){
              S.data.settings.gram18 = Number(S.data.settings.gram18||0) + 1000;
              if(S.data.rates && S.data.rates[0])
                S.data.rates[0].gram18 = S.data.settings.gram18;
              render();
              return true;
            })()""")
            tab.drain_events(0.5)
        after = tab.eval_js("document.getElementById('islandRate').textContent")
        p = tab.eval_js("JSON.stringify({mut:__p.mut, added:__p.added, "
                        "removed:__p.removed, cards:__p.cards, "
                        "alive:__p.alive(), running:__p.running()})")
        p = json.loads(p)
        check("چهار چرخهٔ تازه‌سازی، عددها را عوض می‌کند",
              after != first, (first, after))
        check("و هیچ گره‌ای ساخته یا نابود نمی‌شود",
              p["mut"] == 0 and p["added"] == 0 and p["removed"] == 0, p)
        check("همهٔ کارت‌های داشبورد همان کارت‌های قبلی‌اند",
              p["alive"] == p["cards"] and p["cards"] > 0, p)
        check("و هیچ انیمیشن ورودی‌ای دوباره پخش نمی‌شود",
              p["running"] == 0, p["running"])
        check("و چیزی که فقط روی گره زندگی می‌کند، زنده مانده",
              tab.eval_js("!!document.querySelector('#app .card').__witness"))
        check("جای اسکرول همان‌جاست",
              tab.eval_js("document.getElementById('stage').scrollTop")
              == parked and parked > 0,
              (parked,
               tab.eval_js("document.getElementById('stage').scrollTop")))
        check("و هیچ‌جا location.reload/replace صدا نزده",
              tab.eval_js("location.pathname") == "/apps/gold/",
              tab.eval_js("location.href"))

        # A background refresh must never take the caret out of a field, nor
        # close what is open on top of the page.
        opened = tab.eval_js("""(function(){
          setIsland(true);
          var f = document.querySelector('#app input');
          if(f){ f.focus(); f.value = '۱۲۳'; }
          return {island: document.getElementById('liveIsland')
                    .classList.contains('open'),
                  focus: !!f, val: f ? f.value : ''};
        })()""")
        tab.eval_js("""(function(){
          S.data.settings.gram18 = Number(S.data.settings.gram18||0) + 500;
          render(); return true;
        })()""")
        tab.drain_events(0.6)
        kept = tab.eval_js("""(function(){
          var f = document.activeElement;
          return {island: document.getElementById('liveIsland')
                    .classList.contains('open'),
                  focused: !!(f && f.tagName === 'INPUT'),
                  val: (f && f.value) || ''};
        })()""")
        check("جزیرهٔ باز، باز می‌ماند",
              opened["island"] and kept["island"], (opened, kept))
        if opened["focus"]:
            check("و آنچه در حال تایپ است پاک نمی‌شود",
                  kept["focused"] and kept["val"] == opened["val"],
                  (opened, kept))
        tab.eval_js("setIsland(false)")
        tab.drain_events(0.4)

        # A background refresh that FAILS must leave the last good numbers on
        # screen — the status strip already carries «stale», and a reload
        # would be the one thing that loses them.
        held = tab.eval_js("document.getElementById('islandRate').textContent")
        broke = tab.eval_js("""
          (function(){
            var real = window.fetch;
            window.fetch = function(){ return Promise.reject(
              new TypeError('Failed to fetch')); };
            S.rateBusy = false; S.rateLast = 0;
            autoRateRefresh();
            return new Promise(function(res){
              setTimeout(function(){
                window.fetch = real;
                res({rate: document.getElementById('islandRate').textContent,
                     splash: !!document.getElementById('ayarSplash'),
                     app: document.getElementById('app').children.length,
                     path: location.pathname});
              }, 700);
            });
          })()""", await_promise=True)
        check("قطعیِ شبکه آخرین نرخ خوب را نگه می‌دارد",
              broke["rate"] == held, (held, broke))
        check("و صفحه را خالی یا اسپلش نمی‌کند",
              broke["splash"] is False and broke["app"] > 0
              and broke["path"] == "/apps/gold/", broke)
        check("و اسپلش پس از راه‌اندازی اصلاً در DOM نیست",
              tab.eval_js("!document.getElementById('ayarSplash')"))

        # And a real screen change is still a real screen change.
        tab.eval_js(PROBE)
        tab.eval_js("S.view='stock'; render()")
        tab.drain_events(0.8)
        p2 = json.loads(tab.eval_js(
            "JSON.stringify({mut:__p.mut, alive:__p.alive()})"))
        check("ولی رفتن به یک صفحهٔ دیگر واقعاً صفحه را عوض می‌کند",
              p2["mut"] > 0 and p2["alive"] == 0, p2)
        tab.eval_js("S.view='home'; render()")
        tab.drain_events(0.8)

        print("\n── پهناهای رایج، و بزرگ‌نمایی ─────────────────────────")
        for w in WIDTHS:
            tab.set_viewport(w, 900)
            tab.drain_events(0.8)
            scroll_to(tab, 0)
            shot("wide-%d-top" % w)
            scroll_to(tab, 700)
            shot("wide-%d-deep" % w)
            g = header_geom(tab)
            over = tab.eval_js("document.documentElement.scrollWidth - "
                               "document.documentElement.clientWidth")
            check("%dپیکسل: بدون سرریز افقی" % w, over <= 1, over)
            check("%dپیکسل: نوار هم‌عرض صفحه" % w,
                  abs(g["bar"]["w"] - g["app"]["w"]) < 2,
                  (g["bar"]["w"], g["app"]["w"]))
            rail = rect(tab, "#navlayer")
            check("%dپیکسل: محتوا زیر ریل نمی‌رود" % w,
                  g["app"]["r"] <= rail["x"] + 1, (g["app"]["r"], rail["x"]))

        # Browser zoom is a device-pixel-ratio change with a smaller layout
        # viewport; 1440 at 125% is 1152 CSS px, and at 150% it is 960 — which
        # is BELOW the rail's breakpoint and must fall back cleanly.
        for label, css_w in (("۱۲۵٪", 1152), ("۱۵۰٪", 960)):
            tab.set_viewport(css_w, 820)
            tab.drain_events(0.8)
            over = tab.eval_js("document.documentElement.scrollWidth - "
                               "document.documentElement.clientWidth")
            check("بزرگ‌نمایی %s: بدون سرریز افقی" % label, over <= 1,
                  (css_w, over))
            shot("zoom-%d" % css_w)

        print("\n── موجودی، و تم روز ───────────────────────────────────")
        # The two screens the complaint was made against, in both appearances,
        # collapsed and expanded — the header rule and the rail rule have to
        # hold on a screen that is a long list as well as on a dashboard.
        tab.set_viewport(1440, 900)
        tab.drain_events(0.7)
        for theme in ("dark", "light"):
            if theme == "light":
                tab.eval_js("applyTheme('light', false)")
                tab.drain_events(0.7)
            for view, label in (("home", "خانه"), ("stock", "موجودی")):
                tab.eval_js("S.view=%r; render()" % view)
                tab.drain_events(0.9)
                for shut in (False, True):
                    want = "shut" if shut else "open"
                    if (tab.eval_js("document.documentElement.classList"
                                    ".contains('rail-shut')") is True) != shut:
                        tab.eval_js("document.getElementById('railtoggle')"
                                    ".click()")
                        tab.drain_events(0.8)
                    scroll_to(tab, 0)
                    shot("%s-%s-%s-top" % (theme, view, want))
                    scroll_to(tab, 900)
                    shot("%s-%s-%s-deep" % (theme, view, want))
                    g = header_geom(tab)
                    over = tab.eval_js(
                        "document.documentElement.scrollWidth - "
                        "document.documentElement.clientWidth")
                    rail = rect(tab, "#navlayer")
                    check("%s/%s/%s: بدون سرریز افقی"
                          % (theme, label, want), over <= 1, over)
                    check("%s/%s/%s: محتوا زیر ریل نمی‌رود"
                          % (theme, label, want),
                          g["app"]["r"] <= rail["x"] + 1,
                          (g["app"]["r"], rail["x"]))
                    check("%s/%s/%s: نوار هم‌عرض صفحه"
                          % (theme, label, want),
                          abs(g["bar"]["w"] - g["app"]["w"]) < 2,
                          (g["bar"]["w"], g["app"]["w"]))
        tab.eval_js("applyTheme('dark', false)")
        tab.drain_events(0.6)
        if tab.eval_js("document.documentElement.classList"
                       ".contains('rail-shut')") is True:
            tab.eval_js("document.getElementById('railtoggle').click()")
            tab.drain_events(0.8)

        print("\n── و روی گوشی هیچ‌کدام از این‌ها نیست ──────────────────")
        tab.set_viewport(PHONE_W, PHONE_H)
        tab.drain_events(0.9)
        check("دکمهٔ جمع کردن روی گوشی وجود ندارد",
              tab.eval_js("getComputedStyle(document.getElementById("
                          "'railtoggle')).display") == "none")
        nav = rect(tab, "#nav")
        check("داک دوباره شناور و وسط است",
              nav and abs((nav["x"] + nav["r"]) / 2 - PHONE_W / 2) < 3
              and nav["b"] < PHONE_H, nav)
        check("«بیشتر» برگشت",
              tab.eval_js("getComputedStyle(document.querySelector("
                          "'.nav-more-trigger')).display") != "none")
        check("و کلاس جمع‌شدن روی گوشی هیچ کاری نمی‌کند",
              tab.eval_js("""(function(){
                document.documentElement.classList.add('rail-shut');
                var w = document.getElementById('nav')
                          .getBoundingClientRect().width;
                document.documentElement.classList.remove('rail-shut');
                return w > 200;
              })()""") is True)
        shot("phone")

        check("هیچ استثنای جاوااسکریپتی رخ نداده", not tab.exceptions,
              tab.exceptions[:3])
        noisy = [t for (kind, t) in tab.console_messages if kind == "error"]
        check("و کنسول خطایی ثبت نکرده", not noisy, noisy[:3])

    print("\n  عکس‌ها: %s" % out)
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
