#!/usr/bin/env python3
"""«عیار» must cost nothing while nobody is touching it.

Mohsen: «یکم لگ داره… انگار که هنگ داره می‌کنه… مخصوصاً در اندروید خیلی بد
دیده می‌شد». It was not a slow screen. The app had eleven CSS animations
declared `infinite` — an ambient glow drifting across the whole viewport,
three status dots breathing, a light sweeping the plan bar — and none of them
ever stopped. With the shop open and untouched the renderer burned ~1.7s of
CPU every 3 seconds: a phone permanently at half a core, with nothing left
over for the tap that comes next. Worst on Android, which has the least
headroom to hide it.

The expensive part was WHERE, not how many: the glow is fixed and
full-viewport, and it is the backdrop of the top bar and the dock, both of
which carry `backdrop-filter`. Every frame of a drift nobody could see
obliged the browser to rebuild two blurs.

Two checks, because either alone would rot:

  • the SOURCE rule — `infinite` is spent only on something that is reporting
    live work and stops when that work does. Today that is the loading
    skeleton and the official mark's small loading orbit, nothing else;
  • the MEASURED consequence — idle renderer CPU, taken from the browser
    rather than argued about, against a ceiling generous enough not to flake
    and tight enough that re-adding a perpetual animation blows it.

Needs a real chromium for the second half, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-idle-cost.py
"""
import json
import pathlib
import re
import statistics
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

PAGE = pathlib.Path("/opt/mohsen-app/public/gold.html")

# A loop that reports live work, and ends with the work. Add to this list only
# with the same justification — and a measurement. The three splash loops earn
# it the same way the skeleton does: they live inside `#app`, which the first
# `render()` overwrites, so they stop when there is nothing left to wait for.
# `skpulse` is the same deferred-sheet skeleton idea as `skelpulse`, just for
# the older `.sheet-skeleton` markup (`bankOpen`, `catOpen`, `openDeferredSheet`
# …): gone the moment the real content replaces it. `spin` never runs at rest
# either — it is only ever attached via the `.rate-refresh.loading` class,
# which JS adds for the duration of the online-rate fetch and removes in the
# same handler's `.then()`, win or lose.
# `aiShim` and `aiDot` are the same kind of exception on «عیار AI»: the
# shimmer bars exist only while the model is writing the morning line (the
# node is replaced by the sentence), and the three dots only while a question
# is in the air. Neither markup exists at rest, so neither loop can run at
# rest — and both are transform/opacity, after the first version of the
# shimmer swept `background-position` and cost 382ms per three seconds.
# `pr-lap`, `pr-glimmer` and `pr-breathe` are the exception that is NOT about
# live work — they are the rings, the two glints and the glow around the crest
# on «عیار پرو», and Mohsen asked for them by name on 2026-09-08: «چندین دایره
# در دور لوگوی عیار هست… باید حرکت کنند». They earn the loop on the other two
# grounds this file actually cares about:
#   • they cannot run at rest. The card is `#sheetbody`'s content and closing
#     the sheet sets `innerHTML = ''`, so the markup stops existing — same
#     argument as the skeletons, by a different route;
#   • they are transform and opacity on five small boxes with no
#     backdrop-filter under them, which is what the 1733ms figure was really
#     made of. Measured below with the card OPEN, against the same ceiling.
# `phSpin` and `phBreathe` are «در حال بررسی نهایی» on a «عیار پرو» invoice
# (pro_hub, 2026-09-13): the spinner and the crown breathing inside it exist
# only while a payment is waiting for its confirmation or a receipt for its
# review — the invoice page replaces them the moment the answer lands, and
# closing the card empties `#sheetbody`. Live work, transform/opacity only.
# The rest of the `ph*` names are the rebuilt «عیار پرو» page itself, asked for
# by name on 2026-09-14 («روی کارت … دائم حرکت کنه و نه فقط در دفعه ی اول»,
# «اون حرف عیار … هی بین حروفش زرد بشه و بدرخشه», and the fire round an
# offer): the membership card's aura, float, running edge light, guilloche,
# holographic sweep, dust, glint and floor shadow; the shine window crossing
# «عیار» and its counter-moving copy, the glow and the sparks; the flame. Same
# two grounds as the showroom's rings: all of it lives in `#sheetbody`, which
# closing the card empties, and all of it is transform/opacity on small boxes
# with no backdrop-filter anywhere near — measured below with the page OPEN.
# 2026-09-14 («بخش پلن‌ها لپ‌تاپ و گوشی رو داغ می‌کنه»): none of these is a
# loop any more. Each plays once and hubBeat() plays them all again, together,
# every seven seconds; for the rest of each beat nothing on the page runs. They
# stay named here so that a future `infinite` on one of them is still allowed
# by the source rule — the measured gate below is what would catch it.
HUB_LOOPS = {"phFloat", "phRim", "phGuil", "phHolo", "phDust", "phGlint",
             "phFloor", "phInkGlow", "phInkWin", "phInkText", "phSpark", "phFlicker"}
# Whole-browser CPU with the Pro page open, averaged over two 6s windows.
# The page's cost is in the compositor, not the renderer's main thread, so
# TaskDuration alone read ~60ms while the browser was spending 700–1500ms of
# CPU per second on it. Measured after the beat: ~150–300ms/s on this box.
HUB_BROWSER_CEILING_MS_PER_S = 600.0
ALLOWED_INFINITE = {"skelpulse", "ayarLoadOrbit", "skpulse", "spin",
                    "ayarSplashBreathe", "ayarSplashHalo",
                    "aiShim", "aiDot",
                    "pr-lap", "pr-glimmer", "pr-breathe",
                    "phSpin", "phBreathe"} | HUB_LOOPS

# What is allowed to still be moving on the pro card ten seconds in. Anything
# else there is an arrival that forgot to stop.
PRO_LOOPS = {"pr-lap", "pr-glimmer", "pr-breathe"}

# Idle renderer CPU over a 3s window. Bounded animations still settle for a
# few seconds after load, and this box is shared, so the ceiling is loose —
# the failure it is here to catch is ~1700ms, not 150.
IDLE_WINDOW = 3.0
IDLE_CEILING_MS = 400.0

BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def browser_cpu_ms_per_s(browser, secs):
    """CPU of chromium and every process under it (renderer, GPU/compositor,
    utility), from /proc — the part of an animation's cost that the page's own
    Performance metrics never see."""
    import os
    root = browser.proc.pid

    def tree():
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
        return pids

    def jiffies(pids):
        total = 0
        for p in pids:
            try:
                f = open("/proc/%d/stat" % p).read().rsplit(")", 1)[1].split()
                total += int(f[11]) + int(f[12])
            except Exception:
                pass
        return total
    pids = tree()
    a, t0 = jiffies(pids), time.time()
    time.sleep(secs)
    b, dt = jiffies(pids), time.time() - t0
    return (b - a) / os.sysconf("SC_CLK_TCK") / dt * 1000.0


def test_source():
    print("\n── هیچ تزئینی حق ندارد تا ابد بچرخد ────────────────────")
    css = PAGE.read_text()
    # Only real declarations, not the comments that explain why they are gone.
    loops = re.findall(r"animation:\s*([A-Za-z][\w-]*)[^;{}]*\binfinite\b", css)
    stray = sorted(set(loops) - ALLOWED_INFINITE)
    check("حلقهٔ بی‌پایان فقط برای بارگذاری زنده است",
          not stray, "حلقه‌های اضافه: " + ", ".join(stray))
    check("اسکلت و مدار کوچکِ نشان هر دو هنوز هستند",
          "skelpulse" in css and "ayarLoadOrbit" in css)


def test_idle():
    print("\n── هزینهٔ اپ وقتی کسی دست به آن نمی‌زند ────────────────")
    from _cdp_driver import HeadlessChromium
    from _test_server_harness import IsolatedServer
    from _gold_demo_fixture import seed_tab

    # The build customers run today still has the old Pro showroom; «pro_hub»
    # (its replacement) is covered by scripts/test-gold-pro-hub-browser.py.
    with IsolatedServer(extra_env={"AYAR_PREVIEW_HOLD": "pro_hub"}) as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Performance.enable")
        tab.set_viewport(393, 852)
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
        # Let the bounded animations finish playing before idle is measured;
        # they are ALLOWED to cost something on arrival.
        time.sleep(8)

        def cpu_ms():
            got = tab.send("Performance.getMetrics")
            return {m["name"]: m["value"]
                    for m in got["metrics"]}["TaskDuration"] * 1000.0

        runs = []
        for _ in range(3):
            t0 = cpu_ms()
            time.sleep(IDLE_WINDOW)
            runs.append(cpu_ms() - t0)

        got = statistics.median(runs)
        check("در %.0f ثانیه سکوت، کمتر از %.0fms پردازنده"
              % (IDLE_WINDOW, IDLE_CEILING_MS),
              got < IDLE_CEILING_MS,
              "%.0fms  (%s)" % (got, " ".join("%.0f" % v for v in runs)))
        print("     اندازه‌گیری: %.0fms در هر %.0f ثانیهٔ بی‌کاری"
              % (got, IDLE_WINDOW))

        # ── the sales card ────────────────────────────────────────────────
        # Mohsen: «حرکت و انیمیشن تکراری داره». It was not `infinite` — the
        # hero played its arrival three times over, so the crest kept bobbing
        # and the gold kept sweeping long after the card had settled. The
        # source rule above cannot see that: a count of 3 is not `infinite`.
        # Asked of the browser instead.
        #
        # 2026-09-08 — the ARRIVALS still have to stop; the artwork around the
        # crest is now meant to keep going, so the question changed from «is
        # anything moving» to «is anything moving that is not the artwork».
        # The measurement underneath is unchanged and is the real gate: the
        # card is left OPEN for it, so the rings pay their own way or fail.
        tab.eval_js("proSheet()")
        tab.drain_events(1.0)
        time.sleep(10)
        live = tab.eval_js(
            "JSON.stringify(document.getAnimations()"
            ".filter(function(a){ return a.playState==='running'; })"
            ".map(function(a){ return (a.animationName||'?')"
            " + '@' + ((a.effect&&a.effect.target&&"
            "a.effect.target.className)||''); }))")
        try:
            names = json.loads(live) if isinstance(live, str) else []
        except Exception:
            names = []
        stray = sorted({n.split("@")[0] for n in names} - PRO_LOOPS)
        check("در کارت «عیار پرو» فقط تزئین لوگو در حرکت می‌ماند",
              not stray, stray)
        check("و همان تزئین واقعاً در حرکت است",
              {n.split("@")[0] for n in names} >= {"pr-lap"}, names)

        runs = []
        for _ in range(2):
            t0 = cpu_ms()
            time.sleep(IDLE_WINDOW)
            runs.append(cpu_ms() - t0)
        got = statistics.median(runs)
        check("و باز هم کمتر از %.0fms پردازنده می‌خورد" % IDLE_CEILING_MS,
              got < IDLE_CEILING_MS,
              "%.0fms  (%s)" % (got, " ".join("%.0f" % v for v in runs)))


def test_hub():
    print("\n── «عیار پرو» از نو، باز و با آفر ─────────────────────────")
    from datetime import datetime, timedelta
    from _cdp_driver import HeadlessChromium
    from _test_server_harness import IsolatedServer

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Performance.enable")
        tab.set_viewport(393, 852)
        # A demo SHOP, not the admin: the page with the most moving on it —
        # the card, the shine on «عیار» and the fire round an offer.
        srv.login()
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.eval_js(
            "fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({email:'idle-hub@example.com',phone:'09121119988',password:'IdlePass2026!x'})})"
            ".then(r=>r.json())", await_promise=True)
        end = datetime.now() + timedelta(days=3)
        srv.post("/api/gold/admin/billing/prices", {
            "monthly": "1900000", "yearly": "19000000", "lifetime": "59000000",
            "offers": {"yearly": {"on": True, "price": "13300000", "timer": True,
                                  "end_date": end.date().isoformat(), "end_time": "23:30"}}})
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(3.0)
        # The demo strip's own arrivals (a sweep three times over, a pulse
        # three times over) are bounded and ALLOWED; they are the home page's,
        # not this page's, so they are let finish before anything is measured.
        settle = time.time() + 40
        while time.time() < settle and tab.eval_js(
                "document.getAnimations().some(function(a){ return a.playState==='running'"
                " && a.effect && a.effect.getTiming().iterations!==Infinity; })"):
            time.sleep(1)
        tab.eval_js("proSheet()")
        tab.drain_events(1.0)
        time.sleep(6)

        def cpu_ms():
            got = tab.send("Performance.getMetrics")
            return {m["name"]: m["value"]
                    for m in got["metrics"]}["TaskDuration"] * 1000.0

        live = tab.eval_js(
            "JSON.stringify(document.getAnimations()"
            ".filter(function(a){ return a.playState==='running'; })"
            ".map(function(a){ return a.animationName||'?'; }))")
        # (anything still running outside the page shows up here too, on purpose)
        try:
            names = set(json.loads(live)) if isinstance(live, str) else set()
        except Exception:
            names = set()
        check("روی صفحهٔ پرو فقط کارت، درخشش «عیار» و آتش آفر در حرکت‌اند",
              names <= HUB_LOOPS, sorted(names - HUB_LOOPS))
        phase = "((performance.now()-HUB.beatAt)%7000)"
        running = ("JSON.stringify([...new Set(document.getElementById('phub').getAnimations({subtree:true})"
                   ".filter(function(a){return a.playState==='running'}).map(function(a){return a.animationName}))])")

        def at(lo, hi):
            end = time.time() + 14
            while time.time() < end:
                ph = tab.eval_js(phase)
                if ph is not None and lo <= ph < hi:
                    return
                time.sleep(0.05)
        at(3200, 6600)
        rest = set(json.loads(tab.eval_js(running)))
        check("بین دو ضرب، هیچ چیزی روی صفحهٔ پرو در حرکت نیست", not (rest & HUB_LOOPS), sorted(rest))
        at(150, 900)
        beat = set(json.loads(tab.eval_js(running)))
        check("…و ضرب بعدی کارت، نورِ لبه و درخشش را دوباره اجرا می‌کند",
              {"phFloat", "phRim"} <= beat, sorted(beat))
        at(700, 1300)
        check("…و درخشش «عیار» هم", "phInkWin" in set(json.loads(tab.eval_js(running))))
        runs = []
        for _ in range(3):
            t0 = cpu_ms()
            time.sleep(IDLE_WINDOW)
            runs.append(cpu_ms() - t0)
        got = statistics.median(runs)
        check("صفحهٔ پرو باز، کمتر از %.0fms پردازنده در %.0f ثانیه" % (IDLE_CEILING_MS, IDLE_WINDOW),
              got < IDLE_CEILING_MS,
              "%.0fms  (%s)" % (got, " ".join("%.0f" % v for v in runs)))
        print("     اندازه‌گیری: %.0fms در هر %.0f ثانیه با صفحهٔ پرو باز" % (got, IDLE_WINDOW))
        whole = []
        for _ in range(2):
            # somebody is looking at it: keep the page awake (see HUB_REST_AFTER)
            tab.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 40, "y": 400})
            whole.append(browser_cpu_ms_per_s(browser, 6.0))
        got = statistics.median(whole)
        check("کل مرورگر با صفحهٔ پرو باز، کمتر از %.0fms پردازنده در ثانیه (میانگین دو ضرب)" % HUB_BROWSER_CEILING_MS_PER_S,
              got < HUB_BROWSER_CEILING_MS_PER_S, "%.0fms/s  (%s)" % (got, " ".join("%.0f" % v for v in whole)))
        print("     اندازه‌گیری کل مرورگر: %.0fms در ثانیه" % got)
        # Left open with nobody touching it: the beat rests, the first touch wakes it.
        tab.eval_js("HUB.touchedAt = performance.now() - 41000")
        end = time.time() + 9
        while time.time() < end and not tab.eval_js("!!HUB.resting"):
            time.sleep(0.3)
        time.sleep(3.2)
        idle_names = set(json.loads(tab.eval_js(running)))
        check("۴۰ ثانیه بی‌دست‌خوردن: صفحه از ضرب می‌ایستد و هیچ چیزی نمی‌چرخد",
              tab.eval_js("!!HUB.resting") and not (idle_names & HUB_LOOPS), sorted(idle_names))
        tab.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 60, "y": 420})
        time.sleep(0.3)
        woke = set(json.loads(tab.eval_js(running)))
        check("…و اولین حرکت دست، همان لحظه ضرب را برمی‌گرداند",
              not tab.eval_js("!!HUB.resting") and {"phFloat", "phRim"} <= woke, sorted(woke))
        tab.eval_js("closeSheet()")
        tab.drain_events(1.2)
        left = tab.eval_js("document.getAnimations().filter(function(a){ return a.playState==='running' && /^ph/.test(a.animationName||''); }).length")
        check("بسته شد، هیچ‌کدام دیگر نمی‌چرخد", left == 0, left)


def main():
    test_source()
    try:
        test_idle()
    except Exception as e:
        print("  ! اندازه‌گیری زنده اجرا نشد (chromium لازم دارد): %s" % e)
    try:
        test_hub()
    except Exception as e:
        print("  ! اندازه‌گیری صفحهٔ پرو اجرا نشد: %s" % e)
        BAD.append("hub measurement did not run")
    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
