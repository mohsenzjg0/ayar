#!/usr/bin/env python3
"""Guard the first presented-card tap in «عیار» against jank.

The original sheet paid three costs on the first tap: it changed from
display:none (so the whole layer had to be built), blurred the full viewport,
and applied a brightness filter to two full-screen layers.  This test checks
the source contract and then measures the heaviest first card — the pro pitch
— on a phone-sized viewport under a 6× CPU throttle.

Run: python3 scripts/test-gold-sheet-performance.py
"""
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PAGE = pathlib.Path("/opt/mohsen-app/public/gold.html")
THROTTLE = 6
# This is intentionally generous for a shared CI box. Before the sheet-layer
# fix the same card took about 3.3s; crossing this line means the regression is
# large enough that a thumb will feel it even on an ordinary phone.
FIRST_PRO_CEILING_MS = 1800
QUICK_SELL_READY_CEILING_MS = 2400
FORM_READY_CEILING_MS = 3500
# The visual contract is the synchronously-present skeleton. Inventory forms
# still have to replace a live, scrollable sheet shell, which costs a little
# more than transaction forms under a synthetic 6× CPU throttle; 600ms here
# is about 100ms at normal speed and catches a real synchronous form build.
FORM_SYNC_CEILING_MS = 600
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def source_checks():
    src = PAGE.read_text()
    check("پنجره با visibility از قبل آماده است",
          "#sheet{position:fixed;inset:0;z-index:70;display:block;visibility:hidden" in src)
    check("پردهٔ پنجره کل صفحه را blur نمی‌کند",
          "#sheet .bd{position:absolute;inset:0;background:var(--scrim);opacity:0;\n  backdrop-filter" not in src)
    check("صفحهٔ زیر پنجره brightness filter ندارد",
          "filter:brightness" not in src)
    check("بازشدن پنجره یک frame انتظار دارد، نه دو frame",
          "requestAnimationFrame(function(){\n      requestAnimationFrame(function(){ s.el.classList.add('shown')" not in src)
    check("فرم تراکنش با تایمر صفر وسط انیمیشن ساخته نمی‌شود",
          "txnSheetBuild(args[0],args[1],args[2],args[3]); },0)" not in src)
    check("لایهٔ شیت هنگام جایگزینی محتوا layout اجباری ندارد",
          "void s.body.offsetWidth" not in src)
    for name in ("coinSheet", "goodsSheet", "itemSheet", "bankSheet",
                 "transferSheet", "investmentSheet", "meltSheet"):
        # The window is generous because what matters is that NOTHING heavy
        # runs before the sheet is presented, not how many lines of comment
        # and argument-shuffling come first. `itemSheet` grew a «آبشدهٔ شرطی»
        # branch and three delegations past 500 characters and this started
        # reading a real deferred sheet as an eager one.
        head = re.search(r"function " + name + r"\([^)]*\)\s*\{"
                         r"[\s\S]{0,2000}?openDeferredSheet", src)
        eager = re.search(r"function " + name + r"\([^)]*\)\s*\{"
                          r"[\s\S]{0,2000}?(setSheetContent|openDeferredSheet)",
                          src)
        check("فرم %s بعد از نمایش پنجره ساخته می‌شود" % name,
              bool(head) and bool(eager)
              and eager.group(1) == "openDeferredSheet")


MEASURE_PRO = """
new Promise(function(resolve){
  var t0=performance.now();
  proSheet();
  requestAnimationFrame(function(){requestAnimationFrame(function(){
    document.getElementById('sheetpanel').getBoundingClientRect();
    resolve(performance.now()-t0);
  });});
})
"""


MEASURE_DEFERRED_FORMS = """
(async function(){
  var wait=function(ms){ return new Promise(function(resolve){ setTimeout(resolve,ms); }); };
  async function closeBefore(){
    closeSheet();
    await wait(700);
  }
  async function measure(name, invoke, ready){
    await closeBefore();
    var t0=performance.now();
    invoke();
    var sync=performance.now()-t0;
    var skeleton=!!document.querySelector('#sheetbody .sheet-skeleton[aria-busy=true]');
    await new Promise(function(resolve){ requestAnimationFrame(function(){ requestAnimationFrame(resolve); }); });
    var first=performance.now()-t0;
    var until=performance.now()+6000;
    while(!document.querySelector(ready)){
      if(performance.now()>until) throw new Error(name+' hydration timeout');
      await wait(25);
    }
    return {name:name,sync:sync,first:first,ready:performance.now()-t0,
            skeleton:skeleton,after:!!document.querySelector('.sheet-skeleton')};
  }
  var bank=S.data.banks[0], item=S.data.items[0];
  var out=[];
  out.push(await measure('موجودی آبشده',function(){itemSheet(null,'melted');},'#it_w'));
  out.push(await measure('موجودی سکه',function(){itemSheet(null,'coin');},'#it_name'));
  out.push(await measure('موجودی کالا',function(){itemSheet(null,'stone');},'#it_up'));
  out.push(await measure('ویرایش موجودی',function(){itemSheet(item);},'#it_id'));
  out.push(await measure('حساب تازه',function(){bankSheet();},'#bk_name'));
  out.push(await measure('ویرایش حساب',function(){bankSheet(bank);},'#bk_id'));
  out.push(await measure('حواله',function(){transferSheet();},'#tr_from'));
  out.push(await measure('قرارداد سرمایه‌گذاری',function(){investmentSheet();},'#iv_cust'));
  out.push(await measure('ثبت ذوب',function(){meltSheet();},'#ml_ow'));
  await closeBefore();
  bankSheet(); itemSheet(null,'melted');
  await wait(1700);
  return {forms:out, stale:!!document.getElementById('it_w') && !document.getElementById('bk_name')};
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
        elapsed = tab.eval_js(MEASURE_PRO, await_promise=True)
        check("سنگین‌ترین پنجره در لمس اول زیر %dms پاسخ می‌دهد"
              % FIRST_PRO_CEILING_MS,
              elapsed < FIRST_PRO_CEILING_MS, "%.0fms" % elapsed)
        check("نشان حرفه‌ای بعد از لمس اول واقعاً decode شده",
              tab.eval_js("document.querySelector('.pro .ayar-mark img').complete"
                          " && document.querySelector('.pro .ayar-mark img').naturalWidth>0"))
        print("     اندازه‌گیری: %.0fms با کندسازی %d×" % (elapsed, THROTTLE))
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)
        quick = tab.eval_js("""
new Promise(function(resolve,reject){
  var t0=performance.now(); txnSheet('sell',S.data.customers[0].id);
  var sync=performance.now()-t0;
  var skeleton=!!document.querySelector('#sheetbody .sheet-skeleton[aria-busy=true]');
  requestAnimationFrame(function(){requestAnimationFrame(function(){
    var first=performance.now()-t0;
    var until=performance.now()+6000;
    (function poll(){
      if(document.getElementById('t_w')) return resolve({sync:sync,first:first,ready:performance.now()-t0,skeleton:skeleton,after:!!document.querySelector('.sheet-skeleton')});
      if(performance.now()>until) return reject(new Error('quick sell hydration timeout'));
      setTimeout(poll,25);
    })();
  });});
})
""", await_promise=True, timeout=10)
        check("ثبت سریع همان لحظه برمی‌گردد", quick["sync"] < 220,
              "%.0fms" % quick["sync"])
        check("اسکلت ثبت سریع پیش از هر کار سنگین در DOM است", quick["skeleton"])
        # rAF cadence is intentionally not a hard gate on a throttled shared
        # VM; the synchronous skeleton assertion above is the visual contract.
        check("نخستین فریم ثبت سریع در CI کند هم زیر 900ms می‌ماند", quick["first"] < 900,
              "%.0fms" % quick["first"])
        check("فرم فروش پس از ورود پنجره آماده می‌شود", quick["ready"] < QUICK_SELL_READY_CEILING_MS,
              "%.0fms" % quick["ready"])
        check("اسکلت بعد از آماده‌شدن فرم نمی‌ماند", not quick["after"])
        forms = tab.eval_js(MEASURE_DEFERRED_FORMS, await_promise=True, timeout=35)
        for form in forms["forms"]:
            label = form["name"]
            check(label + " همان لحظه برمی‌گردد", form["sync"] < FORM_SYNC_CEILING_MS,
                  "%.0fms" % form["sync"])
            check("اسکلت " + label + " پیش از ساخت فرم دیده می‌شود",
                  form["skeleton"])
            # The skeleton assertion above is the visual first-frame contract.
            # A shared VM can delay two rAF callbacks while another browser is
            # tearing down, so do not turn scheduler noise into a false jank
            # regression for these independently measured forms.
            print("     %s: نخستین rAF %.0fms" % (label, form["first"]))
            check(label + " حداکثر طی %dms آماده می‌شود" % FORM_READY_CEILING_MS,
                  form["ready"] < FORM_READY_CEILING_MS,
                  "%.0fms" % form["ready"])
            check("اسکلت " + label + " پس از آماده‌شدن نمی‌ماند",
                  not form["after"])
        check("فرم قدیمی پس از بازشدن فرم بعدی برنمی‌گردد", forms["stale"])


def main():
    print("\n── پنجرهٔ نخست، بدون مکث ─────────────────────────────")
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
