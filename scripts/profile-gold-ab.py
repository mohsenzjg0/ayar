#!/usr/bin/env python3
"""Is the glass actually what makes «عیار» lag? An interleaved A/B.

The first two attempts at this question both answered «yes, by a mile», and
both were wrong for the same reason: they measured one condition, then the
other. This page gets steadily faster the longer it runs, so whichever
condition went second won — the give-away was a run in which silencing the
TOAST, which is not in the DOM at the time, «saved» 54%.

So the two conditions are alternated, over and over, and the medians are
compared. A real effect survives interleaving; a warm-up does not. Both
directions of the switch are also reported, because if A→B and B→A disagree
about the sign, there is no effect and the run says so instead of picking one.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/profile-gold-ab.py [reps]
"""
import pathlib
import statistics
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PHONE_W, PHONE_H = 393, 852
THROTTLE = 6

GLASS_OFF = ("*{backdrop-filter:none!important;"
             "-webkit-backdrop-filter:none!important}")

SWITCH = """
(function(css){
  var s = document.getElementById('__ab');
  if(!s){ s = document.createElement('style'); s.id='__ab';
          document.head.appendChild(s); }
  s.textContent = css; return 1;
})(%r)
"""

TAB = """
new Promise(function(res){
  var t0 = performance.now();
  S.view = %r; render();
  requestAnimationFrame(function(){ requestAnimationFrame(function(){
    document.body.getBoundingClientRect();
    res(performance.now() - t0); }); });
})
"""

VIEWS = ["cust", "bank", "flow", "stock", "home"]


def sweep(tab):
    """One pass over every tab — the unit both conditions are measured in."""
    return statistics.median(
        [tab.eval_js(TAB % v, await_promise=True) for v in VIEWS])


def main():
    reps = int(sys.argv[1]) if len(sys.argv) > 1 else 8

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

        tab.eval_js(SWITCH % "")
        for _ in range(3):
            sweep(tab)                      # warm the page up first

        on, off, pairs = [], [], []
        for i in range(reps):
            # Alternate which condition leads, so any residual drift lands on
            # both of them equally instead of on whichever always went second.
            order = [("", on), (GLASS_OFF, off)]
            if i % 2:
                order.reverse()
            got = {}
            for css, bucket in order:
                tab.eval_js(SWITCH % css)
                tab.drain_events(0.25)
                v = sweep(tab)
                bucket.append(v)
                got[css] = v
            pairs.append(got[""] - got[GLASS_OFF])

        print("\n  عیار — glass on vs off, %d interleaved pairs, %d× throttle\n"
              % (reps, THROTTLE))
        print("  glass ON   median %6.0fms   %s"
              % (statistics.median(on),
                 " ".join("%.0f" % v for v in on)))
        print("  glass OFF  median %6.0fms   %s"
              % (statistics.median(off),
                 " ".join("%.0f" % v for v in off)))
        wins = sum(1 for d in pairs if d > 0)
        print("\n  per-pair difference (ON − OFF): %s"
              % " ".join("%+.0f" % d for d in pairs))
        print("  glass was slower in %d of %d pairs; median difference %+.0fms"
              % (wins, len(pairs), statistics.median(pairs)))
        if wins in (0, len(pairs)):
            print("  → consistent. The effect is real.")
        else:
            print("  → NOT consistent. This bench cannot see an effect here;\n"
                  "    do not redesign the material on the strength of it.")
        print()


if __name__ == "__main__":
    main()
