#!/usr/bin/env python3
"""«چه چیزی معامله می‌شود» — همه‌اش دیده می‌شود، و پولی فقط چهارتا دارد.

Two reports from Mohsen, one screen:

  • «در بخش خرید و فروش پولی گزینه‌های جنس و مصنوع، شکسته و آبشده حذف شود».
    پولی means nothing is handed over — only the two books move — so naming
    WHICH ring or WHICH bar answers a question the deal does not ask;
  • «گاهی منوی دارایی‌ها باز نمی‌شود … عوض منو یه کادر خالی هست که با اسکرول
    افقی ممکنه یه لحظه درست بشه اما باز خراب می‌شه». Measured: the strip was
    361px wide and its seven buttons 474px, so two of them sat entirely
    outside the scrollport and one half in it — reachable only by dragging
    the row, and every tap rebuilds the form and puts that scroll back to
    zero. It wraps now; there is no scroll position left to lose.

Every number here is read off the laid-out page, at three widths including a
small phone, because «fits» is a measurement and not an opinion.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-trade-strip.py
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

WIDTHS = [320, 393, 430]
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


STRIP = """
(function(){
  var seg = document.querySelector('#sheetbody .seg');
  if(!seg) return null;
  var box = seg.getBoundingClientRect();
  var out = [];
  Array.prototype.forEach.call(seg.children, function(b){
    var r = b.getBoundingClientRect();
    out.push({trade: b.getAttribute('data-trade'),
              on: b.classList.contains('on'),
              wholly: r.left >= box.left - 0.6 && r.right <= box.right + 0.6
                      && r.top >= box.top - 0.6 && r.bottom <= box.bottom + 0.6,
              w: Math.round(r.width)});
  });
  return {items: out, boxW: Math.round(box.width),
          scrollW: seg.scrollWidth, clientW: seg.clientWidth};
})()
"""


def strip(tab):
    return tab.eval_js(STRIP)


def main():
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

        # ── پولی: چهار گزینه، نه هفت‌تا ─────────────────────────────────
        print("\n── خرید و فروش پولی: جنس و شکسته و آبشده نیست ──────────")
        for kind, fa in (("buy", "خرید پولی"), ("sell", "فروش پولی")):
            tab.eval_js("closeSheet()")
            tab.drain_events(0.5)
            tab.eval_js("txnSheet(%r,%d,null,'',{cash:true})" % (kind, cid))
            tab.drain_events(1.3)
            got = strip(tab)
            trades = [i["trade"] for i in (got or {}).get("items", [])]
            check("%s فقط طلا/سکه/ارز/نقره را می‌دهد" % fa,
                  trades == ["gold", "coin", "currency", "silver"], trades)
            check("%s روی «طلا» باز می‌شود" % fa,
                  tab.eval_js("document.getElementById('t_trade').value")
                  == "gold")
            # and the form it built really is a پولی one
            check("%s هیچ جعبهٔ «کدام قطعه» ندارد" % fa,
                  not tab.eval_js("!!document.getElementById('t_item')"))

        # A piece is still compulsory in the half where goods DO move.
        print("\n── و در نیمهٔ جنس‌دار، هر هفت‌تا سر جایشان ───────────────")
        tab.eval_js("closeSheet()")
        tab.drain_events(0.5)
        tab.eval_js("txnSheet('buy',%d,null,'',{cash:false})" % cid)
        tab.drain_events(1.3)
        got = strip(tab)
        trades = [i["trade"] for i in (got or {}).get("items", [])]
        check("خرید جنس‌دار همچنان هفت گزینه دارد",
              trades == ["item", "scrap", "melted", "gold", "coin",
                         "currency", "silver"], trades)
        check("و روی «جنس و مصنوع» باز می‌شود",
              tab.eval_js("document.getElementById('t_trade').value") == "item")
        check("و «کدام قطعه» را می‌پرسد",
              tab.eval_js("!!document.getElementById('t_item')"))

        # ── هیچ دکمه‌ای بیرون از کادر نمی‌ماند ──────────────────────────
        print("\n── هیچ گزینه‌ای بیرون از کادر نمی‌ماند ─────────────────")
        for w in WIDTHS:
            tab.set_viewport(w, 852)
            tab.drain_events(0.5)
            for kind, cash, fa in (("buy", "false", "جنس‌دار"),
                                   ("buy", "true", "پولی"),
                                   ("gold_in", "false", "ورود جنس")):
                tab.eval_js("closeSheet()")
                tab.drain_events(0.45)
                tab.eval_js("txnSheet(%r,%d,null,'',{cash:%s})"
                            % (kind, cid, cash))
                tab.drain_events(1.2)
                got = strip(tab)
                if not got:
                    check("%dpx / %s — نوار هست" % (w, fa), False, "no strip")
                    continue
                hidden = [i["trade"] for i in got["items"] if not i["wholly"]]
                check("%dpx / %s — هر %d گزینه کامل دیده می‌شود"
                      % (w, fa, len(got["items"])), not hidden, hidden)
                check("%dpx / %s — نوار اسکرول افقی ندارد" % (w, fa),
                      got["scrollW"] <= got["clientW"] + 1,
                      (got["scrollW"], got["clientW"]))

        tab.set_viewport(393, 852)
        tab.drain_events(0.4)

        # ── یک تلاشِ ناموفق، شانسِ فرم را نمی‌سوزاند ────────────────────
        print("\n── کارتی که فقط اسکلت بماند، دیگر نداریم ───────────────")
        # `openDeferredSheet` builds the real form when the card's entrance
        # has finished. That attempt is allowed to BAIL — a card that is
        # momentarily on its way down answers «not up» — and the bail used to
        # count as the one attempt, so the fallback returned immediately and
        # the form was never built at all. The card then stood there as a
        # skeleton: «گاهی اوقات … عوض منو یه کادر خالی هست».
        tab.eval_js("closeSheet()")
        tab.drain_events(0.7)
        first = tab.eval_js("""
          (function(){
            window.__built = 0;
            openDeferredSheet('آزمایش', function(){
              window.__built++;
              /* A real build REPLACES the skeleton; this stands in for one. */
              document.getElementById('sheetbody').innerHTML =
                '<div id="__probe">ok</div>';
            });
            SH.closing = 1;                         // «still going down»
            var pn = sheetEls().pn;
            pn.dispatchEvent(new TransitionEvent('transitionend',
                             {propertyName:'transform'}));
            return window.__built;
          })()""")
        check("تلاشِ اول، وقتی کارت هنوز بالا نیست، چیزی نمی‌سازد", first == 0,
              first)
        tab.drain_events(0.9)
        tab.eval_js("SH.closing = 0")
        tab.drain_events(1.4)
        built = tab.eval_js("window.__built")
        check("ولی فرم بعدش ساخته می‌شود (نه یک اسکلتِ همیشگی)", built == 1,
              built)
        skeleton_left = tab.eval_js(
            "!!document.querySelector('#sheetbody .sheet-skeleton')")
        check("و اسکلتی روی کارت باقی نمی‌ماند",
              not skeleton_left and tab.eval_js("!!document.getElementById('__probe')"))

        # ── ردیف‌های قدیمی دست نخورده باز می‌شوند ───────────────────────
        print("\n── ثبت‌های قدیمیِ پولیِ «جنس» همان‌طور باز می‌شوند ───────")
        old = tab.eval_js("""
          (function(){
            var t = (S.data.txns||[]).filter(function(x){
              return (x.kind==='buy'||x.kind==='sell') && !x.delivered; });
            if(!t.length) return null;
            var row = t[0];
            row.trade = 'item';           // as an older build would have saved it
            return row.id;
          })()""")
        if old:
            tab.eval_js("closeSheet()")
            tab.drain_events(0.5)
            tab.eval_js("editTxn(%d)" % old)
            tab.drain_events(1.4)
            check("ویرایش یک ردیف پولیِ «جنس»، آن را به «طلا» تبدیل نمی‌کند",
                  tab.eval_js("document.getElementById('t_trade').value")
                  == "item",
                  tab.eval_js("document.getElementById('t_trade').value"))
        else:
            check("یک ردیف پولی برای آزمایش پیدا شد", False, "no cash row")

    print("\n" + ("همه‌چیز درست است ✓" if not BAD
                  else "%d ایراد: %s" % (len(BAD), " | ".join(BAD))))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
