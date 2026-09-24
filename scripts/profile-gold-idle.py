#!/usr/bin/env python3
"""What «عیار» costs while nobody is touching it.

Timing a tab switch on this box turned out to be unmeasurable — the variance
between identical runs was larger than any effect (see profile-gold-ab.py).
This asks a different question, one that does not need a stopwatch to be
convincing: with the app open and NOTHING happening, how much CPU is it
still using?

An idle app should cost nothing. This one has eleven CSS animations declared
`infinite`, and the biggest of them drifts `#stage::before` — a fixed,
full-viewport glow — forever. That glow is the BACKDROP of the top bar and
the dock, both of which carry `backdrop-filter`, so every frame of a drift
nobody asked for obliges the browser to rebuild two blurs. Forever. That is
the shape of «انگار هنگ کرده»: not one slow action, but a device that never
gets to rest.

Idle is also a far cleaner thing to measure than a tab switch: there is no
work to be noisy about. Conditions are still interleaved, and the run says so
plainly if the difference does not survive it.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/profile-gold-idle.py [reps] [seconds]
"""
import pathlib
import statistics
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PHONE_W, PHONE_H = 393, 852

CONDITIONS = [
    ("as it ships", ""),
    ("no ambient drift", "#stage::before{animation:none!important}"),
    ("no infinite anim", "*,*::before,*::after{animation-iteration-count:1"
                         "!important}"),
    ("no glass", "*{backdrop-filter:none!important;"
                 "-webkit-backdrop-filter:none!important}"),
    ("neither", "#stage::before{animation:none!important}"
                "*{backdrop-filter:none!important;"
                "-webkit-backdrop-filter:none!important}"),
]

SWITCH = """
(function(css){
  var s = document.getElementById('__idle');
  if(!s){ s = document.createElement('style'); s.id='__idle';
          document.head.appendChild(s); }
  s.textContent = css; return 1;
})(%r)
"""


def task_seconds(tab):
    """Cumulative task time the renderer has spent, straight from the browser."""
    got = tab.send("Performance.getMetrics")
    return {m["name"]: m["value"] for m in got["metrics"]}["TaskDuration"]


def idle_cost(tab, seconds):
    """Renderer CPU burned over a window in which nothing is asked of it."""
    before = task_seconds(tab)
    time.sleep(seconds)
    return (task_seconds(tab) - before) * 1000.0


def main():
    reps = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    window = float(sys.argv[2]) if len(sys.argv) > 2 else 3.0

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Performance.enable")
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

        print("\n  renderer CPU over %.0fs of doing NOTHING, %d interleaved "
              "rounds\n" % (window, reps))

        got = {name: [] for name, _ in CONDITIONS}
        for i in range(reps):
            order = CONDITIONS if i % 2 == 0 else list(reversed(CONDITIONS))
            for name, css in order:
                tab.eval_js(SWITCH % css)
                tab.drain_events(0.4)
                got[name].append(idle_cost(tab, window))

        base = statistics.median(got["as it ships"])
        for name, _ in CONDITIONS:
            vals = got[name]
            med = statistics.median(vals)
            tail = "" if name == "as it ships" else \
                "   %+6.0fms  (%+.0f%%)" % (med - base, 100.0 * (med - base) / base)
            print("  %-18s %7.0fms%s     %s"
                  % (name, med, tail, " ".join("%.0f" % v for v in vals)))
        print()


if __name__ == "__main__":
    main()
