#!/usr/bin/env python3
"""Where does the time go when «عیار پرو» opens, a plan is picked, and the
payment page comes up?

Mohsen, 2026-09-14: «بخش پلن‌ها … اون صفحه که می‌خواهد باز بشه خیلی با تاخیر
باز می‌شه … به کاربر القا می‌کنه که انگار لگ داره و دیر بالا میاد». This tool
answers the question the pass/fail suites cannot: for each step, how long the
tap itself held the page, how long each frame took while the view rose, what
the page's thread spent on style/layout/script, and what the WHOLE browser
(compositor and raster included) burned.

    python3 scripts/profile-gold-pro-hub.py [--device phone|desktop] [--throttle 4] [--rounds 3]
    python3 scripts/profile-gold-pro-hub.py --ab old-gold.html --rounds 6   # interleaved A/B

This box is small and shared, so a sequential «before, then after» comparison
measures whatever else it was doing at the time. `--ab` serves the OLD page
and the current one to the same browser, alternating every round (each round
a fresh load, so every open is a first open), and reports both side by side
with the per-pair winner.

Needs a real chromium: run it outside the tool sandbox.
"""
import argparse
import json
import os
import pathlib
import shutil
import statistics
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _cdp_driver import HeadlessChromium  # noqa: E402
from _test_server_harness import IsolatedServer  # noqa: E402


def pause(tab, secs):
    end = time.time() + secs
    while time.time() < end:
        tab.drain_events(0.25)


def until(tab, js, secs=15):
    end = time.time() + secs
    while time.time() < end:
        if tab.eval_js(js):
            return True
        pause(tab, 0.25)
    return False


def proc_tree_jiffies(root):
    parent = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                parent[int(d)] = int(open("/proc/%s/stat" % d).read().rsplit(")", 1)[1].split()[1])
            except Exception:
                pass
    pids, grown = {root}, True
    while grown:
        grown = False
        for p, pp in parent.items():
            if pp in pids and p not in pids:
                pids.add(p)
                grown = True
    total = 0
    for p in pids:
        try:
            f = open("/proc/%d/stat" % p).read().rsplit(")", 1)[1].split()
            total += int(f[11]) + int(f[12])
        except Exception:
            pass
    return total * 1000.0 / os.sysconf("SC_CLK_TCK")


def metrics(tab):
    return {m["name"]: m["value"] for m in tab.send("Performance.getMetrics")["metrics"]}


# Instrument the hub's own functions once, so every step reports where its
# synchronous time went. Wrapping is by name on window: the page is one script.
INSTRUMENT = r"""
(function(){
  if(window.__prof) return 1;
  var P = window.__prof = {t:{}, n:{}};
  function wrap(name){
    var f = window[name];
    if(typeof f !== 'function') return;
    window[name] = function(){
      var t = performance.now();
      try{ return f.apply(this, arguments); }
      finally{ var d = performance.now() - t; P.t[name] = (P.t[name]||0) + d; P.n[name] = (P.n[name]||0) + 1; }
    };
  }
  ['hubOpen','hubGo','hubPatch','hubTopHTML','hubPageHTML','hubDockHTML','proOpen','openSheet',
   'setSheetContent','decorateButtons','formatAllAmounts','gsScan','pickPaint','hubMounted','hubWatchBuy',
   'hubWatchBeat','hubBeat','hubBeatLoop','billTickStart','morphHTML','setHTML','glideCapture','glidePlay',
   'billRefresh','proCheckout','syncThemeColor','fx','sheetPush','setIsland','setNavMore','hubNumsIn','hubNums'
  ].forEach(wrap);
  return 1;
})()
"""

# The page side of one step. A real tap is dispatched by CDP (so the browser's
# Event Timing API can say when the next frame after it was PRESENTED, which is
# what a finger feels); a capture listener starts the frame recorder the moment
# the click lands.
RECORDER = r"""
(function(watchMs){
  window.__prof.t = {}; window.__prof.n = {};
  var R = window.__step = {done:false};
  var start = function(ev){
    document.removeEventListener('click', start, true);
    var t0 = ev.timeStamp || performance.now(), frames = [], prev = performance.now(), first = null;
    R.t0 = t0;
    setTimeout(function(){ R.syncEnd = performance.now(); }, 0);
    (function tick(){
      requestAnimationFrame(function(){
        var n = performance.now();
        if(first === null) first = n - t0;
        frames.push(+(n - prev).toFixed(1)); prev = n;
        if(n - t0 < watchMs) tick();
        else {
          var t = {};
          Object.keys(window.__prof.t).forEach(function(k){ t[k] = +window.__prof.t[k].toFixed(1) + ' ×' + window.__prof.n[k]; });
          var ev2 = (window.__events || []).filter(function(e){ return e.name === 'click' && e.startTime >= t0 - 50; });
          R.out = {sync:+((R.syncEnd || n) - t0).toFixed(1), firstFrame:+first.toFixed(1), frames:frames,
            tapToPaint: ev2.length ? Math.round(ev2[0].duration) : -1,
            long:frames.filter(function(f){ return f > 34; }).length, worst:Math.max.apply(null, frames.slice(1)), inside:t,
            nodes:document.getElementById('sheetbody').getElementsByTagName('*').length,
            anims:document.getAnimations().filter(function(a){ return a.playState === 'running'; }).length};
          R.done = true;
        }
      });
    })();
  };
  document.addEventListener('click', start, true);
  return 1;
})
"""

EVENTS = r"""
(function(){
  if(window.__events) return 1;
  window.__events = [];
  try{
    new PerformanceObserver(function(list){ list.getEntries().forEach(function(e){ window.__events.push({name:e.name, startTime:e.startTime, duration:e.duration}); }); })
      .observe({type:'event', durationThreshold:16, buffered:true});
  }catch(e){}
  return 1;
})()
"""

TARGETS = {
    "open": "#app [data-act=pro-sheet]",
    "plan": "#phub .ph-tile[data-act=hub-plan]:not(.on):not(.soon)",
    "plan2": "#phub .ph-tile[data-act=hub-plan]:not(.on):not(.soon)",
    "buy": "#phub .phx-dock [data-act=hub-buy], #phub .ph-buyrow [data-act=hub-buy]",
    "back": "#phub [data-act=hub-back]",
    "close": "#phub [data-act=hub-back]",
}


def tap(tab, selector):
    box = tab.eval_js("""(()=>{const all=[...document.querySelectorAll(%s)].filter(e=>{const r=e.getBoundingClientRect();
      return r.width>0&&r.height>0&&r.bottom>0&&r.top<innerHeight&&getComputedStyle(e).visibility!=='hidden'});
      const e=all[0]; if(!e) return null; const r=e.getBoundingClientRect(); return {x:r.left+r.width/2,y:r.top+r.height/2}})()"""
                      % json.dumps(selector))
    if not box:
        # scroll it into view first, then measure again
        tab.eval_js("(()=>{const e=document.querySelector(%s); if(e) e.scrollIntoView({block:'center'}); return 1})()" % json.dumps(selector))
        pause(tab, 0.4)
        box = tab.eval_js("""(()=>{const e=document.querySelector(%s); if(!e) return null; const r=e.getBoundingClientRect();
          return {x:r.left+r.width/2,y:r.top+r.height/2}})()""" % json.dumps(selector))
    if not box:
        raise RuntimeError("nothing to tap: " + selector)
    tab.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": box["x"], "y": box["y"], "button": "left", "clickCount": 1, "buttons": 1})
    tab.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": box["x"], "y": box["y"], "button": "left", "clickCount": 1, "buttons": 0})


def step(tab, browser, name, watch_ms):
    tab.eval_js(RECORDER + "(%d)" % watch_ms)
    m0 = metrics(tab)
    c0 = proc_tree_jiffies(browser.proc.pid)
    w0 = time.time()
    tap(tab, TARGETS[name])
    end = time.time() + watch_ms / 1000.0 * 6 + 20
    while time.time() < end and not tab.eval_js("!!(window.__step&&window.__step.done)"):
        tab.drain_events(0.05)
    out = tab.eval_js("window.__step.out")
    wall = time.time() - w0
    c1 = proc_tree_jiffies(browser.proc.pid)
    m1 = metrics(tab)
    d = lambda k: (m1.get(k, 0) - m0.get(k, 0))
    out["task_ms"] = round(d("TaskDuration") * 1000, 1)
    out["script_ms"] = round(d("ScriptDuration") * 1000, 1)
    out["style_ms"] = round(d("RecalcStyleDuration") * 1000, 1)
    out["layout_ms"] = round(d("LayoutDuration") * 1000, 1)
    out["layouts"] = int(d("LayoutCount"))
    out["styles"] = int(d("RecalcStyleCount"))
    out["browser_cpu_ms"] = round(c1 - c0, 0)
    out["wall_s"] = round(wall, 2)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="phone")
    ap.add_argument("--throttle", type=float, default=4)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--theme", default="dark")
    ap.add_argument("--cold", action="store_true", help="reload the app before every round: the FIRST open of a visit")
    ap.add_argument("--ab", default="", help="an older gold.html to alternate with the current one")
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    profile = tempfile.mkdtemp(prefix="pro-hub-prof-")
    try:
        run(args, profile)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


SEQUENCE = (("open", 1600), ("plan", 900), ("plan2", 900), ("buy", 900), ("back", 900), ("close", 1100))
KEYS = ("tapToPaint", "sync", "firstFrame", "worst", "long", "task_ms", "script_ms", "style_ms", "layout_ms",
        "layouts", "styles", "browser_cpu_ms", "nodes", "anims")


PWA_CSS = ":root{--safe-t:47px!important;--win-safe-b:34px!important}"


def boot(tab, srv, args):
    tab.navigate(srv.base_url + "/apps/gold/")
    until(tab, "!!(window.S&&S.data&&document.querySelector('#app [data-act=pro-sheet]'))")
    if args.device == "pwa":
        # the installed app: a status bar and a home indicator eat into the screen
        tab.eval_js("(()=>{const s=document.createElement('style');s.textContent=%s;document.head.appendChild(s);"
                    "document.documentElement.classList.add('standalone');return 1})()" % json.dumps(PWA_CSS))
    if args.theme == "light":
        tab.eval_js("document.documentElement.classList.add('theme-light')")
    pause(tab, 2.5)
    tab.eval_js(INSTRUMENT)
    tab.eval_js(EVENTS)


def public_farm(srv):
    """The server's public/ as links to the real files, except gold.html,
    which becomes a file of our own so rounds can swap it."""
    pub = srv.tmp_dir / "public"
    real = pathlib.Path(os.path.realpath(pub))
    pub.unlink()
    pub.mkdir()
    for entry in real.iterdir():
        if entry.name != "gold.html":
            (pub / entry.name).symlink_to(entry)
    return pub / "gold.html"


def run(args, profile):
    with IsolatedServer() as srv, HeadlessChromium(profile_dir=profile) as browser:
        os.environ["MOHSEN_BASE_DIR"] = str(srv.tmp_dir)
        variants = None
        if args.ab:
            args.cold = True
            target = public_farm(srv)
            variants = [("old", pathlib.Path(args.ab).read_bytes()),
                        ("new", (HERE.parent / "public" / "gold.html").read_bytes())]
            target.write_bytes(variants[1][1])
        from _gold_demo_fixture import seed_tab
        srv.login()
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Performance.enable")
        if args.device == "desktop":
            tab.send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        else:
            tab.send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.eval_js("fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({email:'prof@example.com',phone:'09121112288',password:'ProfPass2026!x'})}).then(r=>r.json())",
                    await_promise=True)
        srv.post("/api/gold/admin/billing/prices", {"monthly": "1,900,000", "yearly": "19,000,000", "lifetime": "59,000,000"})
        srv.post("/api/gold/admin/billing/card", {"number": "6037997599423515", "holder": "محسن تست", "bank": "ملی"})
        tab.navigate(srv.base_url + "/apps/gold/")
        until(tab, "!!(window.S&&S.data)")
        seed_tab(srv, tab)
        boot(tab, srv, args)
        if not args.cold:
            # warm every path once before measuring
            for name, ms in SEQUENCE:
                step(tab, browser, name, ms)
                pause(tab, 0.8)
        results = {}
        for r in range(args.rounds):
            tag = ""
            if variants:
                name_v, body_v = variants[r % 2]
                target.write_bytes(body_v)
                tag = name_v + ":"
            if args.cold:
                boot(tab, srv, args)
            if args.throttle and args.throttle > 1:
                tab.send("Emulation.setCPUThrottlingRate", {"rate": args.throttle})
            for name, ms in SEQUENCE:
                out = step(tab, browser, name, ms)
                results.setdefault(tag + name, []).append(out)
                pause(tab, 1.4 if name == "close" else 0.9)
            tab.send("Emulation.setCPUThrottlingRate", {"rate": 1})
        print("device=%s throttle=%sx rounds=%d theme=%s cold=%s" % (args.device, args.throttle, args.rounds, args.theme, args.cold))
        for name, outs in results.items():
            print("\n── %s ──" % name)
            for k in KEYS:
                vals = [o[k] for o in outs]
                print("   %-15s min %8.1f  med %8.1f   %s" % (k, min(vals), statistics.median(vals), " ".join("%.0f" % v for v in vals)))
            best = min(outs, key=lambda o: o["sync"])
            print("   frames(best)   ", best["frames"][:36])
            print("   inside(best)   ", json.dumps(best["inside"], ensure_ascii=False))
        if variants:
            print("\n══ A/B (old vs new), medians and per-pair wins for new ══")
            for name, _ms in SEQUENCE:
                a, b = results.get("old:" + name, []), results.get("new:" + name, [])
                if not a or not b:
                    continue
                print("\n── %s ──" % name)
                for k in ("tapToPaint", "sync", "worst", "long", "task_ms", "style_ms", "layout_ms", "browser_cpu_ms"):
                    va, vb = [o[k] for o in a], [o[k] for o in b]
                    wins = sum(1 for x, y in zip(va, vb) if y < x)
                    print("   %-15s old %8.1f  new %8.1f   new better in %d/%d pairs" % (k, statistics.median(va), statistics.median(vb), wins, min(len(va), len(vb))))
        if args.json:
            pathlib.Path(args.json).write_text(json.dumps(results, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
