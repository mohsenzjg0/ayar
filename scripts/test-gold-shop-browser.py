#!/usr/bin/env python3
"""Drive «عیار» in a real headless browser.

The API suite proves the ledger is right; it proves nothing about whether the
page paints. This one opens the app on a phone-sized viewport, seeds the demo,
walks every tab, opens a sale form, types into it and watches the live invoice
recompute — and fails on any console error along the way.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-shop-browser.py
"""
import json
import re
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PASS, FAIL = [], []

# ── reading the screen the way an eye does ────────────────────────────────
# A second theme is not «did the class land» — it is «can every word still be
# read». White text on white glass is what a bolted-on light theme actually
# looks like, and it is invisible to every assertion except this one. So the
# contrast of every visible piece of text is MEASURED (WCAG relative
# luminance) against the colour actually behind it, compositing every
# translucent layer on the way up: the frosted bars, the scrim, the toast.
#
# Two things are deliberately out of reach and skipped rather than guessed at:
# text sitting on a gradient (the gold buttons — computed style cannot report
# what a gradient paints under a given word), and anything faded or too small
# to be text at all.
CONTRAST_JS = r"""
(function(){
  function rgbOf(s){
    var m = String(s).match(/rgba?\(([^)]+)\)/);
    if(!m) return null;
    var p = m[1].split(',').map(function(x){ return parseFloat(x); });
    return { r:p[0], g:p[1], b:p[2], a:(p.length>3?p[3]:1) };
  }
  function bgOf(el){
    var stack = [], n = el;
    while(n && n.nodeType===1){
      var c = rgbOf(getComputedStyle(n).backgroundColor);
      if(c && c.a>0) stack.push(c);
      n = n.parentElement;
    }
    var base = { r:255, g:255, b:255 };
    for(var i=stack.length-1;i>=0;i--){
      var c = stack[i];
      base = { r:c.r*c.a+base.r*(1-c.a), g:c.g*c.a+base.g*(1-c.a),
               b:c.b*c.a+base.b*(1-c.a) };
    }
    return base;
  }
  function lum(c){
    var f = function(v){ v/=255; return v<=0.03928 ? v/12.92
                                  : Math.pow((v+0.055)/1.055,2.4); };
    return 0.2126*f(c.r)+0.7152*f(c.g)+0.0722*f(c.b);
  }
  window.contrastAudit = function(min){
    var bad = [];
    var els = document.querySelectorAll(
      '#stage *, nav *, #sheetbody *, #gspop *, .toast, .toast *');
    for(var i=0;i<els.length;i++){
      var el = els[i], txt = '';
      for(var k=0;k<el.childNodes.length;k++)
        if(el.childNodes[k].nodeType===3) txt += el.childNodes[k].textContent;
      txt = txt.replace(/\s+/g,' ').trim();
      if(!txt) continue;
      var cs = getComputedStyle(el);
      if(cs.visibility==='hidden' || cs.display==='none') continue;
      if(parseFloat(cs.opacity) < 0.5) continue;
      var r = el.getBoundingClientRect();
      if(r.width < 3 || r.height < 3) continue;
      var grad = false, g = el;
      while(g && g.nodeType===1){
        if(getComputedStyle(g).backgroundImage !== 'none'){ grad = true; break; }
        var gb = rgbOf(getComputedStyle(g).backgroundColor);
        if(gb && gb.a >= 0.98) break;
        g = g.parentElement;
      }
      if(grad) continue;
      var fg = rgbOf(cs.color); if(!fg) continue;
      var bg = bgOf(el);
      var c = { r:fg.r*fg.a+bg.r*(1-fg.a), g:fg.g*fg.a+bg.g*(1-fg.a),
                b:fg.b*fg.a+bg.b*(1-fg.a) };
      var l1 = lum(c), l2 = lum(bg);
      var ratio = (Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05);
      var size = parseFloat(cs.fontSize);
      var large = size >= 24 || (size >= 18.66 &&
                                 parseInt(cs.fontWeight,10) >= 700);
      if(ratio < (large ? min - 1.0 : min))
        bad.push(Math.round(ratio*100)/100 + ' · ' + el.tagName + '.' +
                 String(el.className).slice(0,24) + ' · ' + cs.color +
                 ' on ' + Math.round(bg.r) + ',' + Math.round(bg.g) + ',' +
                 Math.round(bg.b) + ' · ' + txt.slice(0,24));
    }
    return bad;
  };
})()
"""


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)          # iPhone-ish, the real target
        # Transaction sheets intentionally paint a skeleton before assembling
        # their large controls. This suite tests the completed form, not a
        # fragile fixed animation duration.
        raw_drain = tab.drain_events
        def drain_events(seconds):
            result = raw_drain(seconds)
            if tab.eval_js("!!document.querySelector('#sheetbody .sheet-skeleton[aria-busy=true]')"):
                tab.eval_js(
                    "new Promise(function(resolve,reject){var until=performance.now()+5000;"
                    "(function poll(){if(!document.querySelector('#sheetbody .sheet-skeleton'))"
                    "return resolve();if(performance.now()>until)return reject(new Error('sheet hydration timeout'));"
                    "setTimeout(poll,25);})();})", await_promise=True, timeout=7)
            return result
        tab.drain_events = drain_events

        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)

        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)

        title = tab.eval_js("document.querySelector('#shopname').textContent")
        check("اپ باز می‌شود", bool(title), title)
        # The home balance is one card with two SIDES now, not two pans side
        # by side: a header, a پول/طلا tab pair, one hero figure, the ratio
        # bar and four detail rows for whichever side is showing. (The old
        # two-pan `.scales` markup is still the code below `S.view==='home'`
        # — every other tab paints it — which is why `.scale .val` lives on.)
        check("تراز تعاملی خانه روی صفحه است",
              tab.eval_js("!!document.querySelector('.balance-tool')")
              and tab.eval_js("document.querySelectorAll("
                              "'.balance-tabs .balance-tab').length") == 2
              and tab.eval_js("!!document.querySelector("
                              "'.balance-hero .bh-value')")
              and tab.eval_js("document.querySelectorAll("
                              "'.balance-details .balance-detail').length") == 4,
              tab.eval_js("(document.querySelector('.balance-tool')||{})"
                          ".className"))
        check("و فقط یک طرفش انتخاب است",
              tab.eval_js("document.querySelectorAll("
                          "'.balance-tab.active').length") == 1
              and tab.eval_js("document.querySelector('.balance-tab.money')"
                              ".getAttribute('aria-pressed')") == "true")
        # `#navlayer`, not `nav`: the shelf is a SIBLING of the dock now so its
        # glass can blur the page rather than the dock's own background.
        check("نوار پایین دوازده تب دارد",
              tab.eval_js("document.querySelectorAll('#navlayer .n').length") == 12,
              tab.eval_js("document.querySelectorAll('#navlayer .n').length"))

        # ── the Liquid dock is 4+1, and all nine places still exist ────────
        # Nine permanent thumb-width buttons were navigation-shaped clutter.
        # Four daily places stay in the dock; its fifth slot morphs into the
        # active specialist and opens the other five in one glass shelf.
        check("داک پنج خانهٔ هم‌اندازه دارد",
              tab.eval_js("document.querySelectorAll('#navgrid > button').length") == 5,
              tab.eval_js("document.querySelectorAll('#navgrid > button').length"))
        dock_tops = json.loads(tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'#navgrid > button'),function(n){return n.offsetTop;}))"))
        check("داک فقط یک ردیف دارد", len(set(dock_tops)) == 1, dock_tops)
        check("چهار مقصد روزمره همیشه دیده می‌شوند",
              tab.eval_js("document.querySelectorAll('#navgrid .n').length") == 4)
        check("هشت مقصد تخصصی در شلف هستند",
              tab.eval_js("document.querySelectorAll('#navmore .n').length") == 8)
        check("شلف در حالت عادی مزاحم صفحه نیست",
              tab.eval_js("getComputedStyle(document.getElementById('navmore')).visibility")
              == "hidden")
        tab.eval_js("document.getElementById('navMoreTrigger').click()")
        tab.drain_events(0.6)
        # Assert what the EYE would see, not a bookkeeping class. `more-open`
        # used to be asserted here and had no CSS reader left at all: the shelf
        # could have stopped opening entirely and this check stayed green.
        check("بیشتر، شلف شیشه‌ای را باز می‌کند",
              tab.eval_js("getComputedStyle(document.getElementById('navmore'))"
                          ".visibility") == "visible")
        # Three columns, three rows. A wide row cannot hold «سرمایه‌گذار», and a
        # destination clipped to «سرمایه…» is one nobody can find.
        check("هفت مقصد شلف در سه ردیف جا می‌شوند",
              len(set(json.loads(tab.eval_js(
                  "JSON.stringify([].map.call(document.querySelectorAll("
                  "'#navmore .n'),function(n){return n.offsetTop;}))")))) == 3)
        # A label here is a flex item sized to its own content, so it overflows
        # its tile rather than being clipped inside it — `scrollWidth` never
        # grows and the obvious check can never fail. Compare the two boxes.
        check("و هیچ اسمی از کاشی‌اش بیرون نمی‌زند",
              not tab.eval_js(
                  "[].some.call(document.querySelectorAll('#navmore .n'),"
                  "function(b){var s=b.querySelector('span:last-child');"
                  "return s.getBoundingClientRect().width >"
                  "  b.getBoundingClientRect().width - 2;})"))
        # The shelf shows where you already are — the tile for the current
        # destination is lit. This is what a query scoped to <nav> silently
        # stopped doing when the shelf moved out of it.
        tab.eval_js("S.view='bank';render()")
        tab.drain_events(0.4)
        check("کاشیِ همان جایی که هستی روشن است",
              tab.eval_js("document.querySelector('#navmore .n.on')"
                          ".getAttribute('data-v')") == "bank")
        tab.eval_js("S.view='home';render();setNavMore(true)")
        tab.drain_events(0.5)
        tab.eval_js("document.querySelector('#navmore [data-v=bank]').click()")
        tab.drain_events(0.6)
        check("مقصد تخصصی جای «بیشتر» می‌نشیند",
              tab.eval_js("document.getElementById('navMoreLabel').textContent") == "بانک")
        # `visibility` lags the state on purpose — it is held until the fade
        # finishes so the shelf can be SEEN leaving. Wait it out rather than
        # asserting the class, which is exactly the weak check just removed.
        tab.drain_events(1.0)
        check("شلف پس از انتخاب خودش بسته می‌شود",
              tab.eval_js("getComputedStyle(document.getElementById('navmore'))"
                          ".visibility") == "hidden")
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.35)

        # The tag is a real specialist destination, and its screen must remain
        # useful at phone width—not merely exist in the navigation data.
        tab.eval_js("S.view='tag';render()")
        tab.drain_events(0.35)
        check("اتیکت فرم و پیش‌نمایش زنده دارد",
              tab.eval_js("!!document.getElementById('tag_name') && !!document.getElementById('tagPaper')"))
        tab.eval_js("(function(){var n=document.getElementById('tag_name'),w=document.getElementById('tag_weight'),p=document.getElementById('tag_pct');n.value='دستبند Cartier';w.value='12.450';p.value='7';[n,w,p].forEach(function(x){x.dispatchEvent(new Event('input',{bubbles:true}));});})()")
        check("پیش‌نمایش با ورود اطلاعات فوراً عوض می‌شود",
              "دستبند Cartier" in tab.eval_js("document.getElementById('tagPaper').textContent")
              and "۱۲.۴۵۰" in tab.eval_js("document.getElementById('tagPaper').textContent"))
        check("اتیکت در موبایل در عرض صفحه می‌ماند",
              tab.eval_js("document.getElementById('tagPaper').getBoundingClientRect().width <= innerWidth - 24"))
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.2)

        # The gap under the last card was a hand-typed guess at the bar's
        # height that had drifted 15px. It is measured now, so this is the
        # assertion that keeps it measured.
        gap = tab.eval_js(
            "(function(){var n=document.getElementById('nav'),r=n.getBoundingClientRect();"
            "var pad=parseFloat(getComputedStyle("
            "document.getElementById('stage')).paddingBottom);"
            "return Math.round(pad-r.height-(innerHeight-r.bottom));})()")
        check("فاصلهٔ زیر محتوا با قد واقعی نوار می‌خواند",
              12 <= gap <= 24, gap)
        # The dock FLOATS now — it is a capsule with the page running under it,
        # not a bar that owns the floor. In a browser tab (no safe-area inset)
        # that float is exactly `--dockgap`; welding it back to 0 would bring
        # back the slab, and adding the inset on top would bring back the
        # finger-width gap on iPhone. Both are one assertion apart.
        floated = tab.eval_js(
            "Math.round(window.innerHeight-document.getElementById('nav')"
            ".getBoundingClientRect().bottom)")
        check("داک شناور است، نه چسبیده به کف", floated == 9, floated)
        check("و از دو طرف هم از لبه فاصله دارد",
              tab.eval_js(
                  "document.getElementById('nav').getBoundingClientRect().left")
              > 8)

        # ── the Live Capsule is information, not a decorative cutout ──────
        check("کپسول زنده نرخ امروز را نشان می‌دهد",
              bool(tab.eval_js("document.getElementById('islandRate').textContent")))
        compact = json.loads(tab.eval_js(
            "JSON.stringify((function(){var r=document.getElementById('liveIsland')"
            ".getBoundingClientRect();return {w:r.width,h:r.height};})())"))
        tab.eval_js("document.querySelector('.island-compact').click()")
        check("تپ، حالت باز را همان فریم روشن می‌کند",
              tab.eval_js("document.getElementById('liveIsland')"
                          ".classList.contains('open')"))
        island_motion = json.loads(tab.eval_js(
            "JSON.stringify((function(){var i=getComputedStyle("
            "document.getElementById('liveIsland'));var e=getComputedStyle("
            "document.getElementById('islandExpanded'));return {"
            "duration:i.transitionDuration,delay:e.transitionDelay,"
            "veil:getComputedStyle(document.getElementById('islandVeil'))"
            ".webkitBackdropFilter||getComputedStyle(document.getElementById("
            "'islandVeil')).backdropFilter};})())"))
        check("انیمیشن آیلند کوتاه و بی‌تأخیر است",
              island_motion["duration"].split(",")[0].strip() in
              ("0.32s", ".32s") and
              island_motion["delay"].split(",")[0].strip() in ("0s", "0ms"),
              island_motion)
        check("بازشدن آیلند محوشدگی سنگین تمام‌صفحه ندارد",
              island_motion["veil"] in ("none", ""), island_motion)
        tab.drain_events(0.7)
        expanded = json.loads(tab.eval_js(
            "JSON.stringify((function(){var r=document.getElementById('liveIsland')"
            ".getBoundingClientRect();return {w:r.width,h:r.height};})())"))
        check("کپسول مثل داینامیک آیلند باز می‌شود",
              expanded["w"] > compact["w"] + 100
              and expanded["h"] > compact["h"] + 120,
              (compact, expanded))
        check("نمای باز هر دو ترازوی زنده را دارد",
              bool(tab.eval_js("document.getElementById('islandMoney').textContent"))
              and "گرم" in tab.eval_js("document.getElementById('islandGold').textContent"))
        tab.eval_js("setIsland(false)")
        tab.drain_events(0.5)

        # ── «داده نمونه» is gone: an empty ledger offers its first REAL row ──
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.5)
        empty_home = json.loads(tab.eval_js(
            "JSON.stringify({demo:!!document.querySelector('[data-act=demo]'),"
            "words:(document.getElementById('stage').innerText"
            "+document.getElementById('navlayer').innerText).indexOf('نمونه'),"
            "card:!!document.querySelector('#stage .firststep'),"
            "cust:!!document.querySelector('.firststep [data-act=cust-sheet]'),"
            "bank:!!document.querySelector('.firststep [data-act=bank-sheet]')})"))
        check("دفتر خالی هیچ دکمه یا متنی از داده نمونه ندارد",
              not empty_home["demo"] and empty_home["words"] < 0, empty_home)
        check("دفتر خالی اولین مشتری و حساب را پیشنهاد می‌دهد",
              empty_home["card"] and empty_home["cust"] and empty_home["bank"],
              empty_home)
        tab.eval_js("document.querySelector('.firststep [data-act=cust-sheet]').click()")
        tab.drain_events(0.9)
        check("«اولین مشتری» فرم مشتری جدید را باز می‌کند",
              tab.eval_js("!!document.getElementById('cu_name')"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)
        tab.eval_js("document.querySelector('.firststep [data-act=bank-sheet]').click()")
        tab.drain_events(1.2)
        check("«حساب یا صندوق» فرم حساب جدید را باز می‌کند",
              tab.eval_js("!!document.getElementById('bk_name')"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)
        tab.eval_js("settingsSheet()")
        for _ in range(40):
            tab.drain_events(0.2)
            if tab.eval_js("!!document.querySelector('#sheetbody [data-act=export-sheet]')"):
                break
        empty_tools = json.loads(tab.eval_js(
            "JSON.stringify({ready:!!document.querySelector('#sheetbody [data-act=export-sheet]'),"
            "demo:!!document.querySelector('#sheetbody [data-act=demo]'),"
            "wipe:!!document.querySelector('#sheetbody [data-act=wipe]')})"))
        check("تنظیمات دفتر خالی نه داده نمونه دارد نه دکمهٔ پاک کردن",
              empty_tools["ready"] and not empty_tools["demo"]
              and not empty_tools["wipe"], empty_tools)
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)

        # A full shop for everything below, from the test-only fixture.
        seed_tab(srv, tab)
        tab.drain_events(1.5)
        check("دفتر آزمایشی بارگذاری شد",
              tab.eval_js("S.data && S.data.customers.length") >= 5,
              tab.eval_js("S.data && S.data.customers.length"))
        tab.eval_js("settingsSheet()")
        for _ in range(40):
            tab.drain_events(0.2)
            if tab.eval_js("!!document.querySelector('#sheetbody [data-act=export-sheet]')"):
                break
        check("دفتر پر دکمهٔ پاک کردن کامل را دارد و داده نمونه را نه",
              tab.eval_js("!!document.querySelector('#sheetbody [data-act=wipe]')"
                          " && !document.querySelector('#sheetbody [data-act=demo]')"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)
        check("کارت «دفترت آماده است» روی دفتر پر نیست",
              not tab.eval_js("!!document.querySelector('#stage .firststep')"))
        check("نرخ امروز روی خانه دیده می‌شود",
              tab.eval_js("document.querySelectorAll('.chipv').length") > 0)
        manual_island = json.loads(tab.eval_js(
            "JSON.stringify((function(){var old=S.data.online_rate;"
            "S.data.online_rate={ok:false};syncLiveIsland(S.data);"
            "var s=document.getElementById('islandState').getBoundingClientRect(),"
            "r=document.getElementById('islandRate').getBoundingClientRect();"
            "var out={state:document.getElementById('islandState').textContent,"
            "gap:s.left-r.right};S.data.online_rate=old;syncLiveIsland(S.data);"
            "return out;})())"))
        check("اونس و گرم در داینامیک آیلند روی هم نمی‌افتند",
              manual_island["state"].startswith("اونس ") and manual_island["gap"] >= 6,
              manual_island)

        # ── «فقط جزیره باید حرکت کند» ──────────────────────────────────────
        # The title bar is deliberately NOT sticky: it leaves with the page and
        # the Dynamic Island is what stays. Asserted by geometry, because the
        # `.stuck` class is added by a scroll handler and lands whether
        # anything moved or not — which is how a `#stage > *` rule once
        # silently overwrote `.topbar{position:sticky}` and nobody noticed for
        # weeks in EITHER direction.
        tab.eval_js("document.getElementById('stage').scrollTop = 600")
        tab.drain_events(0.6)
        check("نوار بالا با صفحه می‌رود، نه اینکه بچسبد",
              tab.eval_js("Math.round(document.querySelector('.topbar')"
                          ".getBoundingClientRect().top)") < -100,
              tab.eval_js("Math.round(document.querySelector('.topbar')"
                          ".getBoundingClientRect().top)"))
        check("ولی جزیرهٔ زنده سرِ جایش می‌ماند",
              tab.eval_js("(function(){var i=document.getElementById("
                          "'liveIsland');return i ? Math.round("
                          "i.getBoundingClientRect().top) : -999;})()") >= 0,
              tab.eval_js("(function(){var i=document.getElementById("
                          "'liveIsland');return i ? Math.round("
                          "i.getBoundingClientRect().top) : -999;})()"))
        check("و نوار بالا روی محتواست، نه زیرش",
              int(tab.eval_js("getComputedStyle(document.querySelector("
                              "'.topbar')).zIndex")) >= 10,
              tab.eval_js("getComputedStyle(document.querySelector("
                          "'.topbar')).zIndex"))
        tab.eval_js("document.getElementById('stage').scrollTop = 0")
        tab.drain_events(0.4)
        # «ریسک باز» is gone from the home screen on Mohsen's instruction — it
        # is coming back in a reworked form later. Asserted rather than just
        # deleted, so re-adding it is a deliberate act and not an accident.
        check("کارت ریسک باز دیگر روی خانه نیست",
              not tab.eval_js("!!document.querySelector('#app .risk')"))
        check("ولی «آخرین کارها» بایگانی کامل دارد",
              tab.eval_js("!!document.querySelector('[data-act=log-sheet]')"))

        # Every tab must paint something.
        for view, needle in [("cust", ".row"), ("bank", ".row"),
                             ("flow", ".card"), ("invest", ".card"),
                             ("stock", ".row"),
                             ("bal", ".row"), ("ana", ".row"),
                             ("tools", ".calc")]:
            tab.eval_js("S.view='%s';render()" % view)
            tab.drain_events(0.35)
            n = tab.eval_js("document.querySelectorAll('#app %s').length" % needle)
            check("تب «%s» محتوا دارد" % view, n > 0, n)

        # The tools calculator must recompute as you type.
        tab.eval_js("S.view='tools';render();recalcTools()")
        tab.drain_events(0.3)
        tab.eval_js("var e=document.getElementById('c_w');e.value='10';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.3)
        out = tab.eval_js("document.getElementById('calcout').textContent")
        check("ماشین‌حساب با تایپ حساب می‌کند", "جمع فاکتور" in (out or ""), out)

        # A sale form: open it, type, see the invoice preview move.
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.5)
        check("فرم فروش باز می‌شود",
              tab.eval_js("document.getElementById('sheet').classList.contains('open')"))
        tab.eval_js("var e=document.getElementById('t_w');e.value='7.5';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.3)
        pre = tab.eval_js("document.getElementById('t_calc').textContent")
        check("پیش‌نمایش فاکتور زیر فرم حساب می‌شود",
              "جمع فاکتور" in (pre or ""), pre)

        # «تا جنس را مشخص نکند اجازهٔ ثبت ندارد» — the refusal arrives while
        # the form is still open, and it names the way out.
        n_no_item = tab.eval_js("S.data.txns.length")
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(1.0)
        check("فروش بدون انتخاب جنس ثبت نمی‌شود",
              tab.eval_js("S.data.txns.length") == n_no_item,
              tab.eval_js("S.data.txns.length"))
        check("و می‌گوید راه دیگرش «فروش پولی» است",
              "پولی" in (tab.eval_js("(document.querySelector('.toast')||{})"
                                     ".textContent") or ""),
              tab.eval_js("(document.querySelector('.toast')||{}).textContent"))
        sale_piece = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return i.cls==='gold' && i.weight>10;})[0]||{}).id")
        tab.eval_js("var s=document.getElementById('t_item');s.value='%d';"
                    "s.dispatchEvent(new Event('input',{bubbles:true}))"
                    % sale_piece)
        tab.drain_events(0.4)
        before = tab.eval_js("S.data.txns.length")
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(1.5)
        after = tab.eval_js("S.data.txns.length")
        check("ثبت فروش از روی صفحه انجام می‌شود", after == before + 1,
              (before, after))
        check("بعد از ثبت، فرم بسته می‌شود",
              not tab.eval_js(
                  "document.getElementById('sheet').classList.contains('open')"))

        # Customer sheet with the dual running balance.
        tab.eval_js("S.view='cust';render();"
                    "document.querySelector('[data-act=open-cust]').click()")
        tab.drain_events(1.0)
        txt = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("کارت مشتری هر دو حساب را نشان می‌دهد",
              "حساب پولی" in (txt or "") and "حساب وزنی" in (txt or ""), txt[:200])

        # Commas must appear WHILE typing, and the caret must not jump.
        tab.eval_js("closeSheet();S.view='home';render();"
                    "document.querySelector('[data-kind=money_in]').click()")
        tab.drain_events(0.5)
        tab.eval_js("var e=document.getElementById('t_total');e.focus();"
                    "e.value='12500000';e.setSelectionRange(8,8);"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.3)
        shown = tab.eval_js("document.getElementById('t_total').value")
        check("مبلغ موقع تایپ کاما می‌گیرد", shown == "12,500,000", shown)
        caret = tab.eval_js("document.getElementById('t_total').selectionStart")
        check("مکان‌نما بعد از کاما گذاشتن پرت نمی‌شود",
              caret == len("12,500,000"), caret)
        # Editing mid-number is where a naive formatter loses the caret.
        tab.eval_js("var e=document.getElementById('t_total');"
                    "e.setSelectionRange(2,2);e.value='125,500,000';"
                    "e.setSelectionRange(3,3);"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.3)
        mid = tab.eval_js("document.getElementById('t_total').value")
        check("ویرایش وسط عدد، گروه‌بندی را دوباره درست می‌کند",
              mid == "125,500,000", mid)
        check("مبلغ کامادار درست خوانده می‌شود",
              tab.eval_js("nval('t_total')") == 125500000,
              tab.eval_js("nval('t_total')"))

        # Editing an existing entry rather than deleting and retyping it.
        tab.eval_js("closeSheet();S.view='home';render();"
                    "Array.from(document.querySelectorAll('[data-act=txn-edit]')).filter(function(x){return /فروش/.test(x.textContent)})[0].click()")
        tab.drain_events(1.0)
        check("تپ روی یک ثبت، فرم ویرایش را باز می‌کند",
              tab.eval_js("!!document.getElementById('t_id')"))
        n_before = tab.eval_js("S.data.txns.length")
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(1.5)
        check("ویرایش، ثبت تازه نمی‌سازد",
              tab.eval_js("S.data.txns.length") == n_before,
              (n_before, tab.eval_js("S.data.txns.length")))

        # Goods in/out must offer an item, since they now move stock.
        tab.eval_js("closeSheet();S.view='home';render();"
                    "document.querySelector('[data-kind=gold_in]').click()")
        tab.drain_events(0.5)
        check("فرم ورود جنس، انتخاب جنس دارد",
              tab.eval_js("!!document.getElementById('t_item')"))

        # «بستن شب» is retired from the UI; historical backend data remains.
        tab.eval_js("closeSheet();S.view='home';render()")
        tab.drain_events(0.6)
        check("خانه دیگر دکمه یا کارت بستن شب ندارد",
              not tab.eval_js("document.getElementById('app').textContent.includes('بستن شب')"))
        tab.eval_js("S.view='bank';render()")
        tab.drain_events(0.4)
        check("بانک هم دکمه و تاریخچهٔ تطبیق ندارد",
              not tab.eval_js("document.getElementById('app').textContent.includes('تطبیق')")
              and not tab.eval_js("!!document.querySelector('[data-act=close-sheet-open]')"))

        # ── the trade modes: a coin form and a gold form share no field ──
        # A coin sale that leaves the coins where they are is a «فروش پولی» —
        # that is what a promise in coins IS, and it is its own button now.
        tab.eval_js("closeSheet();S.view='home';render();"
                    "document.querySelector("
                    "'[data-kind=sell][data-cash=\"1\"]').click()")
        tab.drain_events(0.5)
        # «پولی» offers the four things that can be owed without anything
        # changing hands. جنس و مصنوع، شکسته and آبشده are pieces you point
        # at, and a پولی deal has no piece — they live in the other half.
        check("فرم فروش پولی، انتخاب نوع معامله دارد",
              tab.eval_js("document.querySelectorAll("
                          "'[data-act=trade-mode]').length") == 4,
              tab.eval_js("document.querySelectorAll('[data-act=trade-mode]').length"))
        check("و آبشده در «پولی» نیست",
              not tab.eval_js("!!document.querySelector("
                              "'[data-act=trade-mode][data-trade=melted]')"))
        check("ولی در نیمهٔ جنس‌دار هست",
              tab.eval_js("(function(){closeSheet();"
                          "txnSheet('sell',0,null,'',{cash:false});return 1})()")
              is not None)
        tab.drain_events(1.3)
        check("فرم فروشِ جنس‌دار، آبشده را دارد",
              tab.eval_js("!!document.querySelector("
                          "'[data-act=trade-mode][data-trade=melted]')"))
        tab.eval_js("closeSheet();S.view='home';render();"
                    "document.querySelector("
                    "'[data-kind=sell][data-cash=\"1\"]').click()")
        tab.drain_events(1.3)
        tab.eval_js("document.querySelector('[data-act=trade-mode]"
                    "[data-trade=coin]').click()")
        tab.drain_events(0.4)
        check("حالت سکه، تعداد و قیمت هر سکه می‌خواهد",
              tab.eval_js("!!document.getElementById('t_c') && "
                          "!!document.getElementById('t_up') && "
                          "!!document.getElementById('t_unit')"))
        check("حالت سکه وزن و عیار نمی‌خواهد",
              not tab.eval_js("!!document.getElementById('t_w')"))
        tab.eval_js("var e=document.getElementById('t_c');e.value='3';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.3)
        check("جمع سکه‌ها زنده حساب می‌شود",
              "جمع" in (tab.eval_js(
                  "document.getElementById('t_calc').textContent") or ""))
        cust_id = tab.eval_js("S.data.customers[0].id")
        tab.eval_js("document.getElementById('t_cust').value=%d;"
                    "document.querySelector('[data-act=save-txn]').click()"
                    % cust_id)
        tab.drain_events(1.5)
        pend = tab.eval_js(
            "JSON.stringify((S.data.customers.filter(function(c){"
            "return c.id===%d;})[0]||{}).pend||{})" % cust_id)
        # The obligation is denominated in the VARIETY that was sold, not in a
        # generic coin type — «item:N» is a row of the shelf.
        check("فروش سکهٔ تحویل‌نشده، طرف را سکه‌ای طلبکار می‌کند",
              "item:" in (pend or ""), pend)

        # «پولی»: the metal never moves, both books do.
        tab.eval_js("S.view='home';render();"
                    "document.querySelector("
                    "'[data-kind=sell][data-cash=\"1\"]').click()")
        tab.drain_events(0.5)
        tab.eval_js("document.querySelector('[data-act=trade-mode]"
                    "[data-trade=gold]').click()")
        tab.drain_events(0.4)
        check("«تحویل جنس» دیگر اصلاً وجود ندارد",
              not tab.eval_js("!!document.getElementById('t_deliv')"))
        check("حالت پولی، جای مظنه هم دارد",
              tab.eval_js("!!document.getElementById('t_mes')"))
        tab.eval_js("var e=document.getElementById('t_mes');e.value='32000000';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.3)
        check("مظنه، نرخ گرم را پر می‌کند",
              tab.eval_js("nval('t_r')") > 7_000_000,
              tab.eval_js("val('t_r')"))

        # ── بیلان ────────────────────────────────────────────────────────
        tab.eval_js("closeSheet();S.view='bal';render()")
        tab.drain_events(0.5)
        txt = tab.eval_js("document.getElementById('app').textContent")
        check("بیلان، کل دارایی را به گرم نشان می‌دهد",
              "گرم ۷۵۰" in (txt or ""), (txt or "")[:160])
        check("بیلان، حباب سکه را جدا می‌آورد", "حباب" in (txt or ""))
        check("بیلان، نقد و ارز را هم وزن می‌کند",
              "صندوق نقد" in (txt or "") and "ارز" in (txt or ""))
        check("مقایسه با بیلان قبلی دیده می‌شود",
              "سود و زیانِ طلایی" in (txt or ""))
        n_before = tab.eval_js("S.data.balances.length")
        tab.eval_js("document.querySelector('[data-act=bal-save]').click()")
        tab.drain_events(1.5)
        check("ثبت بیلان امروز کار می‌کند",
              tab.eval_js("S.data.balances.length") == n_before + 1,
              (n_before, tab.eval_js("S.data.balances.length")))
        check("بیلانِ همین حالا اختلاف صفر دارد",
              abs(tab.eval_js("S.data.balances[0].diff_gold")) < 0.01,
              tab.eval_js("S.data.balances[0].diff_gold"))

        # ── the colour rule: debtor red, creditor green ──────────────────
        tab.eval_js("S.view='cust';render()")
        tab.drain_events(0.4)
        check("بدهکار قرمز و طلبکار سبز است",
              tab.eval_js(
                  "(function(){var ok=true;"
                  "S.data.customers.forEach(function(c){"
                  "  if(Math.abs(c.money)<1) return;"
                  "  var want = c.money>0 ? 'n' : 'p';"
                  "  var row = document.querySelector('[data-act=open-cust]"
                  "[data-id=\"'+c.id+'\"] .pill');"
                  "  if(row && row.className.indexOf(want)<0) ok=false;});"
                  "return ok;})()"))

        # ── coins by variety: sell ربع ۸۶, watch ربع ۸۶ go down ──────────
        tab.eval_js("closeSheet();S.view='stock';render()")
        tab.drain_events(0.4)
        txt = tab.eval_js("document.getElementById('app').textContent")
        check("موجودی، هر شش پوشه را جدا نشان می‌دهد",
              all(w in (txt or "") for w in
                  ("آبشده‌ها", "سکه‌ها", "ارزها", "نقره", "کارهای ساخته",
                   "کالاها")),
              (txt or "")[:250])
        check("بخش سکه‌ها تعداد کل دارد", "تعداد کل" in (txt or ""))
        # A folder that vanishes when it empties is a folder you cannot put
        # the first thing into.
        check("پوشهٔ خالی هم سرِ جایش هست",
              tab.eval_js("!!document.getElementById('fold-stone')"))
        check("هر پوشه دکمهٔ افزودنِ خودش را دارد",
              tab.eval_js("document.querySelectorAll("
                          "'.foldcap [data-act=item-sheet]').length") >= 6)
        # ── the folders open and shut ────────────────────────────────────
        tab.eval_js("document.querySelector('.foldcap[data-cls=melted]').click()")
        tab.drain_events(0.7)
        check("پوشه بسته می‌شود",
              tab.eval_js("document.getElementById('fold-melted')"
                          ".classList.contains('shut')"))
        tab.eval_js("document.querySelector('.foldcap[data-cls=melted]').click()")
        tab.drain_events(0.7)
        check("و دوباره باز",
              not tab.eval_js("document.getElementById('fold-melted')"
                              ".classList.contains('shut')"))

        rob = tab.eval_js(
            "JSON.stringify((S.data.items.filter(function(i){"
            "return i.name.indexOf('ربع ۸۶')===0;})[0]||{}))")
        check("نوع سکهٔ «ربع ۸۶» جدا وارد شده", "ربع ۸۶" in (rob or ""), rob)
        rid = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return i.name.indexOf('ربع ۸۶')===0;})[0]||{}).id")
        before = tab.eval_js(
            "(S.data.items.filter(function(i){return i.id===%d;})[0]||{}).count"
            % rid)
        other = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return i.name.indexOf('ربع تاریخ')===0;})[0]||{}).count")

        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.5)
        tab.eval_js("document.querySelector('[data-act=trade-mode]"
                    "[data-trade=coin]').click()")
        tab.drain_events(0.4)
        check("فهرست سکه‌ها از موجودیِ خودم می‌آید",
              "ربع ۸۶" in (tab.eval_js(
                  "document.getElementById('t_unit').textContent") or ""),
              tab.eval_js("document.getElementById('t_unit').textContent"))
        tab.eval_js("var u=document.getElementById('t_unit');u.value='item:%d';"
                    "u.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var c=document.getElementById('t_c');c.value='2';"
                    "c.dispatchEvent(new Event('input',{bubbles:true}));"
                    "document.querySelector('[data-act=save-txn]').click()"
                    % rid)
        tab.drain_events(1.6)
        after = tab.eval_js(
            "(S.data.items.filter(function(i){return i.id===%d;})[0]||{}).count"
            % rid)
        check("فروش ربع ۸۶ از موجودی ربع ۸۶ کم کرد", after == before - 2,
              (before, after))
        check("و به ربع تاریخ پایین دست نزد",
              tab.eval_js("(S.data.items.filter(function(i){"
                          "return i.name.indexOf('ربع تاریخ')===0;})[0]||{}).count")
              == other)
        check("و هیچ‌جا جنس را دستی انتخاب نکردم",
              tab.eval_js("S.data.txns[0].item_id") == rid,
              tab.eval_js("S.data.txns[0].item_id"))

        # ── «امیر بهم آبشده داده» ────────────────────────────────────────
        # The point of the mode is that it takes no preparation: a customer
        # walks in with a bar, and the pile it belongs to makes itself.
        #
        # The home screen used to carry a «🧱 آبشده از مشتری گرفتم» shortcut
        # straight into this form; Mohsen had it removed on 2026-09-06, so
        # the way in is now the ordinary one — «ورود جنس», with آبشده chosen
        # on the trade strip. What is being tested is the FORM, not the tile.
        check("میان‌بُرِ حذف‌شده واقعاً از «ثبت سریع» رفته است",
              tab.eval_js("!document.querySelector("
                          "'[data-act=txn-sheet][data-trade=melted]')"))
        tab.eval_js("closeSheet();S.view='home';render()")
        tab.drain_events(0.6)
        tab.eval_js("txnSheet('gold_in', 0, null, 'melted', {})")
        tab.drain_events(0.8)
        check("«ورود جنس» در حالت آبشده باز می‌شود",
              tab.eval_js("(document.getElementById('t_trade')||{}).value")
              == "melted",
              tab.eval_js("(document.getElementById('t_trade')||{}).value"))
        check("و انگ و آزمایشگاه را می‌پرسد",
              tab.eval_js("!!document.getElementById('t_tag') && "
                          "!!document.getElementById('t_lab')"))
        check("عیار آبشده پیش‌فرض ۹۹۵ است",
              tab.eval_js("document.getElementById('t_p').value") in ("995", 995),
              tab.eval_js("document.getElementById('t_p').value"))
        check("پوشهٔ پیش‌فرض «تازه» است",
              tab.eval_js("document.getElementById('t_item').value") == "",
              tab.eval_js("document.getElementById('t_item').value"))
        amir = tab.eval_js("S.data.customers[0].id")
        before_piles = tab.eval_js(
            "S.data.items.filter(function(i){return i.cls==='melted';}).length")
        before_w = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return i.cls==='melted' && i.name==='آبشده ۹۹۵';})[0]"
            "||{weight:0}).weight")
        tab.eval_js("document.getElementById('t_cust').value='%d';"
                    "var w=document.getElementById('t_w');w.value='18.5';"
                    "w.dispatchEvent(new Event('input',{bubbles:true}))" % amir)
        tab.drain_events(0.4)
        tab.eval_js("document.getElementById('t_item').value='new';"
                    "document.getElementById('t_item').dispatchEvent(new Event('change',{bubbles:true}));")
        tab.drain_events(0.4)
        tab.eval_js("document.getElementById('t_newitem').value='آبشده ۹۹۵ • بوعلی';"
                    "document.getElementById('t_lab').value='بوعلی';"
                    "document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(1.8)
        names = tab.eval_js(
            "S.data.items.filter(function(i){return i.cls==='melted';})"
            ".map(function(i){return i.name})")
        mine = tab.eval_js(
            "(S.data.items.filter(function(i){return i.cls==='melted' && "
            "i.name==='آبشده ۹۹۵ • بوعلی';})[0]||{}).weight")
        check("آبشدهٔ مشتری قطعهٔ خودش را ساخت، به اسم عیار و آزمایشگاهش",
              mine is not None and abs(float(mine) - 18.5) < 0.001,
              (mine, names))
        # عیار is not an identity. A bar assayed at 995 by a different lab is
        # a different object with its own weight, and pouring it onto the one
        # already on the shelf loses both of them at once.
        after_w = tab.eval_js(
            "(S.data.items.filter(function(i){return i.cls==='melted' && "
            "i.name==='آبشده ۹۹۵';})[0]||{weight:0}).weight")
        check("و روی پوشهٔ هم‌عیارِ قبلی ننشست",
              abs(float(after_w) - float(before_w)) < 0.001,
              (before_w, after_w))
        check("پس یک ردیف تازه توی آبشده‌ها نشست",
              tab.eval_js("S.data.items.filter(function(i){"
                          "return i.cls==='melted';}).length")
              == before_piles + 1, (before_piles, names))

        # ── انتخابگر قابل جستجو ─────────────────────────────────────────
        # «یک منویی برام باز میشه و من میتونم انتخاب بکنم — خب این جالب نیست».
        # A native dropdown with sixty customers in it is a list you scroll.
        # Every customer and account field opens a real list with a search box
        # over it now, exactly as the money app does.
        tab.eval_js("closeSheet();S.view='home';render()")
        tab.drain_events(0.8)
        tab.eval_js("document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.8)
        check("کادر مشتری، دیگر منوی خام مرورگر نیست",
              tab.eval_js("(function(){var s=document.getElementById('t_cust');"
                          "return !!(s && s.parentNode.classList"
                          ".contains('gs-wrap') && s.style.display==='none')})()"),
              tab.eval_js("(document.getElementById('t_cust')||{}).outerHTML"))
        check("و کادر حساب هم همین‌طور",
              tab.eval_js("(function(){var s=document.getElementById('t_bank');"
                          "return !!(s && s.parentNode.classList"
                          ".contains('gs-wrap'))})()"))
        check("روی کادر که می‌زنی، اسم مشتری انتخاب‌شده رویش نوشته است",
              tab.eval_js("(function(){var s=document.getElementById('t_cust');"
                          "return s.parentNode.querySelector('.gs-trigger .lbl')"
                          ".textContent === s.options[s.selectedIndex].text})()"),
              tab.eval_js("document.querySelector('#t_cust')"
                          ".parentNode.querySelector('.gs-trigger .lbl')"
                          ".textContent"))
        tab.eval_js("document.getElementById('t_cust')"
                    ".parentNode.querySelector('.gs-trigger').click()")
        tab.drain_events(0.6)
        check("لیست باز می‌شود و جای جستجو دارد",
              tab.eval_js("!!document.querySelector('#gspop.on .gs-q')"))
        check("و همهٔ مشتری‌ها توی لیست‌اند",
              tab.eval_js("document.querySelectorAll('#gspop .gs-opt').length")
              == tab.eval_js("S.data.customers.length"),
              [tab.eval_js("document.querySelectorAll('#gspop .gs-opt').length"),
               tab.eval_js("S.data.customers.length")])
        # The whole point of the popover living in <body>: `#sheetpanel` is
        # transformed, so a fixed list built inside the form would anchor to
        # the form and be clipped by its scroller.
        check("لیست بیرون پنجره ساخته می‌شود، وگرنه بریده می‌شد",
              tab.eval_js("document.getElementById('gspop').parentNode"
                          " === document.body"))
        check("و روی صفحه است، نه بیرونِ آن",
              tab.eval_js("(function(){var r=document.getElementById('gspop')"
                          ".getBoundingClientRect();"
                          "return r.top>=0 && r.bottom<=innerHeight+1 && "
                          "r.left>=0 && r.right<=innerWidth+1})()"),
              tab.eval_js("[document.getElementById('gspop')"
                          ".getBoundingClientRect(), innerHeight, innerWidth]"))
        # Search folds ي/ك and Arabic digits, or a Persian name typed with an
        # Arabic keyboard finds nothing.
        target = tab.eval_js("S.data.customers[2].name")
        tab.eval_js("(function(){var q=document.querySelector('#gspop .gs-q');"
                    "q.value=%r;q.dispatchEvent(new Event('input',"
                    "{bubbles:true}))})()"
                    % target.replace("ی", "ي").replace("ک", "ك"))
        tab.drain_events(0.4)
        check("جستجو با «ي» و «ك» عربی هم همان اسم را پیدا می‌کند",
              tab.eval_js("document.querySelectorAll('#gspop .gs-opt').length")
              >= 1
              and target in (tab.eval_js(
                  "(document.querySelector('#gspop .gs-opt')||{}).textContent")
                  or ""),
              tab.eval_js("document.querySelector('#gspop .gs-list').textContent"))
        tab.eval_js("document.querySelector('#gspop .gs-opt').click()")
        tab.drain_events(0.6)
        # Every name in a picker carries its balance now, so the option text is
        # «حاج رضایی — بدهکار ۱۱۹٫۵ میلیون» rather than the bare name. The row
        # still has to BE that customer, which is what is asserted.
        picked = tab.eval_js("(function(){var s=document.getElementById('t_cust');"
                             "return s.options[s.selectedIndex].text})()")
        check("انتخاب از لیست، همان مقدار را توی فرم می‌گذارد",
              (picked or "").startswith(target), picked)
        check("و مانده‌اش هم کنار اسمش نوشته شده",
              " — " in (picked or "")
              and any(w in (picked or "")
                      for w in ("بدهکار", "طلبکار", "تسویه")), picked)
        check("و اسمش روی کادر می‌نشیند",
              tab.eval_js("document.querySelector('#t_cust')"
                          ".parentNode.querySelector('.gs-trigger .lbl')"
                          ".textContent").startswith(target))
        check("و لیست بسته می‌شود",
              not tab.eval_js("document.getElementById('gspop')"
                              ".classList.contains('shown')"))
        # An account list is grouped — customers, banks, folders — and the
        # group headings have to survive the search.
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-act=transfer-sheet]').click()")
        tab.drain_events(0.9)
        check("حواله هم با کادر جستجوشونده باز می‌شود",
              tab.eval_js("(function(){var s=document.getElementById('tr_from');"
                          "return !!(s && s.parentNode.classList"
                          ".contains('gs-wrap'))})()"))
        tab.eval_js("document.getElementById('tr_from')"
                    ".parentNode.querySelector('.gs-trigger').click()")
        tab.drain_events(0.6)
        check("لیست حساب‌ها سرگروه دارد (مشتری، بانک، پوشه)",
              tab.eval_js("document.querySelectorAll('#gspop .gs-grp').length")
              >= 2,
              tab.eval_js("Array.from(document.querySelectorAll("
                          "'#gspop .gs-grp')).map(function(g){"
                          "return g.textContent})"))
        bank = tab.eval_js("S.data.banks[0].name")
        tab.eval_js("(function(){var q=document.querySelector('#gspop .gs-q');"
                    "q.value=%r;q.dispatchEvent(new Event('input',"
                    "{bubbles:true}))})()" % bank)
        tab.drain_events(0.4)
        check("سرگروهِ خالی زیر جستجو نمی‌ماند",
              tab.eval_js("document.querySelectorAll('#gspop .gs-grp').length")
              == 1,
              tab.eval_js("document.querySelector('#gspop .gs-list').innerHTML"))
        tab.eval_js("document.querySelector('#gspop .gs-opt').click()")
        tab.drain_events(0.6)
        check("انتخاب بانک، پیش‌نمایش حواله را دوباره حساب می‌کند",
              tab.eval_js("(document.getElementById('tr_from')||{}).value", )
              .startswith("bank:")
              and bool(tab.eval_js("document.getElementById('tr_prev')"
                                   ".textContent.trim()")),
              tab.eval_js("[document.getElementById('tr_from').value,"
                          "document.getElementById('tr_prev').textContent]"))
        # A list of its own that scrolls has to be scrollable: dragging down
        # inside it used to throw the whole card away.
        tab.eval_js("document.getElementById('tr_to')"
                    ".parentNode.querySelector('.gs-trigger').click()")
        tab.drain_events(0.6)
        tab.eval_js("""
          (function(){
            var l = document.querySelector('#gspop .gs-list');
            var r = l.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + 10;
            function ev(t, cy){ l.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'touch', pointerId:11,
              clientX:x, clientY:cy })); }
            ev('pointerdown', y);
            [30,120,260,400].forEach(function(d){ ev('pointermove', y+d); });
            ev('pointerup', y+400);
          })()""")
        tab.drain_events(1.0)
        check("کشیدن توی لیست، پنجرهٔ زیرش را نمی‌بندد",
              tab.eval_js("document.getElementById('sheet')"
                          ".classList.contains('open')"))
        tab.eval_js("gsClose();closeSheet()")
        tab.drain_events(0.9)

        # ── the page scrolls, and the bar stays where a bar belongs ──────
        # `#stage` is the scroller now, not the document (see the note beside
        # it). Two things break silently if that is ever undone, and both are
        # invisible in a screenshot of the top of the page.
        tab.eval_js("closeSheet();S.view='cust';render()")
        tab.drain_events(0.9)
        check("صفحه اسکرول می‌شود",
              tab.eval_js("var s=document.getElementById('stage');"
                          "s.scrollHeight > s.clientHeight + 40"),
              tab.eval_js("var s=document.getElementById('stage');"
                          "[s.scrollHeight, s.clientHeight]"))
        tab.eval_js("document.getElementById('stage').scrollTop=260")
        tab.drain_events(0.6)
        check("و سربرگ موقع اسکرول شیشه‌ای می‌شود",
              tab.eval_js("document.querySelector('.topbar')"
                          ".classList.contains('stuck')"))
        # A transform on an ancestor re-homes `position:fixed`. If the stage
        # ever stops being viewport-sized, the tab bar silently moves to the
        # bottom of the DOCUMENT the moment a sheet opens.
        tab.eval_js("document.querySelector('[data-act=cust-sheet]').click()")
        tab.drain_events(1.0)
        check("نوار پایین موقع باز بودن پنجره هم پای صفحه می‌ماند",
              tab.eval_js("var r=document.querySelector('nav')"
                          ".getBoundingClientRect();"
                          "r.bottom > innerHeight*0.7 && r.bottom <= innerHeight+2"),
              tab.eval_js("[document.querySelector('nav')"
                          ".getBoundingClientRect().bottom, innerHeight]"))
        tab.eval_js("closeSheet();document.getElementById('stage').scrollTop=0")
        tab.drain_events(0.9)

        # ── the sheet must be closable, and draggable ────────────────────
        # «باز می‌شود ولی بسته نمی‌شود مگر بیرونش را لمس کنی» — the bug this
        # whole pass started from.
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        # The first transaction sheet is hydrated after its entrance
        # transition.  Wait for the completed panel before feeding it a touch
        # stream: otherwise a loaded CI runner can begin the gesture while
        # the preceding sheet's history dismissal is still settling.
        tab.drain_events(1.0)
        check("پنجره دکمهٔ بستن دارد",
              tab.eval_js("!!document.querySelector("
                          "'#sheetgrip [data-act=close-sheet]')"))
        tab.eval_js("document.querySelector("
                    "'#sheetgrip [data-act=close-sheet]').click()")
        tab.drain_events(1.0)
        check("و با همان دکمه بسته می‌شود",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        tab.eval_js("document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(1.0)
        # Dragged down past the threshold with a real pointer stream.
        tab.eval_js("""
          (function(){
            var g = document.getElementById('sheetgrip');
            var r = g.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + 6;
            function ev(t, cy){ g.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'touch', pointerId:1, clientX:x,
              clientY:cy })); }
            ev('pointerdown', y);
            [20,90,200,340,480].forEach(function(d){ ev('pointermove', y+d); });
            ev('pointerup', y+480);
          })()""")
        tab.drain_events(1.0)
        check("کشیدنش به پایین می‌بنددش",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        # …but a small tug must spring back, or a scrolled form becomes a
        # minefield.
        tab.eval_js("document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(1.0)
        tab.eval_js("""
          (function(){
            var g = document.getElementById('sheetgrip');
            var r = g.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + 6;
            function ev(t, cy, dt){ g.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'touch', pointerId:2, clientX:x,
              clientY:cy })); }
            ev('pointerdown', y);
            ev('pointermove', y+12);
            ev('pointermove', y+20);
            ev('pointerup', y+20);
          })()""")
        tab.drain_events(1.0)
        check("ولی کشیدنِ کوتاه برمی‌گردد سر جایش",
              tab.eval_js("document.getElementById('sheet')"
                          ".classList.contains('open')"))
        # A form that is scrolled must still SCROLL — a downward drag inside it
        # is not a dismissal, and that is the rule the whole gesture rests on.
        tab.eval_js("document.getElementById('sheetbody').scrollTop=400")
        tab.drain_events(0.3)
        tab.eval_js("""
          (function(){
            var b = document.getElementById('sheetbody');
            var r = b.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + 60;
            function ev(t, cy){ b.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'touch', pointerId:5, clientX:x,
              clientY:cy })); }
            ev('pointerdown', y);
            [30,180,360,520].forEach(function(d){ ev('pointermove', y+d); });
            ev('pointerup', y+520);
          })()""")
        tab.drain_events(1.2)
        check("فرمِ اسکرول‌شده با کشیدن پایین بسته نمی‌شود",
              tab.eval_js("document.getElementById('sheet')"
                          ".classList.contains('open')"))

        # …but from the TOP of that same form it is a dismissal, even when the
        # finger lands on a button — and the button must not fire at the end
        # of it, or flicking the sheet away would also submit the form.
        tab.eval_js("document.getElementById('sheetbody').scrollTop=0")
        tab.drain_events(0.3)
        tab.eval_js("""
          (function(){
            var b = document.querySelector(
              '[data-act=trade-mode][data-trade=coin]');
            var r = b.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + r.height/2;
            function ev(t, cy){ b.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'touch', pointerId:3, clientX:x,
              clientY:cy })); }
            ev('pointerdown', y);
            [15,120,260,420].forEach(function(d){ ev('pointermove', y+d); });
            ev('pointerup', y+420);
            b.dispatchEvent(new MouseEvent('click',{bubbles:true,
                                                    cancelable:true}));
          })()""")
        tab.drain_events(1.4)
        # If the click had gone through, `trade-mode` would have re-opened the
        # sheet in coin mode — so a shut sheet is the proof of both halves.
        check("کشیدن از روی دکمه هم می‌بندد",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        check("و آن دکمه را نمی‌زند",
              tab.eval_js("(document.getElementById('t_trade')||{}).value")
              in (None, "", "undefined"),
              tab.eval_js("(document.getElementById('t_trade')||{}).value"))
        # A MOUSE dragging across the sheet is selecting text, not throwing the
        # window away. Telegram Desktop is a real WebKit window with a real
        # mouse, and this app is used in it.
        tab.eval_js("document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.6)
        tab.eval_js("""
          (function(){
            var b = document.getElementById('sheetbody');
            var r = b.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + 40;
            function ev(t, cy){ b.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'mouse', pointerId:7,
              clientX:x, clientY:cy })); }
            ev('pointerdown', y);
            [40,200,420].forEach(function(d){ ev('pointermove', y+d); });
            ev('pointerup', y+420);
          })()""")
        tab.drain_events(1.2)
        check("کشیدن با موس روی متن، پنجره را نمی‌بندد",
              tab.eval_js("document.getElementById('sheet')"
                          ".classList.contains('open')"))
        # …but the handle strip is still a handle for a mouse.
        tab.eval_js("""
          (function(){
            var g = document.getElementById('sheetgrip');
            var r = g.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + 6;
            function ev(t, cy){ g.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'mouse', pointerId:8,
              clientX:x, clientY:cy })); }
            ev('pointerdown', y);
            [20,200,420,600].forEach(function(d){ ev('pointermove', y+d); });
            ev('pointerup', y+600);
          })()""")
        tab.drain_events(1.2)
        check("ولی دستگیره با موس هم دستگیره است",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)

        # ── the ✕ that Mohsen kept pressing and nothing happened ─────────
        # A tug that sprang back used to arm a click-swallower for 400ms on
        # EVERY click, not just the one the browser fires at the end of that
        # drag. So the next tap — usually the ✕, because the card would not
        # go away — was eaten, and the card stayed. Tug, then tap.
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.7)
        tab.eval_js("""
          (function(){
            var g = document.getElementById('sheetgrip');
            var r = g.getBoundingClientRect();
            var x = r.left + r.width/2, y = r.top + 6;
            function ev(t, cy){ g.dispatchEvent(new PointerEvent(t, {
              bubbles:true, cancelable:true, pointerType:'touch', pointerId:21,
              clientX:x, clientY:cy })); }
            ev('pointerdown', y);
            ev('pointermove', y+14);
            ev('pointermove', y+22);
            ev('pointerup', y+22);
          })()""")
        tab.drain_events(0.25)
        check("کشیدنِ کوتاه، پنجره را باز نگه می‌دارد", tab.eval_js(
            "document.getElementById('sheet').classList.contains('open')"))
        tab.eval_js("document.querySelector("
                    "'#sheetgrip [data-act=close-sheet]').click()")
        tab.drain_events(1.0)
        check("و بلافاصله بعدش، ضربدر کار می‌کند",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))

        # The ✕ is the way out for a hand that will not reach the top of a
        # tall card, so it has to be a real target rather than a dot.
        tab.eval_js("document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.7)
        xbox = tab.eval_js(
            "(function(){var r=document.querySelector("
            "'#sheetgrip [data-act=close-sheet]').getBoundingClientRect();"
            "return [Math.round(r.width),Math.round(r.height)];})()")
        check("ضربدر اندازهٔ یک انگشت است", min(xbox) >= 40, xbox)

        # ── the back gesture ─────────────────────────────────────────────
        # On iOS the swipe in from the edge IS history-back. The page never
        # had any history, so the gesture either did nothing or walked out of
        # the app with a card still standing open.
        check("پنجرهٔ باز، یک قدمِ تاریخچه برای خودش برمی‌دارد",
              tab.eval_js("SHNAV") == 1)
        tab.eval_js("history.back()")
        tab.drain_events(1.2)
        check("دکمهٔ برگشت پنجره را می‌بندد",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        # …and closing it any other way has to spend that entry, or every card
        # dismissed by hand leaves one more dead «back» press behind it.
        tab.eval_js("document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.7)
        tab.eval_js("closeSheet()")
        tab.drain_events(1.2)
        check("و بستنِ دستی، آن قدم را پس می‌دهد", tab.eval_js("SHNAV") == 0)

        # A card that is high enough to have its handle under the Dynamic
        # Island is a card that cannot be dragged down: iOS keeps that strip.
        tab.eval_js("document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.9)
        gap = tab.eval_js(
            "Math.round(document.getElementById('sheetpanel')"
            ".getBoundingClientRect().top)")
        check("بالای پنجره زیر نوار وضعیت گیر نمی‌کند", gap >= 40, gap)
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)

        # ── حواله ────────────────────────────────────────────────────────
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-act=transfer-sheet]').click()")
        tab.drain_events(0.6)
        check("فرم حواله باز می‌شود",
              tab.eval_js("!!document.getElementById('tr_from') && "
                          "!!document.getElementById('tr_to')"))
        a_id = tab.eval_js("S.data.customers[0].id")
        b_id = tab.eval_js("S.data.customers[1].id")
        tab.eval_js("document.getElementById('tr_from').value='cust:%d';"
                    "document.getElementById('tr_to').value='cust:%d';"
                    "var e=document.getElementById('tr_a');e.value='1000000';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))"
                    % (a_id, b_id))
        tab.drain_events(0.4)
        prev = tab.eval_js("document.getElementById('tr_prev').textContent")
        check("پیش‌نمایش، حساب هر دو طرف را قبل و بعد نشان می‌دهد",
              (prev or "").count("الان:") == 2
              and all(w in (prev or "") for w in ("بدهکار", "طلبکار")), prev)

        a0 = tab.eval_js("S.data.customers.filter(function(c){"
                         "return c.id===%d;})[0].money" % a_id)
        b0 = tab.eval_js("S.data.customers.filter(function(c){"
                         "return c.id===%d;})[0].money" % b_id)
        bank0 = tab.eval_js("S.data.banks.reduce(function(s,b){"
                            "return s+b.balance;},0)")
        tab.eval_js("document.querySelector('[data-act=save-transfer]').click()")
        tab.drain_events(1.6)
        a1 = tab.eval_js("S.data.customers.filter(function(c){"
                         "return c.id===%d;})[0].money" % a_id)
        b1 = tab.eval_js("S.data.customers.filter(function(c){"
                         "return c.id===%d;})[0].money" % b_id)
        check("حواله از حساب اولی کم و به دومی اضافه کرد",
              abs((a0 - a1) - 1_000_000) < 1 and abs((b1 - b0) - 1_000_000) < 1,
              (a0, a1, b0, b1))
        check("و به هیچ بانکی دست نزد",
              abs(tab.eval_js("S.data.banks.reduce(function(s,b){"
                              "return s+b.balance;},0)") - bank0) < 1)

        # A حواله has two halves; editing one alone would break the pair.
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-act=txn-edit]').click()")
        tab.drain_events(0.6)
        sheet = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("حواله ویرایش نمی‌شود، فقط حذف",
              "حذف این حواله" in (sheet or ""), (sheet or "")[:120])

        # ── تاریخ شمسی، در همان فرمی که هر روز باز می‌شود ────────────────
        tab.eval_js("closeSheet();S.view='home';render();"
                    "document.querySelector('[data-kind=money_in]').click()")
        tab.drain_events(0.6)
        check("فرم دریافت، تاریخ شمسی دارد",
              tab.eval_js("!!document.getElementById('t_day_d') && "
                          "!!document.getElementById('t_day_m') && "
                          "!!document.getElementById('t_day_y')"))
        check("ماه‌ها به اسم شمسی‌اند",
              "مرداد" in (tab.eval_js(
                  "document.getElementById('t_day_m').textContent") or ""))
        check("تاریخ شمسی درست به میلادی برمی‌گردد",
              tab.eval_js("isoOfJ(1405,5,28)") == "2026-08-19",
              tab.eval_js("isoOfJ(1405,5,28)"))
        check("و روزی که وجود ندارد، به آخر ماه می‌چسبد",
              tab.eval_js("clampDay(1404,12,31)") == 29,
              tab.eval_js("clampDay(1404,12,31)"))
        check("تاریخ فهرست‌ها به شکل ۰۵/۲۸ است",
              tab.eval_js("faDate('2026-08-19')") == "۰۵/۲۸",
              tab.eval_js("faDate('2026-08-19')"))
        tab.eval_js("document.getElementById('t_day_d').value='1';"
                    "document.getElementById('t_day_m').value='5';"
                    "document.getElementById('t_day_y').value='1405';"
                    "document.getElementById('t_total').value='5,000,000';"
                    "document.getElementById('t_cust').value=%d;"
                    "document.querySelector('[data-act=save-txn]').click()"
                    % a_id)
        tab.drain_events(1.6)
        # NOT txns[0]: the list is newest-day-first, and an entry dated back a
        # month sorts below today's. The newest ROW is the biggest id.
        newest = ("S.data.txns.reduce(function(a,b){"
                  "return b.id>a.id?b:a;},S.data.txns[0])")
        check("تاریخی که انتخاب کردم همان ثبت شد",
              tab.eval_js(newest + ".day") == "2026-07-23",
              tab.eval_js(newest + ".day"))

        # ── مظنه روی خودِ سطر ────────────────────────────────────────────
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.4)
        check("مظنهٔ معامله روی همان سطر نوشته می‌شود",
              "مظنه" in (tab.eval_js(
                  "document.getElementById('app').textContent") or ""))

        # ── «بیشتر از موجودی نفروش» ──────────────────────────────────────
        rid2 = tab.eval_js(
            "(S.data.items.filter(function(i){return i.cls==='coin';})[0]||{}).id")
        have = tab.eval_js(
            "(S.data.items.filter(function(i){return i.id===%d;})[0]||{}).count"
            % rid2)
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(0.5)
        tab.eval_js("document.querySelector('[data-act=trade-mode]"
                    "[data-trade=coin]').click()")
        tab.drain_events(0.4)
        tab.eval_js("var u=document.getElementById('t_unit');u.value='item:%d';"
                    "u.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var c=document.getElementById('t_c');c.value='%d';"
                    "c.dispatchEvent(new Event('input',{bubbles:true}))"
                    % (rid2, have + 5))
        tab.drain_events(0.4)
        hint = tab.eval_js("document.getElementById('t_stock').textContent")
        check("موجودی سکه توی فرم دیده می‌شود", "موجودی" in (hint or ""), hint)
        check("و بیشتر از موجودی، همان‌جا اخطار می‌دهد",
              "بیشتر از موجودی" in (hint or ""), hint)
        n_before = tab.eval_js("S.data.txns.length")
        tab.eval_js("document.getElementById('t_cust').value=%d;"
                    "document.querySelector('[data-act=save-txn]').click()"
                    % a_id)
        tab.drain_events(1.6)
        check("و ثبت هم نمی‌شود",
              tab.eval_js("S.data.txns.length") == n_before,
              tab.eval_js("S.data.txns.length"))
        check("و موجودی دست‌نخورده ماند",
              tab.eval_js("(S.data.items.filter(function(i){"
                          "return i.id===%d;})[0]||{}).count" % rid2) == have)

        # ── خروجی آبشده: کدام قطعه، و چقدر از آن ─────────────────────────
        tab.eval_js("closeSheet();S.view='home';render();"
                    "document.querySelector('[data-kind=gold_out]').click()")
        tab.drain_events(0.6)
        tab.eval_js("document.querySelector('[data-act=trade-mode][data-trade=melted]').click()")
        tab.drain_events(0.4)
        opts = tab.eval_js("document.getElementById('t_item').textContent")
        check("خروج جنس، قطعه‌های آبشده را با وزنشان می‌آورد",
              "آبشده" in (opts or "") and "گرم" in (opts or ""), opts)
        piece = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return i.cls==='melted';})[0]||{}).id")
        pw = tab.eval_js(
            "(S.data.items.filter(function(i){return i.id===%d;})[0]||{}).weight"
            % piece)
        tab.eval_js("var s=document.getElementById('t_item');s.value='%d';"
                    "s.dispatchEvent(new Event('input',{bubbles:true}))" % piece)
        tab.drain_events(0.4)
        check("موجودیِ همان قطعه زیر انتخاب نوشته می‌شود",
              "گرم" in (tab.eval_js(
                  "document.getElementById('t_have').textContent") or ""))
        tab.eval_js("document.querySelector('[data-act=take-all]').click()")
        tab.drain_events(0.3)
        check("«همه‌اش» وزن کل قطعه را می‌گذارد",
              abs(tab.eval_js("nval('t_w')") - pw) < 0.01,
              tab.eval_js("val('t_w')"))
        tab.eval_js("var e=document.getElementById('t_w');e.value='%s';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))"
                    % (pw / 3))
        tab.drain_events(0.3)
        check("و اگر بخشی از آن را ببری، می‌گوید چقدرش می‌ماند",
              "می‌ماند" in (tab.eval_js(
                  "document.getElementById('t_have').textContent") or ""))
        tab.eval_js("document.getElementById('t_cust').value=%d;"
                    "document.querySelector('[data-act=save-txn]').click()"
                    % a_id)
        tab.drain_events(1.6)
        check("خروج بخشی از قطعه، باقی‌اش را روی قفسه نگه می‌دارد",
              abs(tab.eval_js("(S.data.items.filter(function(i){"
                              "return i.id===%d;})[0]||{}).weight" % piece)
                  - (pw - pw / 3)) < 0.05,
              tab.eval_js("(S.data.items.filter(function(i){"
                          "return i.id===%d;})[0]||{}).weight" % piece))

        # ── پولی: مبلغ بدهی، وزن دربیاید ────────────────────────────────
        tab.eval_js("closeSheet();S.view='home';render();"
                    "document.querySelector('[data-kind=buy]').click()")
        tab.drain_events(0.5)
        tab.eval_js("document.querySelector('[data-act=trade-mode]"
                    "[data-trade=gold]').click()")
        tab.drain_events(0.4)
        check("خرید پولی، جای مبلغ هم دارد",
              tab.eval_js("!!document.getElementById('t_amt')"))
        rate = tab.eval_js("nval('t_r')")
        tab.eval_js("var e=document.getElementById('t_amt');e.focus();"
                    "e.value='100,000,000';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.4)
        check("مبلغ که نوشتم، وزنش خودش درآمد",
              abs(tab.eval_js("nval('t_w')") - 100_000_000 / rate) < 0.01,
              (tab.eval_js("val('t_w')"), rate))

        # ── حواله با پوشه‌ها: طلبی که با جنس تسویه شد ────────────────────
        tab.eval_js("closeSheet();S.view='flow';render();"
                    "document.querySelector('[data-act=transfer-sheet]').click()")
        tab.drain_events(0.6)
        opts = tab.eval_js("document.getElementById('tr_from').innerHTML")
        check("فهرست حواله، بانک‌ها و پوشه‌ها را هم دارد",
              'value="bank:' in (opts or "") and 'value="cat:' in (opts or ""),
              (opts or "")[:160])
        cat_id = tab.eval_js(
            "(S.data.cats.filter(function(c){return c.side==='expense';})[0]"
            "||{}).id")
        c_before = tab.eval_js(
            "(S.data.cats.filter(function(c){return c.id===%d;})[0]||{}).total"
            % cat_id)
        a_before = tab.eval_js("S.data.customers.filter(function(c){"
                               "return c.id===%d;})[0].money" % a_id)
        tab.eval_js("document.getElementById('tr_from').value='cust:%d';"
                    "document.getElementById('tr_to').value='cat:%d';"
                    "var e=document.getElementById('tr_a');e.value='2,000,000';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))"
                    % (a_id, cat_id))
        tab.drain_events(0.4)
        prev = tab.eval_js("document.getElementById('tr_prev').textContent")
        check("پیش‌نمایش، پوشه را به زبان خودش می‌گوید",
              "این پوشه" in (prev or ""), prev)
        tab.eval_js("document.querySelector('[data-act=save-transfer]').click()")
        tab.drain_events(1.6)
        check("حواله به پوشهٔ هزینه، طلب مشتری را کم کرد",
              abs((a_before - tab.eval_js(
                  "S.data.customers.filter(function(c){return c.id===%d;})[0]"
                  ".money" % a_id)) - 2_000_000) < 1)
        check("و همان مبلغ در پوشه نشست",
              abs((tab.eval_js("(S.data.cats.filter(function(c){"
                               "return c.id===%d;})[0]||{}).total" % cat_id)
                   - c_before) - 2_000_000) < 1)

        # ── تحلیل ────────────────────────────────────────────────────────
        tab.eval_js("closeSheet();S.view='ana';render()")
        tab.drain_events(0.6)
        txt = tab.eval_js("document.getElementById('app').textContent")
        check("تحلیل، برایند معامله‌ها را می‌آورد",
              "برایندِ معامله‌هایت" in (txt or ""), (txt or "")[:160])
        check("تحلیل، محقق‌شده و روی کاغذ را جدا می‌کند",
              "محقق‌شده" in (txt or "") and "روی کاغذ" in (txt or ""))
        check("تحلیل، جای سرمایه را نشان می‌دهد",
              "اصلِ سرمایه‌ات کجاست" in (txt or ""))
        check("تحلیل فقط طلا نیست",
              any(w in (txt or "") for w in ("نقره", "ارز", "سکه")))
        check("تحلیل، بازار را هم می‌خواند", "بازار، هفت و سی روزه" in (txt or ""))

        # ── بازنگری ۱۴۰۵/۰۶: آنچه روی صفحه عوض شد ────────────────────────
        # Each of these is a thing a person has to be able to SEE, which is
        # why they are here and not in the API suite: the ledger being right
        # about a discount says nothing about whether the shopkeeper can find
        # the button that writes one.
        tab.eval_js("closeSheet();S.view='cust';render()")
        tab.drain_events(0.7)
        # باز and تسویه are one segment side by side now, not two stacked
        # lists — `scripts/test-gold-contacts.py` measures the shape of it;
        # this only asks that the switch is on the screen and that it works.
        seg = tab.eval_js("(function(){var b=document.getElementById('custseg');"
                          "return b ? b.textContent : ''})()")
        check("مشتری‌ها یک نوارِ باز و تسویه دارد",
              "باز" in (seg or "") and "تسویه" in (seg or ""), (seg or "")[:120])
        # Someone with nothing open must fall out of «باز» and into «تسویه».
        tab.eval_js("(function(){var c=S.data.customers[0];"
                    "c.money=0;c.gold=0;c.pend={};c.name='صفرشده';render()})()")
        tab.drain_events(0.5)
        check("کسی که تسویه است، از فهرستِ «باز» می‌افتد بیرون",
              "صفرشده" not in (tab.eval_js(
                  "document.getElementById('custlist').textContent") or ""))
        tab.eval_js("var b=document.querySelector("
                    "'#custseg button[data-f=\"done\"]'); b && b.click()")
        tab.drain_events(0.5)
        check("…و زیر «تسویه» پیدایش می‌شود",
              "صفرشده" in (tab.eval_js(
                  "document.getElementById('custlist').textContent") or ""))
        tab.eval_js("api('state').then(render)")
        tab.drain_events(1.2)

        # The balance rides along in every picker.
        tab.eval_js("S.view='home';render();txnSheet('money_in',0)")
        tab.drain_events(0.9)
        check("موجودی هر بانک کنار اسمش در فهرست نوشته شده",
              tab.eval_js("(function(){var s=document.getElementById('t_bank');"
                          "for(var i=0;i<s.options.length;i++)"
                          "if(s.options[i].value) return s.options[i].text;"
                          "return ''})()").count("—") >= 1,
              tab.eval_js("(function(){var s=document.getElementById('t_bank');"
                          "return s.options[1] && s.options[1].text})()"))
        check("و مانده مشتری همیشه جلوی چشم است، بی‌آنکه برگردی صفحهٔ قبل",
              tab.eval_js("!!document.getElementById('t_bal') && "
                          "document.getElementById('t_bal').textContent"
                          ".indexOf('مانده حساب')>=0"),
              tab.eval_js("(document.getElementById('t_bal')||{}).textContent"))
        # …and it follows the picker rather than being a snapshot of whoever
        # happened to be first in the list.
        first = tab.eval_js("S.data.customers[0].name")
        other = tab.eval_js("S.data.customers[3].name")
        tab.eval_js("(function(){var s=document.getElementById('t_cust');"
                    "s.value=String(S.data.customers[3].id);"
                    "s.dispatchEvent(new Event('input',{bubbles:true}))})()")
        tab.drain_events(0.5)
        strip = tab.eval_js("document.getElementById('t_bal').textContent")
        check("و با عوض شدن مشتری، مانده هم عوض می‌شود",
              other in (strip or "") and first not in (strip or ""), strip)

        # خروج جنس has TWO shapes since f6ec6a0, and the server enforces the
        # difference (`kind=="gold_out"` with a bulk trade forces `total` and
        # `profit_amt` to zero): bulk metal settles purely in weight, so the
        # only profit that means anything is a percentage ON that weight —
        # there is no money leg to put a toman figure on. A COUNTED خروج
        # (سکه، ارز) does have one, and keeps both boxes.
        tab.eval_js("closeSheet();txnSheet('gold_out',S.data.customers[0].id)")
        tab.drain_events(0.9)
        tab.eval_js("document.querySelector("
                    "'#sheetbody [data-act=trade-mode][data-trade=melted]')"
                    ".click()")
        tab.drain_events(0.9)
        check("خروج جنسِ آبشده فقط سود درصدی دارد (بدون پای پولی)",
              tab.eval_js("val('t_trade')") in ("gold", "melted", "scrap")
              and tab.eval_js("!!document.getElementById('t_prof')")
              and not tab.eval_js("!!document.getElementById('t_profamt')"),
              tab.eval_js("val('t_trade')"))
        # `t_trade` is a hidden input — the mode is a button, and pressing it
        # REBUILDS the form (a coin form and a gold form share almost no
        # field). So press the button, then wait for the rebuild to land.
        tab.eval_js("document.querySelector("
                    "'#sheetbody [data-act=trade-mode][data-trade=coin]')"
                    ".click()")
        tab.drain_events(0.9)
        check("ولی خروجِ شمارشی هم سود درصدی دارد هم سود تومانی",
              tab.eval_js("!!document.getElementById('t_prof')")
              and tab.eval_js("!!document.getElementById('t_profamt')"),
              tab.eval_js("val('t_trade')"))
        tab.eval_js("closeSheet();txnSheet('gold_out',S.data.customers[0].id)")
        tab.drain_events(0.9)
        tab.eval_js("(function(){var w=document.getElementById('t_w');"
                    "w.value='10';w.dispatchEvent(new Event('input',{bubbles:true}));"
                    "var p=document.getElementById('t_prof');p.value='3';"
                    "p.dispatchEvent(new Event('input',{bubbles:true}))})()")
        tab.drain_events(0.5)
        note = tab.eval_js("document.getElementById('t_profnote').textContent")
        check("و پیش از ثبت می‌گوید ۱۰ گرم چطور ۱۰٫۳ گرم می‌شود",
              "۱۰٫۳" in (note or ""), note)

        # آبشده: no name box, a note box, and a name it works out itself.
        tab.eval_js("closeSheet();S.view='stock';render();"
                    "itemSheet(null,'melted')")
        tab.drain_events(0.9)
        check("فرم آبشده دیگر اسم نمی‌خواهد",
              not tab.eval_js("!!document.getElementById('it_name')"))
        check("ولی توضیحات اختیاری دارد",
              tab.eval_js("!!document.getElementById('it_note')"))
        check("و اسمی که خودش می‌گذارد را همان‌جا نشان می‌دهد",
              "آبشده" in (tab.eval_js(
                  "document.getElementById('it_auto').textContent") or ""),
              tab.eval_js("(document.getElementById('it_auto')||{}).textContent"))

        # وزن / مظنه / قیمت کل — any two give the third, and the two that were
        # given must not drift while the third is worked out.
        tab.eval_js("closeSheet();S.view='home';render();"
                    "txnSheet('buy',S.data.customers[0].id,null,'gold')")
        tab.drain_events(0.9)
        rate0 = tab.eval_js("nval('t_r')")
        tab.eval_js("(function(){var w=document.getElementById('t_w');w.focus();"
                    "w.value='10';w.dispatchEvent(new Event('input',"
                    "{bubbles:true}))})()")
        tab.drain_events(0.5)
        check("وزن و مظنه که باشد، قیمت کل خودش درمی‌آید",
              abs(tab.eval_js("nval('t_amt')") - 10 * rate0) < 2,
              (tab.eval_js("val('t_amt')"), rate0))
        check("و نرخ سر جایش می‌ماند", abs(tab.eval_js("nval('t_r')") - rate0) < 1,
              tab.eval_js("nval('t_r')"))
        # Now round the total by hand: the rate is the thing that gives.
        tab.eval_js("(function(){var a=document.getElementById('t_amt');a.focus();"
                    "a.value='80,000,000';a.dispatchEvent(new Event('input',"
                    "{bubbles:true}));a.blur()})()")
        tab.drain_events(0.5)
        check("وزن و قیمت کل که باشد، مظنه خودش درمی‌آید",
              abs(tab.eval_js("nval('t_r')") - 8_000_000) < 2,
              tab.eval_js("val('t_r')"))
        check("و وزنی که دستی نوشته بودی دست نمی‌خورد",
              abs(tab.eval_js("nval('t_w')") - 10) < 0.001,
              tab.eval_js("val('t_w')"))

        # ── سه رقم اعشار، روی همان صفحه‌ای که تایپ می‌شود ────────────────
        # Mohsen's own example: «اگر یک گرم طلا ۲۰ میلیون است و ۱٫۱۱۱ گرم
        # می‌دهیم، قیمت ۲۲٬۲۲۰٬۰۰۰ است — نه ۲۲٬۲۲۲٬۲۲۲.» The number the box
        # shows has to be the number the ledger charges, so the screen is
        # asked here and the saved row is asked in the API suite.
        tab.eval_js("closeSheet();S.view='home';render();"
                    "txnSheet('buy',S.data.customers[0].id,null,'gold')")
        tab.drain_events(0.9)
        tab.eval_js("(function(){"
                    "var r=document.getElementById('t_r');r.focus();"
                    "r.value='20,000,000';"
                    "r.dispatchEvent(new Event('input',{bubbles:true}));r.blur();"
                    "var w=document.getElementById('t_w');w.focus();"
                    "w.value='1.111';"
                    "w.dispatchEvent(new Event('input',{bubbles:true}))})()")
        tab.drain_events(0.6)
        check("۱٫۱۱۱ گرم با نرخ ۲۰ میلیون، دقیقاً ۲۲٬۲۲۰٬۰۰۰ می‌شود",
              abs(tab.eval_js("nval('t_amt')") - 22_220_000) < 1,
              tab.eval_js("val('t_amt')"))
        # …and with a purity, the amount follows the weight that is PRINTED.
        tab.eval_js("(function(){var p=document.getElementById('t_p');"
                    "p.focus();p.value='740';"
                    "p.dispatchEvent(new Event('input',{bubbles:true}));p.blur();"
                    "var w=document.getElementById('t_w');w.focus();"
                    "w.value='1.111';"
                    "w.dispatchEvent(new Event('input',{bubbles:true}))})()")
        tab.drain_events(0.6)
        check("و با عیار ۷۴۰ هم روی وزنِ سه‌رقمی حساب می‌شود",
              abs(tab.eval_js("nval('t_amt')") - 1.096 * 20_000_000) < 1,
              tab.eval_js("val('t_amt')"))
        check("همان عددی که خودِ سرور می‌گیرد",
              tab.eval_js("to750(1.111, 740)") == 1.096,
              tab.eval_js("to750(1.111, 740)"))

        # ── «چاپ رسید»: pick rows, then build the URL that prints them ────
        # The PDF itself is proved in scripts/test-gold-receipt.py, which
        # reads the finished file back. What can only be checked HERE is that
        # the taps reach it: selection mode, the count, and a query string
        # that names the rows that were actually ticked.
        cidp = tab.eval_js(
            "(S.data.customers.filter(function(c){return Math.abs(c.money)>1})"
            "[0]||S.data.customers[0]).id")
        tab.eval_js("closeSheet();S.view='cust';render();openCustomer(%d)" % cidp)
        tab.drain_events(1.4)
        check("کارت مشتری دکمهٔ چاپ رسید دارد",
              tab.eval_js("!!document.querySelector('[data-act=print-sheet]')"))
        # The boxes are in the markup the whole time now — that is what makes
        # entering the mode free — so what has to be true is that none of them
        # is VISIBLE until it is asked for. A statement being read must not
        # look like a form being filled in.
        shown = ("Array.prototype.filter.call("
                 "document.querySelectorAll('.pk'),"
                 "function(e){return e.offsetParent!==null;}).length")
        check("و بدون حالت انتخاب، هیچ تیکی دیده نمی‌شود",
              tab.eval_js(shown) == 0, tab.eval_js(shown))

        # ── and turning it on must not move the page ────────────────────
        # Mohsen: «وقتی انتخاب میکنیم انگار دوباره صفحه از اول لود میشه و من
        # باید دوباره اسکرول بکنم». It did: the mode re-fetched the statement
        # and rebuilt the card, so the ledger jumped back to the top under a
        # thumb that had just scrolled down it to find these very rows.
        # What must hold is NOT that scrollTop is unchanged — the counter bar
        # appears above the list, so the number has to grow by exactly its
        # height for the page to stand still. The invariant is that the ROW a
        # person was reading stays where it was on the glass.
        tab.eval_js("document.getElementById('sheetbody').scrollTop = 260")
        tab.drain_events(0.4)
        tab.eval_js("window.__probe = document.querySelectorAll("
                    "'#custrows .row.stmt')[1];"
                    "window.__top0 = __probe ? Math.round("
                    "__probe.getBoundingClientRect().top) : null;")
        tab.eval_js("document.querySelector('[data-act=pick-mode]').click()")
        tab.drain_events(1.5)
        drift = tab.eval_js(
            "window.__probe ? Math.round(Math.abs("
            "window.__probe.getBoundingClientRect().top - window.__top0)) : -1")
        check("حالت انتخاب، سطری را که می‌خوانی سر جایش نگه می‌دارد",
              0 <= drift <= 8, (drift, tab.eval_js("window.__top0")))
        # …and the reason it can: the row is the SAME element. A rebuild is
        # what threw the reader back to the top, so identity is the check that
        # actually pins the fix.
        check("چون اصلاً سطرها را از نو نمی‌سازد",
              tab.eval_js("window.__probe === document.querySelectorAll("
                          "'#custrows .row.stmt')[1]"))
        boxes = tab.eval_js(shown)
        check("«انتخاب برای چاپ» روی هر سطر یک تیک می‌گذارد", boxes > 0, boxes)
        tab.eval_js("var b=document.querySelectorAll('.pk');b[0].click();"
                    "if(b[1])b[1].click();")
        tab.drain_events(0.5)
        want = min(boxes, 2)
        check("شمارندهٔ نوار انتخاب درست است",
              tab.eval_js("pickCount()") == want,
              tab.eval_js("document.getElementById('pkn').textContent"))
        check("تیک‌ها روی خود سطرها دیده می‌شوند",
              tab.eval_js("document.querySelectorAll('.pk.on').length") == want)
        totals = json.loads(tab.eval_js("JSON.stringify(pickTotals())"))
        check("جمع زنده همان موقع پایین کارت دیده می‌شود",
              tab.eval_js("document.getElementById('pickfooter').offsetParent"
                          "!==null && document.getElementById('sheetpanel')"
                          ".classList.contains('pick-totals-on')"))
        check("جمع ریالی، وزنی، بدهکار و طلبکار همه هستند",
              totals["count"] == want and
              all(k in totals for k in ("moneyDebt", "moneyCredit",
                                        "goldDebt", "goldCredit",
                                        "columnMoney", "columnWeight")), totals)
        check("جمع‌ها به PDF منتقل نشده‌اند؛ همین‌جای صفحه‌اند",
              "جمع ستون مبلغ" in tab.eval_js(
                  "document.getElementById('pickfooter').textContent") and
              "جمع ستون وزن" in tab.eval_js(
                  "document.getElementById('pickfooter').textContent"))
        check("فوتر جمع، به لبهٔ پایین کارت چسبیده است",
              tab.eval_js("(function(){var f=document.getElementById("
                          "'pickfooter').getBoundingClientRect();var p="
                          "document.getElementById('sheetpanel')"
                          ".getBoundingClientRect();return Math.abs(f.bottom-"
                          "p.bottom)<2;})()"))

        tab.eval_js("document.querySelector('.pickbar [data-act=print-sheet]')"
                    ".click()")
        tab.drain_events(1.5)
        url = tab.eval_js("rcpUrl()")
        check("فرم چاپ با «فقط انتخاب‌شده‌ها» باز می‌شود",
              "ids=" in url and url.count(",") == want - 1, url)
        check("و شناسهٔ همان مشتری را می‌برد", ("id=%d&" % cidp) in url, url)
        # Every switch on the form has to reach the query string, or a person
        # turns something off and the PDF comes back with it on.
        tab.eval_js("document.querySelector('[data-act=rc-opt][data-k=signature]')"
                    ".click()")
        tab.drain_events(0.4)
        check("خاموش‌کردن یک گزینه در آدرس می‌نشیند",
              "signature=0" in tab.eval_js("rcpUrl()"), tab.eval_js("rcpUrl()"))
        check("و کلید روی صفحه هم خاموش می‌شود",
              not tab.eval_js(
                  "document.querySelector('[data-act=rc-opt][data-k=signature]')"
                  ".querySelector('.sw').classList.contains('on')"))
        tab.eval_js("document.querySelector('[data-act=rc-rows][data-v=range]')"
                    ".click()")
        tab.drain_events(1.2)
        check("با «همهٔ این بازه»، دیگر شناسه‌ای فرستاده نمی‌شود",
              "ids=" not in tab.eval_js("rcpUrl()"), tab.eval_js("rcpUrl()"))
        check("و نوار تاریخِ خودِ رسید ظاهر می‌شود",
              tab.eval_js("!!document.querySelector('[data-act=range]"
                          "[data-ctx=rcp]')"))
        tab.eval_js("closeSheet();pickReset()")
        tab.drain_events(0.7)

        # ── the card comes up in the same frame as the tap ───────────────
        # «وقتی روی هر مخاطبی کلیک میکنم مقداری با تاخیر میاد بالا». It did:
        # the card waited for a whole statement round trip before it would
        # show anything at all, so a tap on a name lit nothing until the
        # server came back. Everything above the rows was already on the
        # device the whole time.
        tab.eval_js("closeSheet();pickReset();S.view='cust';render()")
        tab.drain_events(0.8)
        painted = tab.eval_js(
            "(function(){openCustomer(%d);"
            "var b=document.getElementById('sheetbody');"
            "return [b.textContent.indexOf('حساب پولی')>=0,"
            "        !!document.getElementById('custrows'),"
            "        !!b.querySelector('.skel')];})()" % cidp)
        check("کارت مشتری در همان لحظه بالا می‌آید، نه بعد از رفت‌وبرگشت",
              painted[0] is True, painted)
        check("و جای گردش حساب را خالی نگه می‌دارد تا برسد",
              painted[1] is True and painted[2] is True, painted)
        tab.drain_events(1.4)
        check("و بعد سطرها در همان جا می‌نشینند",
              tab.eval_js("!!document.querySelector('#custrows .row.stmt')")
              or tab.eval_js("!!document.querySelector('#custrows .empty')"))
        check("و اسکلت رفته است",
              not tab.eval_js("!!document.querySelector('#custrows .skel')"))

        # A card thrown away while its rows were still in the air must STAY
        # thrown away. A window that comes back after you dismissed it is a
        # worse bug than the delay this was fixing.
        tab.eval_js("closeSheet();openCustomer(%d);closeSheet()" % cidp)
        tab.drain_events(1.6)
        check("کارتی که بستی، با رسیدن جوابش برنمی‌گردد",
              not tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))

        # An answer for a customer nobody is looking at any more must be
        # dropped, not painted over the one they ARE looking at.
        other = tab.eval_js(
            "(S.data.customers.filter(function(c){return c.id!==%d})[0]||{}).id"
            % cidp)
        if other:
            tab.eval_js("openCustomer(%d);openCustomer(%d)" % (cidp, other))
            tab.drain_events(1.6)
            name = tab.eval_js(
                "(S.data.customers.filter(function(c){return c.id===%d})[0]"
                "||{}).name" % other)
            check("و جوابِ کارتی که رهایش کرده‌ای، روی کارت بعدی نمی‌نشیند",
                  name in (tab.eval_js("document.querySelector('.sh-h')"
                                       ".textContent") or ""), name)

        # ── one line of گردش حساب, on a phone ────────────────────────────
        # «همهٔ مشخصات توی گوشی توی یک خط جا نشده، مظنه نصفش جا نشده.»
        tab.eval_js("closeSheet();openCustomer(%d)" % cidp)
        tab.drain_events(1.5)
        rowinfo = tab.eval_js("""
          (function(){
            var r = document.querySelector('#custrows .row.stmt');
            if(!r) return null;
            var mid = r.querySelector('.mid');
            var end = r.querySelector('.end .e2');
            var cut = Array.prototype.some.call(
              r.querySelectorAll('.t2'),
              function(e){ return e.scrollWidth > e.clientWidth + 1; });
            return { lines: mid.querySelectorAll('.t2').length,
                     cut: cut,
                     bal: end ? end.textContent : '' };
          })()""")
        if rowinfo:
            check("مشخصات معامله در دو خط می‌نشیند",
                  rowinfo["lines"] >= 1, rowinfo)
            check("و هیچ‌کدامشان نصفه بریده نمی‌شود",
                  rowinfo["cut"] is False, rowinfo)
            # «مانده» is the figure a customer checks against their own paper,
            # so it is spelled out — «۲٫۱ میلیارد» cannot be checked.
            check("و مانده گرد نشده است",
                  "میلیارد" not in rowinfo["bal"]
                  and "میلیون" not in rowinfo["bal"], rowinfo["bal"])

        # ── مانده اول دوره، بدون کیبوردِ منفی ─────────────────────────────
        # iOS's decimal keypad has no minus key, so a customer the shop OWES
        # simply could not be entered. The sign is a question with two
        # answers, and now it is asked in words.
        tab.eval_js("closeSheet();S.view='cust';render();custSheet(null)")
        tab.drain_events(0.9)
        check("فرم مشتری، جای منها دکمهٔ بدهکار/طلبکار دارد",
              tab.eval_js("document.querySelectorAll("
                          "'[data-act=cu-side][data-k=cu_om]').length") == 2)
        tab.eval_js("document.getElementById('cu_name').value='بدهکارم به او';"
                    "document.getElementById('cu_om').value='5000000';"
                    "document.querySelector('[data-act=cu-side]"
                    "[data-k=cu_om][data-v=\"-1\"]').click()")
        tab.drain_events(0.4)
        check("«طلبکار است» مانده را منفی می‌کند",
              tab.eval_js("openVal('cu_om')") == -5000000,
              tab.eval_js("openVal('cu_om')"))
        tab.eval_js("document.querySelector('[data-act=save-cust]').click()")
        tab.drain_events(2.0)
        made = tab.eval_js(
            "(S.data.customers.filter(function(c){"
            "return c.name==='بدهکارم به او';})[0]||{}).open_money")
        check("و همان‌طور منفی ذخیره می‌شود", made == -5000000, made)

        # ── تاریخچهٔ یک جنس ──────────────────────────────────────────────
        # «سکهٔ ربع ۸۶ را انتخاب کنم و هر ورود و خروجی‌اش را نشان بده.»
        tab.eval_js("closeSheet();S.view='stock';render()")
        tab.drain_events(0.9)
        check("هر ردیف موجودی، دکمهٔ تاریخچه دارد",
              tab.eval_js("document.querySelectorAll("
                          "'[data-act=item-history]').length") > 0)
        hid = tab.eval_js(
            "(S.data.items.filter(function(i){return i.cls==='coin';})[0]"
            "||S.data.items[0]).id")
        tab.eval_js("itemHistory(%d)" % hid)
        tab.drain_events(1.6)
        hist = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("تاریخچه، موجودی الانش را بالای صفحه می‌گوید",
              "الان روی قفسه" in (hist or ""), (hist or "")[:160])
        check("و ورودی و خروجی بازه را جدا می‌شمارد",
              "ورودی / خروجی" in (hist or ""))
        # …and that scale has to be FILLED, not left holding its placeholder.
        # The rows arriving and the number above them arriving are two separate
        # patches, and only one of them was written the first time.
        check("و عددش هم واقعاً می‌نشیند، نه اینکه «…» بماند",
              "…" not in (tab.eval_js(
                  "(document.getElementById('ithsum')||{}).textContent") or "…"),
              tab.eval_js("(document.getElementById('ithsum')||{}).textContent"))
        check("و بازهٔ تاریخ خودش را دارد",
              tab.eval_js("!!document.querySelector('[data-act=range]"
                          "[data-ctx=item]')"))
        check("سطرهایش طرفِ معامله را اول می‌نویسند",
              tab.eval_js("!!document.querySelector('#ithrows .row .t1')"))
        # The pile that emptied and left the shelf is exactly the one whose
        # history somebody needs — «به کی فروختمش».
        tab.eval_js("closeSheet();itemPicker()")
        tab.drain_events(1.0)
        check("فهرست تاریخچه، تمام‌شده‌ها را هم دارد",
              tab.eval_js("document.querySelectorAll("
                          "'#ith_list [data-act=item-history]').length")
              >= tab.eval_js("S.data.items.length"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.8)

        # تخفیف, end to end, from the customer's own card.
        cid2 = tab.eval_js(
            "(S.data.customers.filter(function(c){return c.money>1})[0]||{}).id")
        tab.eval_js("closeSheet();S.view='cust';render();openCustomer(%d)" % cid2)
        tab.drain_events(1.3)
        check("روی کارت مشتریِ بدهکار، دکمهٔ تخفیف هست",
              tab.eval_js("!!document.querySelector('[data-act=discount-sheet]')"))
        tab.eval_js("document.querySelector('[data-act=discount-sheet]').click()")
        tab.drain_events(0.9)
        box = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("و می‌گوید این تخفیف به کدام دفترِ خودت می‌رود",
              "هزینه‌هایت" in (box or "") or "درآمدهایت" in (box or ""),
              (box or "")[:200])
        check("و مبلغ را بدون علامت منفی جلویت می‌گذارد",
              not tab.eval_js("val('dc_a')").strip().startswith("-"),
              tab.eval_js("val('dc_a')"))
        tab.eval_js("document.querySelector('[data-act=save-discount]').click()")
        tab.drain_events(2.2)
        after = tab.eval_js(
            "(S.data.customers.filter(function(c){return c.id===%d})[0]||{}).money"
            % cid2)
        check("تخفیف که ثبت شد، حسابش صفر می‌شود", abs(after or 0) < 1, after)
        tab.eval_js("closeSheet();S.view='flow';render()")
        tab.drain_events(0.8)
        flow = tab.eval_js("document.getElementById('app').textContent")
        check("و برایند تخفیف‌ها یک‌جا روی صفحهٔ خرج می‌آید",
              "برایند تخفیف‌ها" in (flow or ""))
        check("با هر دو سمتش، جدا از هم",
              "به ضررم بود" in (flow or "") and "به نفعم بود" in (flow or ""))

        # A folder's own history, with income reading positive.
        kid = tab.eval_js(
            "S.data.cats.filter(function(c){return c.side==='income'"
            "&& c.count>0})[0].id")
        tab.eval_js("S.cat=%d;catOpen(%d)" % (kid, kid))
        tab.drain_events(1.4)
        body = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("پوشهٔ درآمد، تاریخچهٔ تک‌تک اعمالش را دارد",
              "تاریخچه" in (body or ""), (body or "")[:160])
        check("و عددش دیگر منفی نشان داده نمی‌شود",
              "+" in (body or "") and "درآمد، مثبت" in (body or ""),
              (body or "")[:300])
        check("ردیف‌هایش هم سبز و مثبت‌اند",
              tab.eval_js("!!document.querySelector('#sheetbody .row .e1.pos')"))

        # A bank's own history.
        tab.eval_js("closeSheet();S.view='bank';render()")
        tab.drain_events(0.7)
        check("ضربه روی بانک، تاریخچه‌اش را باز می‌کند، نه تنظیماتش را",
              tab.eval_js("!!document.querySelector('[data-act=bank-open]')"))
        tab.eval_js("S.bank=S.data.banks[1].id;bankOpen(S.data.banks[1].id)")
        tab.drain_events(1.4)
        body = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("و چیزی که آمده و چیزی که رفته، به تفکیک نوشته شده",
              "آمده" in (body or "") and "رفته" in (body or ""),
              (body or "")[:200])
        check("با مانده‌ی هر سطر، مثل کارت مشتری",
              (body or "").count("مانده") >= 1)

        # The date range, on the archive that keeps everything.
        tab.eval_js("closeSheet();S.view='home';render();logSheet()")
        tab.drain_events(1.6)
        allrows = tab.eval_js("document.querySelectorAll('#logrows .row').length")
        check("بایگانی، همهٔ کارها را از اول می‌آورد", allrows > 10, allrows)
        check("و نوار تاریخ دارد",
              tab.eval_js("!!document.querySelector('[data-act=range]')"))
        tab.eval_js("document.querySelector("
                    "'[data-act=range][data-mode=\"7\"]').click()")
        tab.drain_events(1.6)
        few = tab.eval_js("document.querySelectorAll('#logrows .row').length")
        check("و با انتخاب بازه، فقط همان بازه را نشان می‌دهد",
              few <= allrows and tab.eval_js(
                  "document.getElementById('sheetbody').textContent")
              .find("از ") >= 0, (allrows, few))
        tab.eval_js("document.querySelector("
                    "'[data-act=range][data-mode=\"custom\"]').click()")
        tab.drain_events(1.2)
        check("و «دلخواه» دو تا تاریخ می‌خواهد — از این تاریخ تا آن تاریخ",
              tab.eval_js("!!document.getElementById('rg_log_f_d') && "
                          "!!document.getElementById('rg_log_t_d')"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)

        # An emptied آبشده leaves موجودی, and comes back if the entry goes.
        tab.eval_js("S.view='stock';render()")
        tab.drain_events(0.7)
        pile = tab.eval_js(
            "(S.data.items.filter(function(i){return i.cls==='melted'"
            "&& !i.archived})[0]||{}).id")
        pname = tab.eval_js(
            "(S.data.items.filter(function(i){return i.id===%d})[0]||{}).name"
            % pile)
        # Matched on the ROW, not on the name: two parcels assayed the same are
        # «آبشده ۹۹۵» and «آبشده ۹۹۵ (۲)», and a substring test on the first
        # keeps finding the second long after the first has gone.
        onshelf = ("document.querySelectorAll('#app [data-act=item-edit]"
                   "[data-id=\"%d\"]').length" % pile)
        check("آبشده‌ای روی قفسه هست", tab.eval_js(onshelf) == 1,
              (pname, tab.eval_js(onshelf)))
        tab.eval_js(
            "(function(){var p=S.data.items.filter(function(i){"
            "return i.id===%d})[0];"
            "return api('txn',{kind:'gold_out',trade:'melted',"
            "customer_id:S.data.customers[0].id,item_id:p.id,weight:p.weight,"
            "purity:p.purity,day:S.data.today}).then(function(){render()})})()"
            % pile, await_promise=True)
        tab.drain_events(1.4)
        check("کلش که خارج شد، صفر می‌شود اما تا بایگانی نشود از موجودی نمی‌رود",
              tab.eval_js(onshelf) == 1 and tab.eval_js(
                  "(S.data.items.filter(function(i){return i.id===%d})[0]"
                  "||{}).weight" % pile) == 0,
              (pname, tab.eval_js(onshelf)))

        # بیلان: the bubble is stated as something the shop OWNS.
        tab.eval_js("S.view='bal';render()")
        tab.drain_events(0.8)
        bal = tab.eval_js("document.getElementById('app').textContent")
        check("بیلان می‌گوید حباب سکه جزو دارایی توست",
              "حباب" in (bal or "") and "جزو دارایی توست" in (bal or ""),
              (bal or "")[:200])

        # A real investment contract. It pays a fixed gram so the browser can
        # walk the in-kind settlement path as well as the contract screen.
        tab.eval_js(
            "api('customer',{name:'علی سرمایه‌گذار',open_gold:-100})"
            ".then(function(j){return api('investment',{customer_id:j.id,"
            "principal_unit:'gold',principal_qty:50,profit_mode:'fixed',"
            "profit_value:1,profit_unit:'gold',next_due_day:S.data.today});})",
            await_promise=True)
        tab.eval_js("S.view='invest';render()")
        tab.drain_events(0.6)
        check("قرارداد سرمایه‌گذاری روی صفحه می‌نشیند",
              "علی سرمایه‌گذار" in tab.eval_js(
                  "document.getElementById('app').textContent"))
        check("سررسید امروز صریح نشان داده می‌شود",
              "امروز سررسید است" in tab.eval_js(
                  "document.getElementById('app').textContent"))
        tab.eval_js("document.querySelector('[data-act=investment-open]').click()")
        tab.drain_events(0.5)
        check("کارت قرارداد اصل و سود ماهانه را جدا نشان می‌دهد",
              "اصل قراردادی" in tab.eval_js("document.getElementById('sheetbody').textContent")
              and "سود هر ماه" in tab.eval_js("document.getElementById('sheetbody').textContent"))
        tab.eval_js("document.querySelector('[data-act=investment-settle]').click()")
        tab.drain_events(0.5)
        check("تسویه، ثبت در حساب یا معادل پولی را انتخاب می‌کند",
              "ثبت در حساب دارایی مشتری" in tab.eval_js(
                  "document.getElementById('sheetbody').textContent")
              and "پرداخت معادل پولی" in tab.eval_js(
                  "document.getElementById('sheetbody').textContent"))
        tab.eval_js("document.querySelector('[data-act=investment-settle-save]').click()")
        tab.drain_events(1.2)
        check("یک گرم سود به حساب طلایی مشتری اضافه شد",
              tab.eval_js("S.data.customers.find(function(c){return c.name==='علی سرمایه‌گذار';}).gold")
              == -101)
        check("و همان سود در ستون هزینه ثبت شد",
              tab.eval_js("S.data.cats.some(function(c){return c.name==='سود سپرده پرداختی'&&c.month>0;})"))

        # ── علامت مثبت و منفی، سمت چپِ عدد ───────────────────────────────
        # Mohsen: «اول عدد هست بعد در کنارش در سمت راست علامت مثبت و منفی».
        # Nothing was ever BUILT that way — every one of these strings is
        # written sign-first — so a test on the string proves nothing at all.
        # It is bidi: a bare «−» beside a Persian numeral in an RTL paragraph
        # resolves right-to-left and is laid out after the digits. The only
        # honest assertion is the GEOMETRY, so this reads each character's
        # real x and rebuilds what the eye sees.
        tab.eval_js("closeSheet();S.view='home';render()")
        tab.drain_events(0.8)
        tab.eval_js(r"""
          window.visualOrder = function(el){
            var out = [], w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), n;
            while((n = w.nextNode())){
              var t = n.nodeValue;
              for(var i=0;i<t.length;i++){
                if(/[\u2066-\u2069\u200e\u200f]/.test(t[i])) continue;
                var r = document.createRange(); r.setStart(n,i); r.setEnd(n,i+1);
                var b = r.getBoundingClientRect();
                if(!b.width && !b.height) continue;
                out.push([t[i], b.left]);
              }
            }
            out.sort(function(a,b){ return a[1]-b[1]; });
            return out.map(function(x){ return x[0]; }).join('');
          };
          window.signedNums = function(){
            var els = document.querySelectorAll('#app .num'), res = [];
            for(var i=0;i<els.length;i++){
              var t = els[i].textContent;
              if(t.indexOf('\u2212')<0 && t.indexOf('+')<0) continue;
              res.push(visualOrder(els[i]));
            }
            return res;
          };
        """)
        seen = json.loads(tab.eval_js("JSON.stringify(signedNums())"))
        check("روی خانه، عددِ علامت‌دار هست که سنجیده شود", len(seen) >= 4, seen)
        # In the visual left-to-right string, a sign must be immediately
        # followed by a digit — that IS «سمت چپِ عدد». Before the fix these
        # read «۱۸۰−».
        bad = [t for t in seen if not re.search(r"[+\u2212][\u06f0-\u06f9]", t)]
        check("علامت همیشه چسبیده به سمت چپِ عدد است", not bad, bad[:4])
        check("و هیچ عددی علامتش را سمت راست جا نگذاشته",
              not [t for t in seen if re.search(r"[\u06f0-\u06f9][+\u2212]", t)],
              [t for t in seen if re.search(r"[\u06f0-\u06f9][+\u2212]", t)][:4])
        # «در بخش آخرین کارها کنار اعداد ریال یا تومان رو قید کن».
        rows = tab.eval_js(
            "(function(){var c=[].filter.call(document.querySelectorAll('.card'),"
            "function(x){return x.textContent.indexOf('آخرین کارها')===0;})[0];"
            "return c ? c.textContent : '';})()")
        check("«آخرین کارها» واحد پول را کنار عددها می‌نویسد",
              rows.count("ریال") >= 3, rows[:200])

        # ── مطالبات ──────────────────────────────────────────────────────
        # «وارد بخش مطالبات بشم و انتخاب کنم چه جنسی را می‌خوام ببینم… مثلاً
        # سکه‌های تمام ۸۶ رو که می‌زنم بگه کیا بدهکار یا طلبکارن».
        tab.eval_js("S.view='ana';render()")
        tab.drain_events(0.9)
        check("«مطالبات» بالای تحلیل است",
              tab.eval_js("!!document.getElementById('clmseg')"))
        units = json.loads(tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'#clmseg button'),function(b){return b.textContent;}))"))
        joined = " ".join(units)
        for want in ("پول", "وزن طلا", "نقره", "دلار"):
            check("و «%s» بین جنس‌هایش هست" % want, want in joined, units)
        check("و هر سکهٔ موجودی هم یک دکمه دارد",
              all(any(i["name"] in u for u in units) for i in json.loads(
                  tab.eval_js("JSON.stringify(S.data.items.filter("
                              "function(i){return i.cls==='coin'&&!i.archived;}))"))),
              units)
        # The people, for the thing that was picked — and the thing picked has
        # to actually change them.
        first = tab.eval_js(
            "document.getElementById('clmbody').textContent.slice(0,80)")
        coin = tab.eval_js(
            "(function(){var b=[].filter.call(document.querySelectorAll("
            "'#clmseg button'),function(x){return x.textContent.indexOf("
            "'ربع ۸۶')>=0;})[0]; if(b) b.click(); return b?b.textContent:'';})()")
        tab.drain_events(0.5)
        check("زدنِ «ربع ۸۶» فهرست را عوض می‌کند", coin and tab.eval_js(
            "document.getElementById('clmbody').textContent.slice(0,80)") != first,
              coin)
        body = tab.eval_js("document.getElementById('clmbody').textContent")
        # Either side, or neither — what matters is that it answers in the
        # two words a shopkeeper uses, per person, for the thing picked.
        check("و همان‌جا می‌گوید کی بدهکار است و کی طلبکار",
              "بدهکار" in body or "طلبکار" in body
              or "نه کسی به تو بدهکار" in body, body[:160])
        check("و صفحه به بالای تحلیل پرت نمی‌شود (فقط لیست بازسازی می‌شود)",
              tab.eval_js("!!document.getElementById('clmseg')"))
        check("از هر ردیفش می‌شود رفت توی کارت مشتری",
              tab.eval_js("!!document.querySelector('#clmbody [data-act=open-cust]')")
              or "نه کسی" in body)

        # ── کالا ─────────────────────────────────────────────────────────
        # «دیگه نپرس کالا دقیقاً چیست… قیمتاشون هر روز عوض میشه».
        tab.eval_js("closeSheet();S.view='stock';render()")
        tab.drain_events(0.8)
        tab.eval_js("itemSheet(null,'stone')")
        tab.drain_events(0.6)
        form = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("فرم کالا دیگر نمی‌پرسد «دقیقاً چیست»",
              "دقیقاً چیست" not in form, form[:200])
        check("و وزن و عیار و اجرت هم از کالا نمی‌پرسد",
              not tab.eval_js("!!document.getElementById('it_w')")
              and not tab.eval_js("!!document.getElementById('it_p')"))
        check("ولی قیمت روز را می‌پرسد",
              tab.eval_js("!!document.getElementById('it_up')")
              and "قیمت امروز" in form)
        tab.eval_js("document.getElementById('it_name').value='گوشی سامسونگ';"
                    "document.getElementById('it_c').value='3';"
                    "document.getElementById('it_up').value='40000000';"
                    "document.querySelector('[data-act=save-item]').click()")
        tab.drain_events(1.6)
        goods = json.loads(tab.eval_js(
            "JSON.stringify(S.data.items.filter(function(i){"
            "return i.name==='گوشی سامسونگ';})[0]||null)"))
        check("کالا روی قفسه نشست", goods and goods["cls"] == "stone", goods)
        check("و بدون واحدِ قیمت‌گذاری ذخیره شد", goods and goods["unit"] == "",
              goods)
        check("و ارزشش تعداد × قیمت است", goods and abs(
            goods["value"] - 120000000) < 1, goods)
        # The price, from the shelf, in one tap.
        tab.eval_js("(function(){var b=document.querySelector("
                    "'[data-act=goods-price]'); if(b) b.click();})()")
        tab.drain_events(0.7)
        check("از خود قفسه، «قیمت امروز» یک ضربه است",
              "قیمت امروز" in tab.eval_js(
                  "document.getElementById('sheetbody').textContent"))
        tab.eval_js("document.getElementById('it_up').value='45000000';"
                    "document.querySelector('[data-act=save-item]').click()")
        tab.drain_events(1.6)
        check("قیمت تازه نشست و بقیهٔ ردیف را پاک نکرد",
              tab.eval_js("(function(){var i=S.data.items.filter(function(x){"
                          "return x.name==='گوشی سامسونگ';})[0];"
                          "return i && i.count===3 && i.unit_price===45000000;})()"),
              tab.eval_js("JSON.stringify(S.data.items.filter(function(x){"
                          "return x.name==='گوشی سامسونگ';})[0])"))

        # ── فرم مشتری: فقط پول و وزن ─────────────────────────────────────
        tab.eval_js("closeSheet();S.view='cust';render();custSheet({})")
        tab.drain_events(0.7)
        form = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("فرم مشتری دیگر طلب و بدهیِ جنس نمی‌پرسد",
              not tab.eval_js("!!document.getElementById('cu_pu')")
              and not tab.eval_js("!!document.getElementById('cu_pc')"), form[:300])
        check("ولی پول و وزن سرِ جایشان هستند",
              tab.eval_js("!!document.getElementById('cu_om')")
              and tab.eval_js("!!document.getElementById('cu_og')"))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.4)

        # ── تم شب و روز ──────────────────────────────────────────────────
        # The same switch the comments app has, and the same demand Mohsen
        # made of it: «مطمئن شو که هیچ چیزی در تم روز به مشکل نخوره — همه
        # متن‌ها واضح دیده بشن». So the day theme is not eyeballed, it is
        # measured, on every tab and on every floating surface.
        tab.eval_js("closeSheet();gsClose();S.view='home';render()")
        tab.drain_events(0.8)
        check("سوییچ تم روی نوار بالاست",
              tab.eval_js("!!document.querySelector("
                          "'.topbar .theme-icon-button[data-act=theme]')"))
        check("و شب، پیش‌فرض است",
              tab.eval_js("themeNow()") == "dark"
              and not tab.eval_js("document.documentElement.classList"
                                  ".contains('theme-light')"))
        check("در حالت شب، دکمه خورشید را نشان می‌دهد (یعنی «برو به روز»)",
              tab.eval_js("document.querySelector('.theme-icon-button')"
                          ".classList.contains('is-dark')"))
        tab.eval_js("document.querySelector('.topbar .theme-icon-button').click()")
        tab.drain_events(0.9)
        check("یک ضربه، روز را روشن می‌کند",
              tab.eval_js("document.documentElement.classList"
                          ".contains('theme-light')")
              and tab.eval_js("themeNow()") == "light")
        check("و دکمه ماه را نشان می‌دهد",
              not tab.eval_js("document.querySelector('.theme-icon-button')"
                              ".classList.contains('is-dark')"))
        check("و رنگ نوار وضعیت گوشی هم با تم عوض می‌شود",
              tab.eval_js("document.getElementById('themecolor')"
                          ".getAttribute('content')") == "#eef4ff",
              tab.eval_js("document.getElementById('themecolor')"
                          ".getAttribute('content')"))
        check("پس‌زمینه واقعاً روشن شد، نه فقط یک کلاس",
              tab.eval_js("(function(){var c=getComputedStyle("
                          "document.getElementById('stage')).backgroundColor"
                          ".match(/\\d+/g);"
                          "return (+c[0]+ +c[1]+ +c[2])/3 > 180})()"),
              tab.eval_js("getComputedStyle(document.getElementById('stage'))"
                          ".backgroundColor"))
        # …and it lives in exactly ONE place. «چون در قسمت خانه یک دکمهٔ مجزا
        # دارد، پس بهتره که از تنظیمات حذف بشه» — a switch with two homes is
        # a switch nobody knows where to look for, and the copy that used to
        # sit in تنظیمات is gone.
        tab.eval_js("closeSheet();S.view='home';render();settingsSheet()")
        tab.drain_events(1.6)
        check("تنظیمات دیگر نسخهٔ دومِ «تم شب و روز» را ندارد",
              "تم شب و روز" not in (tab.eval_js(
                  "document.getElementById('sheetbody').textContent") or ""))
        check("در کل صفحه فقط یک کلید تم هست",
              tab.eval_js("document.querySelectorAll("
                          "'.theme-icon-button').length") == 1)
        tab.eval_js("closeSheet()")
        tab.drain_events(0.5)

        tab.eval_js(CONTRAST_JS)
        worst = []
        for view in ("home", "cust", "bank", "flow", "invest", "stock", "bal", "ana",
                     "tools"):
            tab.eval_js("S.view='%s';S.cust=null;render()" % view)
            tab.drain_events(0.55)
            bad = tab.eval_js("contrastAudit(4.5)") or []
            check("تم روز: تب «%s» همهٔ متن‌هایش خوانا است" % view,
                  not bad, bad[:4])
            worst += bad
        # The floating surfaces are where a bolted-on theme really shows: a
        # card, a popover and a toast each carry their own background.
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        tab.drain_events(1.0)
        bad = tab.eval_js("contrastAudit(4.5)") or []
        check("تم روز: فرم ثبت هم خوانا است", not bad, bad[:4])
        tab.eval_js("document.getElementById('t_cust')"
                    ".parentNode.querySelector('.gs-trigger').click()")
        tab.drain_events(0.8)
        bad = tab.eval_js("contrastAudit(4.5)") or []
        check("تم روز: لیست جستجو هم خوانا است", not bad, bad[:4])
        # The one that was genuinely broken: a toast is a dark slab in both
        # themes, and it used to inherit the PAGE's ink — so in day mode it
        # said «حواله ثبت شد» in near-black on dark brown.
        tab.eval_js("gsClose();closeSheet();toast('حواله ثبت شد')")
        tab.drain_events(0.8)
        bad = tab.eval_js("contrastAudit(4.5)") or []
        check("تم روز: پیام‌های شناور هم خوانا هستند", not bad, bad[:4])
        tab.eval_js("toast('بیشتر از موجودی است', true)")
        tab.drain_events(0.8)
        bad = tab.eval_js("contrastAudit(4.5)") or []
        check("تم روز: پیام خطا هم خوانا است", not bad, bad[:4])

        # The theme survives a reload, and lands BEFORE the first paint —
        # otherwise every launch starts with a black flash.
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.6)
        check("تم انتخاب‌شده بعد از باز و بسته کردن اپ هم می‌ماند",
              tab.eval_js("document.documentElement.classList"
                          ".contains('theme-light')"))
        check("و قبل از اجرای اسکریپت اصلی اعمال شده، نه بعدش",
              tab.eval_js("(function(){var s=document.scripts;"
                          "return s[0].textContent.indexOf('goldTheme')>=0})()"))
        tab.eval_js("document.querySelector('.topbar .theme-icon-button').click()")
        tab.drain_events(0.9)
        check("و برگشت به شب هم یک ضربه است",
              tab.eval_js("themeNow()") == "dark"
              and not tab.eval_js("document.documentElement.classList"
                                  ".contains('theme-light')"))
        # Night is the app's original look and must not have quietly changed
        # while the day theme was being built.
        tab.eval_js(CONTRAST_JS)
        for view in ("home", "cust", "invest", "stock", "bal", "tools"):
            tab.eval_js("S.view='%s';S.cust=null;render()" % view)
            tab.drain_events(0.55)
            bad = tab.eval_js("contrastAudit(4.0)") or []
            check("تم شب: تب «%s» هم خوانا مانده است" % view, not bad, bad[:4])

        # ── چهار آپشن خانه ───────────────────────────────────────────────
        # Mohsen: «در صفحه ی خانه … چندین آپشن بذار. مثل تنظیمات، تم شب و روز،
        # جلوه های صوتی و علامت چشم» — and, in the same breath, «تو هر بخش که
        # میپریم، دکمه ی تم شب و روز هم با ما هست … بهتره هر چهار تا آپشن در
        # خانه فقط وجود داشته باشند». Both halves are asserted here: the four
        # exist, and they exist NOWHERE else.
        tab.eval_js("closeSheet();S.view='home';S.cust=null;render()")
        tab.drain_events(0.7)
        # Six: the notification centre joined them, and «ارسال تیکت» after it.
        # The count is asserted as a SET rather than a number so that adding a
        # seventh is a deliberate edit here, not a silent one — and so this
        # says which control went missing rather than «expected 6, got 5».
        TOP = ["theme", "notif-sheet", "fx-sheet", "privacy", "ticket-sheet",
               "settings-sheet"]
        for act in TOP:
            check("خانه آپشن «%s» را دارد" % act,
                  tab.eval_js("!!document.querySelector("
                              "'#topctl [data-act=\"%s\"]')" % act))
        acts = json.loads(tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'#topctl button'),function(n){return n.getAttribute('data-act');}))"))
        check("و همین‌ها هستند و بس", acts == TOP, acts)
        widths = json.loads(tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'#topctl button'),function(n){"
            "return n.getBoundingClientRect().width;}))"))
        check("و هر پنج‌تا واقعاً دیده می‌شوند",
              len(widths) == len(TOP) and all(w > 20 for w in widths)
              and not tab.eval_js("document.getElementById('topctl').hidden"),
              widths)
        for view in ("cust", "stock", "melt", "bal", "tools"):
            tab.eval_js("S.view='%s';render()" % view)
            tab.drain_events(0.4)
            check("تب «%s» آپشن‌ها را با خودش نمی‌برد" % view,
                  tab.eval_js("document.getElementById('topctl').hidden")
                  and tab.eval_js("document.getElementById('topctl')"
                                  ".getBoundingClientRect().height") == 0)

        # ── هیچ بخش تکراری ───────────────────────────────────────────────
        tab.eval_js("S.view='tools';render()")
        tab.drain_events(0.6)
        tools_text = tab.eval_js("document.getElementById('app').textContent")
        for gone in ("تم شب و روز", "صدا و حس", "اسم مغازه", "حساب کاربری"):
            check("ابزار دیگر «%s» را تکرار نمی‌کند" % gone,
                  gone not in tools_text)
        check("ولی ماشین‌حساب‌ها سر جایشان هستند",
              "ماشین‌حساب فاکتور" in tools_text
              and "تبدیل عیار" in tools_text and "حباب سکه" in tools_text)
        tab.eval_js("S.view='home';render();settingsSheet()")
        tab.drain_events(1.6)
        sheet_text = tab.eval_js(
            "document.getElementById('sheetbody').textContent")
        for here in ("اسم مغازه", "حساب کاربری", "دفتر چک"):
            check("و «%s» در شیت تنظیمات هست" % here, here in sheet_text)
        # …and the day/night switch is NOT one of them: it belongs to the
        # header row on خانه, and only there.
        check("و «تم شب و روز» آنجا تکرار نشده",
              "تم شب و روز" not in sheet_text)
        tab.eval_js("closeSheet();fxSheet()")
        tab.drain_events(0.9)
        check("شیت جلوه‌ها هر سه کلید صدا و لرزش و حرکت را دارد",
              all(tab.eval_js("!!document.querySelector("
                              "'#fxbody [data-act=\"%s\"]')" % a)
                  for a in ("fx-sound", "fx-haptics", "fx-motion")))
        # A switch inside a presented card has to answer IN the card.
        before = tab.eval_js("localStorage.getItem('goldFxSound')")
        tab.eval_js("document.querySelector('#fxbody [data-act=\"fx-sound\"]')"
                    ".click()")
        tab.drain_events(0.6)
        check("و زدنشان همان‌جا جواب می‌دهد، بدون بسته شدن کارت",
              tab.eval_js("localStorage.getItem('goldFxSound')") != before
              and tab.eval_js("document.getElementById('sheet')"
                              ".classList.contains('open')"))
        tab.eval_js("document.querySelector('#fxbody [data-act=\"fx-sound\"]')"
                    ".click();closeSheet()")
        tab.drain_events(0.6)

        # ── علامت چشم ────────────────────────────────────────────────────
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.6)
        # One card, two sides: the money figure is whatever the hero is showing
        # while the پول tab is active, and the gold one needs the tab pressed.
        # `wait_for` rather than a fixed sleep — a tab switch re-renders and
        # this box has one core.
        HERO = "document.querySelector('.balance-hero .bh-value').textContent"
        DETAIL = ("[].map.call(document.querySelectorAll("
                  "'.balance-details .bd-value'),function(n){"
                  "return n.textContent;}).join('|')")

        def wait_for(js, secs=6.0, want=True):
            """Poll a JS predicate; returns whether it came true in time."""
            deadline = time.time() + secs
            while time.time() < deadline:
                if bool(tab.eval_js(js)) == want:
                    return True
                tab.drain_events(0.12)
            return False

        shown = tab.eval_js(HERO)
        shown_detail = tab.eval_js(DETAIL)
        tab.eval_js("document.getElementById('privBtn').click()")
        wait_for("document.querySelector('.balance-hero .bh-value')"
                 ".textContent.indexOf('•') >= 0")
        masked = tab.eval_js(HERO)
        check("چشم، ترازوی پول را می‌پوشاند",
              "•" in masked and masked != shown, (shown, masked))
        # The hero is the headline; the four rows under it are the same money
        # said again, and masking one without the other hides nothing.
        check("و ریز اقلامِ زیرش را هم",
              "•" in (tab.eval_js(DETAIL) or "")
              and tab.eval_js(DETAIL) != shown_detail,
              (shown_detail, tab.eval_js(DETAIL)))
        tab.eval_js("document.querySelector('.balance-tab.gold').click()")
        wait_for("document.querySelector('.balance-tab.gold')"
                 ".classList.contains('active')")
        check("و طرف طلا را هم", "•" in (tab.eval_js(HERO) or ""),
              tab.eval_js(HERO))
        tab.eval_js("document.querySelector('.balance-tab.money').click()")
        wait_for("document.querySelector('.balance-tab.money')"
                 ".classList.contains('active')")
        # A count is not an amount: masking gr() would blank «۳۰ روز» too.
        check("ولی شمارش‌ها هنوز عددند",
              tab.eval_js("gr(30)") == "۳۰")
        # The eye is a drawn icon in the button kit, not an emoji, so what it
        # SAYS is the crossed-out eye plus the label that goes with it.
        check("و دکمه خودش می‌گوید که روشن است",
              tab.eval_js("document.getElementById('privBtn')"
                          ".classList.contains('on')")
              and tab.eval_js("!!document.querySelector('#privBtn svg')")
              and tab.eval_js("document.getElementById('privBtn')"
                              ".getAttribute('title')") == "نمایش عددها")
        tab.eval_js("document.getElementById('privBtn').click()")
        wait_for("document.querySelector('.balance-hero .bh-value')"
                 ".textContent.indexOf('•') >= 0", want=False)
        check("و یک ضربهٔ دیگر برشان می‌گرداند",
              tab.eval_js(HERO) == shown
              and tab.eval_js(DETAIL) == shown_detail,
              (tab.eval_js(HERO), shown))

        # ── منوی انتخاب‌شده، واضح ────────────────────────────────────────
        # «منوی انتخاب شده … واضح تر و مشخص تر باشه. مثلا میتونی اون رو رنگی
        # کنی.» The capsule is a filled accent now, not a 14%-alpha hint.
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.8)
        pill = tab.eval_js(
            "getComputedStyle(document.getElementById('navpill'))"
            ".backgroundImage")
        check("کپسول تب فعال، رنگِ واقعی دارد نه یک سایهٔ کم‌رنگ",
              "gradient" in (pill or "")
              and tab.eval_js("(function(){var m=getComputedStyle("
                              "document.getElementById('navpill')).backgroundImage"
                              ".match(/rgba?\\([^)]*\\)/g)||[];"
                              "return m.some(function(c){var a=c.split(',')[3];"
                              "return !a || parseFloat(a)>0.3})})()"),
              pill)

        # ── کارت «عیار پرو» ──────────────────────────────────────────────
        tab.eval_js("proSheet()")
        tab.drain_events(1.2)
        pro_html = tab.eval_js("document.querySelector('.pro').textContent")
        check("صفحهٔ فروش «عیار پرو» نام دارد", "عیار پرو" in pro_html)
        check("صفحه تمام عرض نمایشگر است",
              tab.eval_js("Math.abs(document.getElementById('sheetpanel').getBoundingClientRect().width-innerWidth)<2"))
        tab.eval_js("closeSheet&&closeSheet()")
        tab.drain_events(0.6)

        errs = list(tab.exceptions) + [t for (kind, t) in tab.console_messages
                                       if kind == "error"]
        errs = [e for e in errs if "favicon" not in str(e).lower()]
        check("هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])


if __name__ == "__main__":
    main()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("   ✗ " + f)
    print("═" * 62)
    sys.exit(1 if FAIL else 0)
