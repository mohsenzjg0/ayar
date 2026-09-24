#!/usr/bin/env python3
"""Break «تنظیمات» open into the pieces that actually cost the time, at 6×.

Answers one question the pass/fail test cannot: where do the milliseconds of a
Settings open go — string building, the parser, the two walks, style+layout, or
the entrance animation running on top of all of it.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/profile-gold-settings.py
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PHONE_W, PHONE_H = 393, 852
THROTTLE = 6

BUILDERS = """
(function(){
  var d = S.data, out = {}, N = 5;
  function time(k, fn){
    var t = performance.now();
    for(var i=0;i<N;i++) fn();
    out[k] = (performance.now() - t) / N;
  }
  time('settingsShopHTML', function(){ return settingsShopHTML(d); });
  time('settingsBrandHTML', function(){ return settingsBrandHTML(d); });
  time('accountCard', function(){ return accountCard(d); });
  time('adminCard', function(){ return d.admin ? adminCard(d) : ''; });
  time('manageCard', function(){ return d.manage ? manageCard(d) : ''; });
  time('notifAdminSection', function(){ return notifAdminSection(d); });
  var full = settingsShopHTML(d) + settingsBrandHTML(d)
    + accountCard(d) + (d.admin?adminCard(d):'') + (d.manage?manageCard(d):'')
    + notifAdminSection(d);
  out._bytes = full.length;
  return out;
})()
"""

ONESHOT = """
(function(){
  var d = S.data, m = {}, t = performance.now();
  var mark = function(k){ var n = performance.now(); m[k] = n - t; t = n; };

  var html = '<div class="sh-h">⚙️ تنظیمات</div>'
    + settingsShopHTML(d) + settingsBrandHTML(d)
    + accountCard(d) + (d.admin?adminCard(d):'') + (d.manage?manageCard(d):'')
    + notifAdminSection(d);
  mark('build');

  var body = document.getElementById('sheetbody');
  body.innerHTML = html;
  mark('parse');

  formatAllAmounts(body);
  mark('formatAllAmounts');
  gsScan(body);
  mark('gsScan');
  syncTheme(false);
  mark('syncTheme');
  void body.offsetHeight;
  mark('layout');

  body.innerHTML = '';
  m._nodes = html.length;
  return m;
})()
"""

# The real thing, end to end, with the entrance animation running.
REALOPEN = """
(async function(){
  var t0 = performance.now();
  settingsSheet();
  var sync = performance.now() - t0;
  var frames = [];
  var prev = performance.now();
  for(var i=0;i<20;i++){
    await new Promise(function(r){ requestAnimationFrame(r); });
    var n = performance.now();
    frames.push(+(n - prev).toFixed(1));
    prev = n;
  }
  var settled = performance.now() - t0;
  var patches = (settingsSheet._patchTimes || []).map(function(x){ return +x.toFixed(1); });
  closeSheet();
  while(SH.closing || SHPOP) await new Promise(function(r){ setTimeout(r, 50); });
  await new Promise(function(r){ setTimeout(r, 250); });
  return { syncMs: sync, settledMs: settled, frames: frames, patches: patches };
})()
"""

CUSTOPEN = """
(async function(){
  var c = (S.data.customers || [])[0] || {};
  var t0 = performance.now();
  custSheet(c);
  var sync = performance.now() - t0;
  var frames = [], prev = performance.now();
  for(var i=0;i<20;i++){
    await new Promise(function(r){ requestAnimationFrame(r); });
    var n = performance.now();
    frames.push(+(n - prev).toFixed(1));
    prev = n;
  }
  closeSheet();
  while(SH.closing || SHPOP) await new Promise(function(r){ setTimeout(r, 50); });
  await new Promise(function(r){ setTimeout(r, 250); });
  return { syncMs: sync, frames: frames };
})()
"""


def show(title, d):
    print("\n── " + title + " " + "─" * max(2, 60 - len(title)))
    for k, v in d.items():
        if isinstance(v, (int, float)):
            print("   %-22s %8.1f" % (k, v))
        else:
            print("   %-22s %s" % (k, v))


def main():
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
        tab.drain_events(2.0)

        # warm every path before the throttle goes on
        tab.eval_js("""(async function(){
          settingsSheet();
          for(var i=0;i<12;i++) await new Promise(r=>requestAnimationFrame(r));
          closeSheet();
          while(SH.closing||SHPOP) await new Promise(r=>setTimeout(r,50));
        })()""", await_promise=True)
        tab.drain_events(0.6)

        tab.send("Emulation.setCPUThrottlingRate", {"rate": THROTTLE})
        tab.drain_events(0.4)

        print("\n══ «تنظیمات» با کندسازی %d× ══" % THROTTLE)
        show("سازندهٔ هر بخش (فقط رشته، بدون DOM)", tab.eval_js(BUILDERS))
        show("یک نوشتن کامل: ساخت، تجزیه، پویش، چیدمان", tab.eval_js(ONESHOT))

        real = tab.eval_js(REALOPEN, await_promise=True)
        print("\n── باز شدن واقعی تنظیمات " + "─" * 38)
        print("   همگام            %.1fms" % real["syncMs"])
        print("   تا آرام گرفتن    %.1fms" % real["settledMs"])
        print("   پچ‌های تاخیری     %s" % real["patches"])
        print("   طول فریم‌ها      %s" % real["frames"])

        cust = tab.eval_js(CUSTOPEN, await_promise=True)
        print("\n── مرجع صاف: پنجرهٔ مشتری " + "─" * 36)
        print("   همگام            %.1fms" % cust["syncMs"])
        print("   طول فریم‌ها      %s" % cust["frames"])
        print()


if __name__ == "__main__":
    main()
