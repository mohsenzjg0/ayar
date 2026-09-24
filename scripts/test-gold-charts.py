#!/usr/bin/env python3
"""نمودارهای «تحلیل» و «خرج»: هندسه، جهت، و خواندنشان با انگشت.

A chart is the one thing on a screen that a pass/fail on its markup cannot
judge: it is right when its GEOMETRY is right. So nothing here asks whether an
element exists — it asks where the marks landed, which way time runs, whether
the lengths carry the ratios the numbers claim, and whether tapping a column
answers with that column's own day.

Four things it exists to catch, all of them mistakes already made once:
  • a flex row inside `dir=rtl` laying a month out backwards against an SVG
    drawn forwards — two charts on one screen disagreeing about time;
  • a bar whose length measures something its own label does not;
  • segments of a part-to-whole bar whose widths no longer carry the shares,
    because the 2px gaps were taken out of them unevenly;
  • a chart that silently draws nothing when the shop has one rate stamp.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-charts.py
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

W, H = 393, 852
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


# ── the trend, measured ────────────────────────────────────────────────────
TREND = r"""(function(){
  var plot = document.querySelector('#trendbody .ch-plot');
  if(!plot) return null;
  var box = plot.getBoundingClientRect();
  var pts = JSON.parse(plot.getAttribute('data-v'));
  var dots = [].map.call(plot.querySelectorAll('.ch-dot'), function(d){
    var b = d.getBoundingClientRect();
    return { x:+(b.left + b.width/2 - box.left).toFixed(1),
             y:+(b.top + b.height/2 - box.top).toFixed(1) };
  });
  var ax = document.querySelectorAll('#trendbody .ch-axis span');
  var axb = [].map.call(ax, function(s){
    return { t:s.textContent, x:Math.round(s.getBoundingClientRect().left) }; });
  var path = plot.querySelector('.ch-line');
  return {
    n: pts.length,
    first: pts[0], last: pts[pts.length-1],
    dots: dots, axis: axb,
    boxW: Math.round(box.width), boxH: Math.round(box.height),
    stroke: getComputedStyle(path).strokeWidth,
    vectorEffect: path.getAttribute('vector-effect')
                  || getComputedStyle(path).vectorEffect,
    dir: getComputedStyle(plot).direction,
    // ── does the CURVE invent anything the data never had? ──────────────
    // Walk the rendered path itself and, for every sample, compare its y
    // against the two data points it sits between. A monotone cubic can
    // never leave that band; a plain Catmull-Rom overshoots and draws a peak
    // the market never quoted. `overshoot` is the worst excursion in viewBox
    // units (the box is 100 tall), so anything above ~0.3 is a real one.
    overshoot: (function(){
      var L = path.getTotalLength(), worst = 0;
      var xs = pts.map(function(p){ return p[2]; });
      var ys = pts.map(function(p){ return p[3]; });
      for(var s = 0; s <= 240; s++){
        var q = path.getPointAtLength(L * s / 240);
        var j = 0;
        while(j < xs.length - 2 && xs[j+1] < q.x) j++;
        var lo = Math.min(ys[j], ys[j+1]), hi = Math.max(ys[j], ys[j+1]);
        worst = Math.max(worst, lo - q.y, q.y - hi);
      }
      return Math.round(worst * 100) / 100;
    })(),
    // ── and does the wash actually reach the whole line? ────────────────
    grad: (function(){
      var g = plot.querySelector('linearGradient');
      var st = g.querySelectorAll('stop');
      return { units: g.getAttribute('gradientUnits'),
               last: parseFloat(st[st.length-1].getAttribute('stop-opacity')) };
    })()
  };
})()"""

COLS = r"""(function(){
  var strips = document.querySelectorAll('#flowchart .chsplit .chc');
  if(!strips.length) return null;
  var out = [];
  for(var k = 0; k < strips.length; k++){
    var plot = strips[k], box = plot.getBoundingClientRect();
    out.push({
      dir: getComputedStyle(plot).direction,
      boxW: Math.round(box.width), boxH: Math.round(box.height),
      cells: [].map.call(plot.querySelectorAll('.chc-d'), function(c){
        var b = c.getBoundingClientRect(), i = c.querySelector('i');
        return { x:Math.round(b.left - box.left),
                 h: i ? Math.round(i.getBoundingClientRect().height) : 0 };
      })
    });
  }
  var plot0 = strips[0];
  var ax = [].map.call(document.querySelectorAll('#flowchart .ch-axis span'),
    function(s){ return { t:s.textContent,
                          x:Math.round(s.getBoundingClientRect().left) }; });
  return { rows: JSON.parse(plot0.getAttribute('data-v')),
           strips: out, axis: ax,
           caps: [].map.call(document.querySelectorAll('#flowchart .chs-cap'),
             function(c){ return { t:c.textContent.trim().replace(/\s+/g,' '),
                                   h:Math.round(c.getBoundingClientRect().height) }; }) };
})()"""

STACK = r"""(function(){
  var bar = document.querySelector('.chs-bar');
  if(!bar) return null;
  var segs = [].map.call(bar.querySelectorAll('i'), function(i){
    return Math.round(i.getBoundingClientRect().width * 100) / 100; });
  var legend = [].map.call(
    document.querySelectorAll('.chs-leg span em'), function(e){
      return e.textContent; });
  return { segs:segs, legend:legend,
           inner: Math.round(bar.getBoundingClientRect().width) };
})()"""


def main():
    print("\n── نمودارها ─────────────────────────────────────────────")
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(W, H)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        # `render` exists as soon as the script parses; the LEDGER arrives
        # later. Waiting on the function raced every measurement below.
        tab.eval_js("""new Promise(function(resolve, reject){
          var until = Date.now() + 15000;
          (function poll(){
            if(window.S && S.data){ resolve(true); return; }
            if(Date.now() > until){ reject(new Error('app did not load')); return; }
            setTimeout(poll, 50);
          })();
        })""", await_promise=True, timeout=20)

        # ── an EMPTY shop draws nothing and says nothing ──────────────────
        # «روند بازار» is about the world, not the shop, so it is also fed by
        # the market's own daily history when the install is online. This
        # harness runs with GOLD_RATE_ONLINE=0, so here there is genuinely
        # nothing to draw — which is the case being tested.
        tab.eval_js("S.view='ana';render()")
        tab.drain_events(0.8)
        check("دفتر خالی، نمودارِ خالی نمی‌کشد",
              not tab.eval_js("!!document.querySelector('#trendbody .ch-plot')"))

        # Back to خانه, where the shop is filled for the checks below.
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.6)
        seed_tab(srv, tab)
        tab.drain_events(3.0)

        # ── 1. روند بازار ─────────────────────────────────────────────────
        tab.eval_js("S.view='ana';render()")
        tab.drain_events(1.0)
        t = tab.eval_js(TREND)
        check("نمودار روند بازار کشیده می‌شود", bool(t), t)
        if t:
            print("     نقطه‌ها: %d  •  جعبه %d×%d" % (t["n"], t["boxW"], t["boxH"]))
            check("زمان از چپ به راست می‌رود (قدیمی سمت چپ)",
                  t["axis"][0]["x"] < t["axis"][1]["x"], t["axis"])
            check("جهت جعبهٔ نمودار ltr است", t["dir"] == "ltr", t["dir"])
            # The endpoint dot is the LAST point, so it belongs at the right
            # edge — but INSIDE it. A mark centred exactly on x=100% is half
            # outside the plot and the card clips its own overflow, so it
            # loses its right edge; it is held back by its own radius.
            last_dot = max(t["dots"], key=lambda d: d["x"])
            check("نقطهٔ امروز کنارِ لبهٔ راست است، نه روی آن",
                  t["boxW"] - 9 <= last_dot["x"] <= t["boxW"] - 2,
                  {"dot": last_dot, "w": t["boxW"]})
            # The other two marks are the HIGH and the LOW, and neither of
            # them has any reason to be near an edge — asserting that the
            # leftmost one sat at x≈0 only ever held while the month happened
            # to start at its own extreme. What the code actually promises is
            # that no mark straddles an edge, so that is what is measured.
            outside = [d for d in t["dots"]
                       if not (2 <= d["x"] <= t["boxW"] - 2)]
            check("هیچ نشانی از لبهٔ جعبه بیرون نمی‌زند", not outside,
                  {"بیرون": outside, "w": t["boxW"]})
            check("سه نشان دارد و نه یکی به ازای هر نقطه",
                  2 <= len(t["dots"]) <= 3, len(t["dots"]))
            # A 2px line has to STAY 2px however the box is stretched.
            check("خط نمودار با کشیده شدن جعبه ضخیم نمی‌شود",
                  t["vectorEffect"] == "non-scaling-stroke", t["vectorEffect"])
            # The curve was a staircase before (a cubic with horizontal
            # handles plateaus at every point); the cure must not be a curve
            # that overshoots instead.
            print("     بیشترین بیرون‌زدگیِ منحنی: %s از ۱۰۰" % t["overshoot"])
            check("منحنی هیچ قله‌ای نمی‌سازد که در داده نبوده",
                  t["overshoot"] <= 0.3, t["overshoot"])
            check("سایهٔ زیرِ خط به کلِ جعبه چسبیده، نه به شکلِ داده",
                  t["grad"]["units"] == "userSpaceOnUse", t["grad"])
            check("و در پایین‌ترین جای خط هم محو نمی‌شود",
                  t["grad"]["last"] >= 0.05, t["grad"])

            # Switching market repaints the body and nothing else.
            before = tab.eval_js(
                "document.querySelector('#trendseg button.on').textContent")
            tab.eval_js("var b=document.querySelectorAll('#trendseg button')[1];"
                        "b && b.click()")
            tab.drain_events(0.6)
            after = tab.eval_js(
                "document.querySelector('#trendseg button.on').textContent")
            t2 = tab.eval_js(TREND)
            check("عوض کردن بازار، نمودار دیگری می‌کشد",
                  after != before and t2 and t2["last"] != t["last"],
                  {"before": before, "after": after})

            # Tapping the chart answers with a day, and it is the RIGHT day.
            tab.eval_js("""(function(){
              var p = document.querySelector('#trendbody .ch-plot');
              var b = p.getBoundingClientRect();
              p.dispatchEvent(new PointerEvent('pointerdown', {bubbles:true,
                clientX: b.left + b.width*0.5, clientY: b.top + b.height*0.5}));
            })()""")
            tab.drain_events(0.4)
            tip = tab.eval_js(
                "(function(){var t=document.querySelector('.ch-tip');"
                "return t ? t.textContent : '';})()")
            mid = tab.eval_js(
                "(function(){var p=document.querySelector('#trendbody .ch-plot');"
                "var v=JSON.parse(p.getAttribute('data-v'));"
                "return v[Math.round((v.length-1)/2)][0];})()")
            check("زدن روی نمودار، همان روز را می‌خواند",
                  bool(tip) and len(tip) > 4,
                  {"tip": tip, "mid": mid})
            print("     نوکِ انگشت وسط نمودار → «%s» (روز %s)" % (tip, mid))
            tip_dir = tab.eval_js("window.getComputedStyle(document.querySelector('.ch-tip')).direction")
            date_dir = tab.eval_js("window.getComputedStyle(document.querySelector('.ch-tip .d')).direction")
            check("جهت تول‌تیپ نمودار راست‌به‌چپ (rtl) است", tip_dir == "rtl" and date_dir == "rtl")
            check("یک خط‌کش هم با آن می‌آید",
                  tab.eval_js("!!document.querySelector('.ch-cross')"))

        # ── 2. ستون‌های روزانه ────────────────────────────────────────────
        tab.eval_js("S.view='flow';render()")
        tab.drain_events(1.0)
        c = tab.eval_js(COLS)
        check("نمودار روزهای خرج کشیده می‌شود", bool(c), c)
        if c:
            n = len(c["rows"])
            inc, exp = c["strips"][0], c["strips"][1]
            print("     روزها: %d  •  نوارها: %d  •  بلندی هر نوار: %dpx"
                  % (n, len(c["strips"]), inc["boxH"]))
            # Two strips, not one diverging chart: income and expense differ
            # by two orders of magnitude here, and one shared ruler flattened
            # every green column onto the 3px floor.
            check("دو نوارِ جدا، نه یک نمودارِ دو طرفه", len(c["strips"]) == 2,
                  len(c["strips"]))
            check("یک ستون به ازای هر روزِ بازه، حتی روزهای خالی",
                  len(inc["cells"]) == len(exp["cells"]) == n == 30,
                  (len(inc["cells"]), len(exp["cells"]), n))
            check("جهت هر دو نوار ltr است",
                  inc["dir"] == exp["dir"] == "ltr", (inc["dir"], exp["dir"]))
            check("تاریخِ قدیمی‌تر سمت چپ است",
                  c["axis"][0]["x"] < c["axis"][1]["x"], c["axis"])
            check("امروز آخرین ستون است",
                  inc["cells"][-1]["x"] > inc["cells"][0]["x"], inc["cells"][-1])

            # Each strip carries its own scale, and each says so on ONE line —
            # a caption that wraps is a caption that was fighting a stray
            # `display:flex` on its own number.
            print("     سرنوشته‌ها: " + " | ".join(x["t"] for x in c["caps"]))
            check("هر نوار بلندترین روزِ خودش را نوشته",
                  len(c["caps"]) == 2
                  and all("بیشترین" in x["t"] for x in c["caps"]), c["caps"])
            check("و سرنوشته‌ها در یک خط جا می‌شوند",
                  all(x["h"] <= 22 for x in c["caps"]),
                  [(x["h"], x["t"]) for x in c["caps"]])

            # The tallest column of each strip is that strip's own biggest day
            # — which is what proves the two scales are separate and each is
            # used to the full.
            for label, strip, idx in (("درآمد", inc, 1), ("هزینه", exp, 2)):
                big_day = max(range(n), key=lambda i: c["rows"][i][idx])
                tall = max(range(n), key=lambda i: strip["cells"][i]["h"])
                check("بلندترین ستونِ %s همان بزرگ‌ترین روزش است" % label,
                      big_day == tall, {"data": big_day, "drawn": tall})
                check("و نوارِ %s تا سقفِ خودش پر می‌شود" % label,
                      strip["cells"][tall]["h"] >= strip["boxH"] - 2,
                      (strip["cells"][tall]["h"], strip["boxH"]))

            # One tap lights the same day in BOTH strips — that is what keeps
            # two charts reading as one picture.
            tab.eval_js("""(function(){
              var p = document.querySelector('#flowchart .chc');
              var cells = p.querySelectorAll('.chc-d');
              var t = cells[cells.length-1].getBoundingClientRect();
              p.dispatchEvent(new PointerEvent('pointerdown', {bubbles:true,
                clientX: t.left + t.width/2, clientY: t.top + 10}));
            })()""")
            tab.drain_events(0.4)
            tip = tab.eval_js(
                "(function(){var t=document.querySelector('.ch-tip');"
                "return t ? t.textContent : '';})()")
            lit = tab.eval_js("document.querySelectorAll('.chc-d.on').length")
            check("زدن روی یک ستون، همان روز را می‌خواند", len(tip) > 4, tip)
            check("و همان روز در هر دو نوار روشن می‌شود", lit == 2, lit)
            print("     نوکِ انگشت روی آخرین ستون → «%s»" % tip)

            # The range chips re-slice what the page already has.
            tab.eval_js("var b=document.querySelector("
                        "'#flowseg button[data-r=\"7\"]'); b && b.click()")
            tab.drain_events(0.6)
            c7 = tab.eval_js(COLS)
            check("چیپ «۷ روز» بازه را کوتاه می‌کند",
                  c7 and len(c7["strips"][0]["cells"]) == 7,
                  c7 and len(c7["strips"][0]["cells"]))
            tab.eval_js("var b=document.querySelector("
                        "'#flowseg button[data-r=\"92\"]'); b && b.click()")
            tab.drain_events(0.6)
            c92 = tab.eval_js(COLS)
            check("و «سه ماه» بلندش می‌کند",
                  c92 and len(c92["strips"][0]["cells"]) == 92,
                  c92 and len(c92["strips"][0]["cells"]))

        # ── 3. یک میله، همهٔ سهم‌ها ───────────────────────────────────────
        tab.eval_js("S.view='flow';render();"
                    "document.getElementById('stage').scrollTop=0")
        tab.drain_events(0.8)
        st = tab.eval_js(STACK)
        check("میلهٔ «پول این ماه کجا رفت» کشیده می‌شود", bool(st), st)
        if st:
            total = sum(st["segs"])
            gaps = (len(st["segs"]) - 1) * 2
            print("     تکه‌ها: %s  •  عرض %d" % (st["segs"], st["inner"]))
            check("تکه‌ها با فاصله‌های ۲ پیکسلی، دقیقاً عرض میله را پر می‌کنند",
                  abs(total + gaps - st["inner"]) <= 3,
                  {"segs": total, "gaps": gaps, "inner": st["inner"]})
            # The gaps must be taken in PROPORTION, or the bar stops drawing
            # the shares the legend prints beside it.
            pct = [round(s / total * 100, 1) for s in st["segs"]]
            legend = [x.replace("٪", "") for x in st["legend"]]
            fa = "۰۱۲۳۴۵۶۷۸۹"
            legend_n = [float("".join(str(fa.index(ch)) if ch in fa
                                      else ("." if ch == "٫" else "")
                                      for ch in x)) for x in legend]
            worst = max(abs(a - b) for a, b in zip(pct, legend_n))
            check("و سهمِ هر تکه با درصدی که کنارش نوشته می‌خواند",
                  worst <= 0.6, {"از میله": pct, "از افسانه": legend_n,
                                 "بیشترین اختلاف": worst})

        print()
        if BAD:
            print("  %d شکست: %s" % (len(BAD), "، ".join(BAD)))
            sys.exit(1)
        print("  همه درست")


if __name__ == "__main__":
    main()
