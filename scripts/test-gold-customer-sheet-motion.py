#!/usr/bin/env python3
"""«مشتریان»: پنجره همان لحظه باز شود، و کشیدن به پایین سبک بماند.

Two complaints, one card.

 1. «باز شدن پنجره‌ها حس تأخیر و لگ دارد چون تا آماده‌شدن محتوای واقعی،
    بازخورد بصری فوری وجود ندارد.»  Both customer paths were built eagerly:
    `custSheet` assembled the whole form — every سکه and ارز as options, both
    بدهکار/طلبکار switches, then `setSheetContent`'s format and picker passes —
    BEFORE the sheet was handed to the browser, and `openCustomer` did the same
    with the card, or, for a customer who was not in the cached list, opened
    nothing at all until the statement came back.  Measured at 6× throttle:
    147ms, 89ms and 126ms of a tap that lit nothing.

 2. «کشیدن به پایین روی اندروید لگ و تأخیر و حس هنگ‌کردن ایجاد می‌کند.»  The
    gesture read `s.pn.offsetHeight` back one line after writing the panel's
    transform — a forced synchronous layout on every move — and wrote a
    `scale()` to `#stage`/`#navlayer` while neither was promoted, which
    re-rasters the whole page every frame.  Nothing was coalesced, so a finger
    reporting at 240Hz paid for frames nobody was shown.

    MEASURED on this box at 6× throttle, 40 frames of one drag:
        before  frame median 70.9ms   RecalcStyleCount 76   Script 69.1ms
        after   frame median 17.5ms   RecalcStyleCount 39   Script 42.1ms
    The gesture is kept because it can be made smooth, not out of affection:
    at 17.5ms under a 6× throttle it is a compositor animation with no layout
    read in it.  This test is what keeps it that way.

Run: python3 scripts/test-gold-customer-sheet-motion.py
"""
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab           # noqa: E402

PAGE = pathlib.Path("/opt/mohsen-app/public/gold.html")
THROTTLE = 6
# Generous on purpose: this box has one core and normally sits at a load
# average around four, so any single sample can be several times the real
# cost.  What is actually being asserted is that NOTHING heavy runs before the
# card is handed over — the synchronous-skeleton check below is the real
# contract, and this only catches a form that went back to being built eagerly.
SYNC_CEILING_MS = 600
READY_CEILING_MS = 3500
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


# ── the source contract ──────────────────────────────────────────────────
def source_checks():
    src = PAGE.read_text()

    # Both customer paths must reach a skeleton before they reach a build.
    head = re.search(r"function custSheet\([^)]*\)\s*\{[\s\S]{0,2000}?"
                     r"(openDeferredSheet|openSheet|setSheetContent)", src)
    check("«مشتری جدید» از مسیر تعویقی باز می‌شود",
          bool(head) and head.group(1) == "openDeferredSheet",
          head.group(1) if head else "یافت نشد")
    head = re.search(r"function openCustomer\([^)]*\)\s*\{[\s\S]{0,3000}?"
                     r"openSheet\(([A-Za-z]+)", src)
    check("«پنجره مشتری» اول اسکلت را باز می‌کند",
          bool(head) and head.group(1) == "custSkeleton",
          head.group(1) if head else "یافت نشد")
    check("اسکلت مشتری از همان واژگان اسکلت سیستم است",
          "function custSkeleton(" in src
          and 'class="sheet-skeleton" aria-busy="true"' in
              src[src.index("function custSkeleton("):
                  src.index("function custSkeleton(") + 1200])

    # The drag: no layout read per frame, and the promotion lives in CSS.
    drag = src[src.index("/* ── what the frame needs, measured ONCE"):]
    drag = drag[:drag.index("document.addEventListener('pointerup', release")]
    move = drag[drag.index("document.addEventListener('pointermove'"):]
    check("هنگام حرکت، ارتفاع پنجره دوباره خوانده نمی‌شود",
          "offsetHeight" not in move, "offsetHeight در pointermove")
    check("ارتفاع پنجره فقط یک بار، هنگام گرفتن، اندازه می‌شود",
          "st.h = Math.max(1, s.pn.offsetHeight);" in drag)
    check("نوشتن روی DOM با rAF یک‌بار در هر فریم جمع می‌شود",
          "if(!raf) raf = requestAnimationFrame(paint);" in move)
    check("رها کردن، فریم معلق را لغو می‌کند",
          "if(raf){ cancelAnimationFrame(raf); raf = 0; }" in src)
    check("تصمیمِ رها کردن، ارتفاع را از DOM نمی‌خواند",
          "y > s.pn.offsetHeight * 0.26" not in src and "y > h * 0.26" in src)
    check("ارتقای لایه‌ها در CSS است نه inline",
          "body.sheet-drag #stage,body.sheet-drag #navlayer{" in src
          and "transition:none;will-change:transform}" in src
          and "el.style.willChange" not in src)
    check("بستن پنجره کلاس کشیدن را هم برمی‌دارد",
          "s.el.classList.remove('shown','drag');" in src
          and "document.body.classList.remove('sheet-drag');" in src)


# ── skeleton: both customer paths ────────────────────────────────────────
MEASURE_OPEN = """
(async function(){
  var wait=function(ms){return new Promise(function(r){setTimeout(r,ms);});};
  async function closeBefore(){
    closeSheet(false,true);
    while(SH.closing || SHPOP) await wait(50);
    await wait(200);
  }
  async function measure(name, invoke, ready){
    await closeBefore();
    var t0=performance.now();
    invoke();
    var sync=performance.now()-t0;
    // What frame 0 actually contains: a skeleton, and NOT the real thing.
    var skeleton=!!document.querySelector('#sheetbody .sheet-skeleton[aria-busy=true]');
    var realYet=!!document.querySelector(ready);
    var open=document.getElementById('sheet').classList.contains('open');
    var until=performance.now()+8000;
    while(!document.querySelector(ready)){
      if(performance.now()>until) throw new Error(name+' hydration timeout');
      await wait(25);
    }
    return {name:name, sync:sync, ready:performance.now()-t0, open:open,
            skeleton:skeleton, realYet:realYet,
            after:!!document.querySelector('#sheetbody .sheet-skeleton')};
  }
  var c=S.data.customers[0];
  var out=[];
  out.push(await measure('مشتری جدید', function(){custSheet();}, '#cu_name'));
  out.push(await measure('ویرایش مشتری', function(){custSheet(c);}, '#cu_id'));
  out.push(await measure('پنجره مشتری', function(){openCustomer(c.id);},
                         '#custrows'));
  return {forms:out, name:c.name};
})()
"""

# A customer who is NOT in `S.data.customers` used to open NOTHING at all until
# the statement landed — the dead tap this whole change is about.
MEASURE_UNCACHED = """
(async function(){
  var wait=function(ms){return new Promise(function(r){setTimeout(r,ms);});};
  closeSheet(false,true);
  while(SH.closing || SHPOP) await wait(50);
  await wait(200);
  var c=S.data.customers[0], keep=S.data.customers;
  S.data.customers = keep.filter(function(x){ return x.id!==c.id; });
  var t0=performance.now();
  openCustomer(c.id);
  var sync=performance.now()-t0;
  var open=document.getElementById('sheet').classList.contains('open');
  var skeleton=!!document.querySelector('#sheetbody .sheet-skeleton[aria-busy=true]');
  var until=performance.now()+8000;
  while(!document.querySelector('#custrows')){
    if(performance.now()>until){ S.data.customers=keep;
      throw new Error('uncached hydration timeout'); }
    await wait(25);
  }
  var text=document.getElementById('sheetbody').textContent;
  S.data.customers = keep;
  return {sync:sync, open:open, skeleton:skeleton, ready:performance.now()-t0,
          named:text.indexOf(c.name)>=0,
          after:!!document.querySelector('#sheetbody .sheet-skeleton')};
})()
"""

# The form still has to BE a form: values in, switch flipped, values back out.
FORM_INTEGRITY = """
(async function(){
  var wait=function(ms){return new Promise(function(r){setTimeout(r,ms);});};
  closeSheet(false,true);
  while(SH.closing || SHPOP) await wait(50);
  await wait(200);
  var c=S.data.customers[0];
  custSheet(c);
  var until=performance.now()+8000;
  while(!document.getElementById('cu_id')){
    if(performance.now()>until) throw new Error('edit form timeout');
    await wait(25);
  }
  var id=document.getElementById('cu_id').value;
  var nm=document.getElementById('cu_name').value;
  var kinds=document.getElementById('cu_kind').options.length;
  // The searchable picker must have been built over the selects — that is one
  // of the two passes `setSheetContent` does and the reason the build is
  // deferred rather than skipped.
  var wrapped=!!document.querySelector('#sheetbody .gs-wrap');
  // …and the بدهکار/طلبکار switch still answers.
  var side=document.querySelector('[data-act=cu-side][data-k=cu_om][data-v="-1"]');
  side.click();
  await wait(60);
  var flipped=side.classList.contains('on') && CUSIDE.cu_om===-1;
  return {id:id, nm:nm, kinds:kinds, wrapped:wrapped, flipped:flipped,
          wantId:String(c.id), wantName:c.name,
          wantKinds:S.data.customer_kinds.length};
})()
"""


# ── the gesture ──────────────────────────────────────────────────────────
# Everything below drives real PointerEvents at #sheetgrip and the sheet body.
DRAG_JS = """
window.__drag = (function(){
  var ID = 1;
  function ev(type, target, x, y){
    target.dispatchEvent(new PointerEvent(type, {bubbles:true, cancelable:true,
      composed:true, clientX:x, clientY:y, pointerId:ID, pointerType:'touch',
      isPrimary:true}));
  }
  function frame(){ return new Promise(function(r){requestAnimationFrame(r);}); }
  function wait(ms){ return new Promise(function(r){setTimeout(r,ms);}); }
  function at(sel){
    var r=document.querySelector(sel).getBoundingClientRect();
    return {x:r.left+r.width/2, y:r.top+r.height/2};
  }
  return {ev:ev, frame:frame, wait:wait, at:at,
          down:function(sel,dy){ var p=at(sel);
            ev('pointerdown', document.querySelector(sel), p.x, p.y+(dy||0));
            return p; },
          move:function(x,y){ ev('pointermove', document, x, y); },
          up:function(x,y){ ev('pointerup', document, x, y); }};
})();
"""

# Many events between two frames must produce exactly ONE write.
COALESCE = """
(async function(){
  var D=window.__drag;
  closeSheet(false,true);
  while(SH.closing || SHPOP) await D.wait(50);
  await D.wait(200);
  openCustomer(S.data.customers[0].id);
  var until=performance.now()+8000;
  while(!document.getElementById('custrows')){
    if(performance.now()>until) throw new Error('card timeout');
    await D.wait(25);
  }
  await D.wait(700);
  var pn=document.getElementById('sheetpanel');
  var stage=document.getElementById('stage');
  var p=D.down('#sheetgrip');
  // Count how many times the panel's transform is actually assigned.
  var writes=0, raw=pn.style.transform, desc=null;
  var origSet=CSSStyleDeclaration.prototype.setProperty;
  var seen=[];
  var obs=new MutationObserver(function(recs){ writes+=recs.length; });
  obs.observe(pn, {attributes:true, attributeFilter:['style']});
  // Twelve moves, all inside one frame.
  for(var i=1;i<=12;i++) D.move(p.x, p.y+i*6);
  var writesBeforeFrame=writes;
  await D.frame(); await D.frame();
  var writesAfterFrame=writes;
  var during={
    dragClass: document.body.classList.contains('sheet-drag'),
    sheetDrag: document.getElementById('sheet').classList.contains('drag'),
    willChange: getComputedStyle(stage).willChange,
    transition: getComputedStyle(stage).transitionDuration,
    stageTf: stage.style.transform,
    panelTf: pn.style.transform
  };
  obs.disconnect();
  D.up(p.x, p.y+12*6);
  await D.wait(400);
  var after={
    open: document.getElementById('sheet').classList.contains('open'),
    dragClass: document.body.classList.contains('sheet-drag'),
    sheetDrag: document.getElementById('sheet').classList.contains('drag'),
    willChange: getComputedStyle(stage).willChange,
    stageTf: stage.style.transform,
    panelTf: pn.style.transform
  };
  return {writesBeforeFrame:writesBeforeFrame, writesAfterFrame:writesAfterFrame,
          during:during, after:after};
})()
"""

# A drag DOWN inside a scrolled form is a scroll, not a dismissal — and the
# grip is always a handle even when the form is scrolled.
SCROLL_GUARD = """
(async function(){
  var D=window.__drag;
  closeSheet(false,true);
  while(SH.closing || SHPOP) await D.wait(50);
  await D.wait(200);
  openCustomer(S.data.customers[0].id);
  var until=performance.now()+8000;
  while(!document.getElementById('custrows')){
    if(performance.now()>until) throw new Error('card timeout');
    await D.wait(25);
  }
  await D.wait(700);
  var body=document.getElementById('sheetbody');
  body.scrollTop = 160;
  await D.frame();
  var scrolled = body.scrollTop > 40;
  // …a downward drag from the CONTENT must be ignored entirely.
  var p=D.down('#custrows');
  for(var i=1;i<=10;i++){ D.move(p.x, p.y+i*8); await D.frame(); }
  var tookIt = document.body.classList.contains('sheet-drag');
  D.up(p.x, p.y+80);
  await D.wait(300);
  var stillOpen = document.getElementById('sheet').classList.contains('open');
  var keptScroll = body.scrollTop > 40;
  // …while the grip is a handle whatever the form is doing.  Far enough to be
  // a real dismissal (the 26% threshold), not the half-drag that springs back.
  var h=document.getElementById('sheetpanel').offsetHeight;
  var step=Math.ceil(h*0.45/10);
  var q=D.down('#sheetgrip');
  var gripTook=false;
  for(var j=1;j<=10;j++){
    D.move(q.x, q.y+j*step); await D.frame();
    if(j===3) gripTook = document.body.classList.contains('sheet-drag');
  }
  D.up(q.x, q.y+10*step);
  await D.wait(900);
  return {scrolled:scrolled, tookIt:tookIt, stillOpen:stillOpen,
          keptScroll:keptScroll, gripTook:gripTook,
          closedAfterGrip:!document.getElementById('sheet')
                            .classList.contains('open')};
})()
"""

# Cancel: let go half way and the card comes cleanly back, with what was typed
# in it still there.  Then ✕ still closes on the very next tap.
CANCEL_AND_X = """
(async function(){
  var D=window.__drag;
  closeSheet(false,true);
  while(SH.closing || SHPOP) await D.wait(50);
  await D.wait(200);
  custSheet();
  var until=performance.now()+8000;
  while(!document.getElementById('cu_name')){
    if(performance.now()>until) throw new Error('form timeout');
    await D.wait(25);
  }
  await D.wait(600);
  var nameBox=document.getElementById('cu_name');
  nameBox.value='نیمه‌کاره';
  // A short, SLOW drag: well under the 26% threshold and not a flick.
  var p=D.down('#sheetgrip');
  for(var i=1;i<=8;i++){ D.move(p.x, p.y+i*4); await D.frame(); await D.wait(30); }
  var moved = document.getElementById('sheetpanel').style.transform;
  D.up(p.x, p.y+32);
  await D.wait(500);
  var pn=document.getElementById('sheetpanel');
  var stage=document.getElementById('stage');
  var back={
    open: document.getElementById('sheet').classList.contains('open'),
    panelTf: pn.style.transform,
    stageTf: stage.style.transform,
    dragClass: document.body.classList.contains('sheet-drag'),
    willChange: getComputedStyle(stage).willChange,
    typed: (document.getElementById('cu_name')||{}).value,
    bdOpacity: document.querySelector('#sheet .bd').style.opacity
  };
  // The very next tap on ✕ must work — a sprung-back drag used to arm the
  // click trap and swallow it.
  document.querySelector('#sheetgrip .x').click();
  await D.wait(700);
  back.closedByX = !document.getElementById('sheet').classList.contains('open');
  back.movedDuringDrag = !!moved;
  return back;
})()
"""

# Far enough down and it goes — and nothing is left behind when it does.
DISMISS = """
(async function(){
  var D=window.__drag;
  closeSheet(false,true);
  while(SH.closing || SHPOP) await D.wait(50);
  await D.wait(200);
  openCustomer(S.data.customers[0].id);
  var until=performance.now()+8000;
  while(!document.getElementById('custrows')){
    if(performance.now()>until) throw new Error('card timeout');
    await D.wait(25);
  }
  await D.wait(700);
  var h=document.getElementById('sheetpanel').offsetHeight;
  var p=D.down('#sheetgrip');
  var step=Math.ceil(h*0.45/8);
  for(var i=1;i<=8;i++){ D.move(p.x, p.y+i*step); await D.frame(); await D.wait(25); }
  D.up(p.x, p.y+8*step);
  await D.wait(900);
  var stage=document.getElementById('stage');
  return {closed:!document.getElementById('sheet').classList.contains('open'),
          dragClass:document.body.classList.contains('sheet-drag'),
          willChange:getComputedStyle(stage).willChange,
          stageTf:stage.style.transform,
          sheeting:document.body.classList.contains('sheeting')};
})()
"""


def browser_check():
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
        for _ in range(60):
            tab.drain_events(0.2)
            if tab.eval_js("!!(window.S && S.data)"):
                break
        seed_tab(srv, tab)
        tab.drain_events(2.6)
        tab.send("Emulation.setCPUThrottlingRate", {"rate": THROTTLE})
        tab.drain_events(0.3)

        # ── 1. every customer window answers the tap with a skeleton ──────
        print("\n── اسکلت، در همان فریمِ لمس ───────────────────────────")
        res = tab.eval_js(MEASURE_OPEN, await_promise=True, timeout=90)
        for f in res["forms"]:
            label = f["name"]
            check("«%s» همان لحظه برمی‌گردد" % label,
                  f["sync"] < SYNC_CEILING_MS, "%.0fms" % f["sync"])
            check("«%s» پنجره را در همان فریم باز می‌کند" % label, f["open"])
            check("اسکلت «%s» پیش از هر کار سنگین در DOM است" % label,
                  f["skeleton"])
            check("«%s» محتوای واقعی را همگام نمی‌سازد" % label,
                  not f["realYet"])
            check("«%s» حداکثر طی %dms آماده می‌شود" % (label, READY_CEILING_MS),
                  f["ready"] < READY_CEILING_MS, "%.0fms" % f["ready"])
            check("اسکلت «%s» پس از آماده‌شدن نمی‌ماند" % label, not f["after"])
            print("     %s: همگام %.0fms، آماده %.0fms"
                  % (label, f["sync"], f["ready"]))

        # ── 2. the dead tap: a customer who is not in the cached list ─────
        print("\n── مشتریِ بیرون از فهرست، بی‌درنگ ─────────────────────")
        un = tab.eval_js(MEASURE_UNCACHED, await_promise=True, timeout=60)
        check("مشتری بیرون از فهرست هم پنجره را فوراً باز می‌کند", un["open"])
        check("و اسکلتش در همان فریم دیده می‌شود", un["skeleton"])
        check("و همان لحظه برمی‌گردد", un["sync"] < SYNC_CEILING_MS,
              "%.0fms" % un["sync"])
        check("و بعد از رسیدن صورتحساب، کارت واقعی را می‌سازد",
              un["named"] and not un["after"])
        print("     همگام %.0fms، آماده %.0fms" % (un["sync"], un["ready"]))

        # ── 3. the form is still a form ───────────────────────────────────
        print("\n── فرم مشتری، پس از ساختِ تعویقی ──────────────────────")
        fi = tab.eval_js(FORM_INTEGRITY, await_promise=True, timeout=60)
        check("شناسهٔ مشتری در فرم ویرایش درست است",
              fi["id"] == fi["wantId"], "%s ≠ %s" % (fi["id"], fi["wantId"]))
        check("نام مشتری در فرم ویرایش درست است",
              fi["nm"] == fi["wantName"], "%s ≠ %s" % (fi["nm"], fi["wantName"]))
        check("فهرست نوع مشتری کامل است",
              fi["kinds"] == fi["wantKinds"], fi)
        check("انتخابگر جستجوپذیر روی فرم ساخته شده", fi["wrapped"])
        check("کلید بدهکار/طلبکار کار می‌کند", fi["flipped"])

        # ── 4. the gesture: one write per frame, promoted, cleaned up ─────
        print("\n── کشیدن: یک نوشتن در هر فریم ─────────────────────────")
        tab.eval_js(DRAG_JS)
        co = tab.eval_js(COALESCE, await_promise=True, timeout=90)
        check("دوازده رویداد در یک فریم، بیش از یک بار DOM را نمی‌نویسند",
              co["writesBeforeFrame"] == 0, co["writesBeforeFrame"])
        check("و در فریم بعد دقیقاً یک بار نوشته می‌شود",
              co["writesAfterFrame"] == 1, co["writesAfterFrame"])
        check("هنگام کشیدن، لایه‌های پشت کارت ارتقا می‌یابند",
              co["during"]["willChange"] == "transform", co["during"])
        check("هنگام کشیدن، ترنزیشن صفحه خاموش است",
              co["during"]["transition"] == "0s", co["during"])
        check("هنگام کشیدن، پنجره واقعاً حرکت کرده",
              "translate3d" in (co["during"]["panelTf"] or ""), co["during"])
        check("پس از رها کردن، ارتقا پس داده می‌شود",
              co["after"]["willChange"] == "auto", co["after"])
        check("پس از رها کردن، هیچ کلاس کشیدنی نمی‌ماند",
              not co["after"]["dragClass"] and not co["after"]["sheetDrag"],
              co["after"])
        check("کشیدن کوتاه، پنجره را نمی‌بندد", co["after"]["open"], co["after"])

        # ── 5. it must not fight the form's own scroller ──────────────────
        print("\n── کشیدن در برابر اسکرول داخلی ────────────────────────")
        sg = tab.eval_js(SCROLL_GUARD, await_promise=True, timeout=90)
        check("گردش حساب واقعاً اسکرول شد", sg["scrolled"], sg)
        check("کشیدنِ پایین در فرمِ اسکرول‌شده، gesture را نمی‌گیرد",
              not sg["tookIt"], sg)
        check("و پنجره باز می‌ماند", sg["stillOpen"], sg)
        check("و اسکرول داخلی خراب نمی‌شود", sg["keptScroll"], sg)
        check("نوار دستگیره حتی در فرمِ اسکرول‌شده دستگیره است",
              sg["gripTook"], sg)
        check("و کشیدن از دستگیره پنجره را می‌بندد", sg["closedAfterGrip"], sg)

        # ── 6. cancel is clean, and ✕ still answers the next tap ──────────
        print("\n── رها کردن در نیمهٔ راه، و دکمهٔ × ───────────────────")
        ca = tab.eval_js(CANCEL_AND_X, await_promise=True, timeout=90)
        check("کشیدن، پنجره را واقعاً جابه‌جا کرد", ca["movedDuringDrag"], ca)
        check("رها کردن در نیمهٔ راه پنجره را نمی‌بندد", ca["open"], ca)
        check("و پنجره دقیقاً سر جایش برمی‌گردد",
              not ca["panelTf"] and not ca["stageTf"], ca)
        check("و پرده به حالت خودش برمی‌گردد", not ca["bdOpacity"], ca)
        check("و ارتقای لایه پس داده می‌شود",
              not ca["dragClass"] and ca["willChange"] == "auto", ca)
        check("و آنچه تایپ شده بود از بین نمی‌رود",
              ca["typed"] == "نیمه‌کاره", ca)
        check("و بلافاصله بعدش، × پنجره را می‌بندد", ca["closedByX"], ca)

        # ── 7. a real dismissal leaves nothing behind ─────────────────────
        print("\n── بستن با کشیدن ──────────────────────────────────────")
        dm = tab.eval_js(DISMISS, await_promise=True, timeout=90)
        check("کشیدن به اندازهٔ کافی، پنجره را می‌بندد", dm["closed"], dm)
        check("و هیچ will-change جا نمی‌ماند",
              dm["willChange"] == "auto" and not dm["dragClass"], dm)
        check("و هیچ transform inline روی صفحه جا نمی‌ماند",
              not dm["stageTf"], dm)
        check("و صفحه از حالت «پنجره باز» بیرون می‌آید",
              not dm["sheeting"], dm)


def main():
    print("\n══ مشتریان: باز شدن بی‌درنگ، کشیدن سبک ══════════════════")
    print("\n── قرارداد کد ─────────────────────────────────────────")
    source_checks()
    browser_check()
    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
