#!/usr/bin/env python3
"""Break a تعویض تب in «عیار» into the pieces that actually cost the time.

`profile-gold-jank.py` proved the glass is half of it. This answers the other
half: with every `backdrop-filter` already off, a tab switch still costs over
a second under a 6× throttle, and «render() is slow» is not a thing anyone can
fix. So the one function is timed in five parts:

  build    — turning the shop's state into a string of HTML
  html     — handing that string to the parser (innerHTML)
  walks    — formatAllAmounts + gsScan, the two passes over what was built
  tools    — recalcTools, which re-runs the calculators every time
  paint    — style, layout and paint, measured as the wait for two frames

Measured once with the entrance animation on and once with it off, because
`stagger` puts a transition on every child of the page and that lands
squarely in `paint`.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/profile-gold-render.py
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

# render() re-implemented with a stopwatch between its own steps. It mirrors
# the real one closely enough to attribute the time; it is not a replacement.
BREAKDOWN = """
(function(view){
  return new Promise(function(res){
    var app = document.getElementById('app'), d = S.data, m = {};
    var t = performance.now(), mark = function(k){
      var n = performance.now(); m[k] = n - t; t = n; };

    S.view = view;
    var v = { home:viewHome, cust:viewCustomers, bank:viewBanks,
              flow:viewFlow, invest:viewInvestments, stock:viewStock,
              melt:viewMelt, bal:viewBalance, ana:viewAnalysis,
              tools:viewTools }[view] || viewHome;
    var html = planBar(d) + scales(d.position) + v(d);
    mark('build');

    app._last = null;
    app.innerHTML = html;
    mark('html');

    formatAllAmounts(app); gsScan(app);
    mark('walks');

    recalcTools();
    mark('tools');

    m.nodes = app.getElementsByTagName('*').length;
    m.bytes = html.length;
    requestAnimationFrame(function(){
      requestAnimationFrame(function(){
        document.body.getBoundingClientRect();
        m.paint = performance.now() - t;
        res(m);
      });
    });
  });
})(%r)
"""


def run(tab, views, label):
    rows = {}
    for v in views * 2:
        m = tab.eval_js(BREAKDOWN % v, await_promise=True)
        for k, val in m.items():
            rows.setdefault(k, []).append(val)
    avg = {k: sum(x) / len(x) for k, x in rows.items()}
    print("  %-14s build %5.0f  html %5.0f  walks %5.0f  tools %5.0f  "
          "paint %5.0f   │ %4.0f nodes, %4.0fKB"
          % (label, avg['build'], avg['html'], avg['walks'], avg['tools'],
             avg['paint'], avg['nodes'], avg['bytes'] / 1024))
    return avg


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
        tab.drain_events(1.4)
        seed_tab(srv, tab)
        tab.drain_events(2.6)
        tab.send("Emulation.setCPUThrottlingRate", {"rate": THROTTLE})
        tab.drain_events(0.4)

        views = ["cust", "bank", "flow", "stock", "home"]
        print("\n  render() in parts — %d× throttle, ms\n" % THROTTLE)
        run(tab, views, "as it ships")

        tab.eval_js("var s=document.createElement('style');"
                    "s.textContent='*{backdrop-filter:none!important;"
                    "-webkit-backdrop-filter:none!important}';"
                    "document.head.appendChild(s)")
        tab.drain_events(0.3)
        run(tab, views, "no glass")

        # `reduced()` is what the motion switch turns on, and it is the flag
        # render() consults before staging any entrance at all.
        tab.eval_js("localStorage.setItem('goldFxMotion','off')")
        tab.drain_events(0.3)
        run(tab, views, "no glass+motion")
        print()


if __name__ == "__main__":
    main()
