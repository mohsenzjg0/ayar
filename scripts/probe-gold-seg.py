#!/usr/bin/env python3
"""Why the «چه چیزی» strip in a trade form sometimes opens as an empty box.

Mohsen: «گاهی اوقات روی یک دکمه ای که میزنم مثلا روی خرید پولی، گاهی اوقات
منوی دارایی ها باز نمیشه … در واقع عوض منو یه کادر خالی هست که با اسکرول
افقی هم ممکنه یه لحظه درست بشه اما باز خراب میشه».

«گاهی» is the whole problem, so this opens the form many times and reports
the geometry of the strip and of every button in it each time: how wide the
box is, how wide its content is, where it is scrolled to, and how much of
each button is actually inside the box. A button whose whole width sits
outside the scrollport is a button nobody can see.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/probe-gold-seg.py [rounds]
"""
import base64
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

MEASURE = """
(function(){
  var seg = document.querySelector('#sheetbody .seg');
  if(!seg) return {seg:null};
  var box = seg.getBoundingClientRect();
  var btns = [];
  Array.prototype.forEach.call(seg.children, function(b){
    var r = b.getBoundingClientRect();
    var visible = Math.max(0, Math.min(r.right, box.right) -
                              Math.max(r.left, box.left));
    btns.push({t:(b.textContent||'').trim().slice(0,12),
               w:Math.round(r.width), l:Math.round(r.left - box.left),
               seen:Math.round(visible)});
  });
  return {w:Math.round(box.width), h:Math.round(box.height),
          scrollW:seg.scrollWidth, scrollL:Math.round(seg.scrollLeft),
          clientW:seg.clientWidth,
          dir:getComputedStyle(seg).direction,
          n:seg.children.length, btns:btns};
})()
"""


def main():
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    out = pathlib.Path("/tmp/gold-seg-probe")
    out.mkdir(parents=True, exist_ok=True)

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
        tab.drain_events(1.4)
        seed_tab(srv, tab)
        tab.drain_events(2.4)
        cid = tab.eval_js("S.data.customers[0].id")

        bad = 0
        for i in range(rounds):
            # Alternate the two ways the form is reached: from a closed card
            # (a full entrance) and by switching mode inside an open one.
            if i % 2 == 0:
                tab.eval_js("closeSheet()")
                tab.drain_events(0.6)
                tab.eval_js("txnSheet('buy',%d,null,'',{cash:true})" % cid)
            else:
                tab.eval_js("txnSheet('sell',%d,null,'',{cash:true})" % cid)
            tab.drain_events(1.3)
            got = tab.eval_js(MEASURE)
            if not got or not got.get("btns"):
                print("%2d  NO SEG AT ALL  %s" % (i, got))
                bad += 1
                continue
            unseen = [b for b in got["btns"] if b["seen"] < 6]
            flag = "  ✗ %d نامرئی" % len(unseen) if unseen else ""
            print("%2d  box=%dx%d scrollW=%d scrollL=%d dir=%s n=%d%s"
                  % (i, got["w"], got["h"], got["scrollW"], got["scrollL"],
                     got["dir"], got["n"], flag))
            print("      " + " | ".join(
                "%s w%d l%d seen%d" % (b["t"], b["w"], b["l"], b["seen"])
                for b in got["btns"]))
            if unseen:
                bad += 1
                png = base64.b64decode(tab.screenshot_png_b64())
                (out / ("bad-%02d.png" % i)).write_bytes(png)
                print("      ▸", out / ("bad-%02d.png" % i))

        print("\n%d/%d rounds with an invisible button" % (bad, rounds))
    return 0


if __name__ == "__main__":
    sys.exit(main())
