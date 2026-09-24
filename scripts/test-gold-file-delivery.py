#!/usr/bin/env python3
"""Three buttons, three different things — «چاپ رسید» after 2026-09-06.

Mohsen: «روی "اول ببینمش" می‌زنم دانلود می‌شود، و روی دکمهٔ دانلود می‌زنم اصلاً
دانلود نمی‌شود.» Both halves were one cause: the two buttons shared one
function with a boolean, and inside it the installed-app branch fell through
to the same share/save pair for either value — so «ببینمش» saved a file and
«دانلود» opened a share sheet.

What this pins is the CONTRACT, because that is the part that regressed:
`deliverPdf('view')` opens, `deliverPdf('save')` saves, `deliverPdf('share')`
shares, and no one of them ever performs another's action. The three verbs are
stubbed at their last step — the one a headless browser genuinely cannot do —
and what is asserted is which stub ran.

Needs a real chromium, so run OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-file-delivery.py
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium           # noqa: E402
from _test_server_harness import IsolatedServer, post_as   # noqa: E402
from _gold_demo_fixture import seed_isolated      # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


# Every last step replaced by a recorder, plus a `window.open` that reports
# itself and refuses — the refusal is what an installed app does, and it is
# the branch that used to end in a download.
SPY = """
window.__acts = [];
window.__openReturns = null;
window.saveFile  = function(f){ window.__acts.push(['save', f.name]); };
window.shareFile = function(f){ window.__acts.push(['share', f.name]);
                                return Promise.resolve('shared'); };
window.viewFileInApp = function(f){ window.__acts.push(['view', f.name]); };
window.open = function(u){ window.__acts.push(['open', String(u)]);
                           return window.__openReturns; };
"""

# Wait for the DELIVERY to finish, not for the first thing it records. The
# view fallback logs two acts — the refused `window.open`, then the in-app
# reader once the fetch lands — and any wait built on a quiet period returned
# between them, asserted on half an answer, and left the second act to arrive
# during the next press. `DELIVER.busy` is the real signal: it is set
# synchronously by `deliverPdf` and cleared when the chain ends, and the one
# path that never sets it (a `window.open` that succeeded) is already finished
# by the time the click returns.
WAIT = """(async function(){
  for(var i=0;i<150;i++){
    if(!DELIVER.busy && window.__acts.length){
      await new Promise(function(r){ setTimeout(r,120); });
      if(!DELIVER.busy) return window.__acts;
    }
    await new Promise(function(r){ setTimeout(r,100); });
  }
  return window.__acts;
})()"""


def main():
    with IsolatedServer() as srv:
        srv.login()
        seed_isolated(srv, 0)
        with HeadlessChromium() as browser:
            tab = browser.new_tab()
            tab.enable_all()
            tab.set_viewport(393, 852)
            tab.navigate(srv.base_url + "/login")
            tab.eval_js(
                "fetch('/api/login',{method:'POST',"
                "headers:{'Content-Type':'application/json'},body:%s})"
                ".then(r=>r.json())"
                % json.dumps(json.dumps({"username": srv.username,
                                         "password": srv.password})),
                await_promise=True)
            tab.navigate(srv.base_url + "/apps/gold/")
            for _ in range(60):
                tab.drain_events(0.2)
                if tab.eval_js("typeof window.deliverPdf === 'function'"):
                    break

            cid = tab.eval_js("(S.data.customers[0]||{}).id")
            tab.eval_js("printSheet('customer', %d)" % cid)
            tab.drain_events(1.0)

            print("\n── سه دکمه، سه کار ─────────────────────────────────────")
            check("هر سه دکمه روی فرم چاپ هستند — و «دانلود» می‌گوید دانلود",
                  tab.eval_js("""(function(){
                    var b = document.getElementById('sheetbody');
                    var make = b.querySelector('[data-act=rc-make]');
                    return !!make && !!b.querySelector('[data-act=rc-view]')
                      && make.textContent.indexOf('دانلود') >= 0
                      && make.textContent.indexOf('ساخت') < 0;
                  })()"""),
                  tab.eval_js("(document.querySelector('[data-act=rc-make]')"
                              "||{}).textContent"))

            def press(act, opens):
                tab.eval_js(SPY + ";window.__openReturns = %s;"
                            "window.__acts = []" % opens)
                tab.eval_js("document.querySelector('[data-act=%s]').click()"
                            % act)
                return tab.eval_js(WAIT, await_promise=True, timeout=40) or []

            # A browser that allows the tab: «ببینمش» opens it and stops.
            acts = press("rc-view", "{}")
            check("«اول ببینمش» یک تب باز می‌کند و همان‌جا تمام می‌شود",
                  [a[0] for a in acts] == ["open"], acts)
            check("و آن آدرس inline است، نه پیوست",
                  acts and "inline=1" in acts[0][1], acts)

            # …and one that refuses it — an installed app on some phones. The
            # old code downloaded here. It must READ, not save.
            acts = press("rc-view", "null")
            check("و اگر تب باز نشد، داخل خودِ اپ نشانش می‌دهد — دانلود نمی‌کند",
                  [a[0] for a in acts] == ["open", "view"], acts)

            acts = press("rc-make", "{}")
            check("«دانلود رسید» فقط ذخیره می‌کند — نه تب، نه اشتراک",
                  [a[0] for a in acts] == ["save"], acts)
            check("و نام فایل فارسیِ خودش را دارد",
                  acts and acts[0][1].endswith(".pdf")
                  and any("؀" <= ch <= "ۿ" for ch in acts[0][1]),
                  acts)

            # The share button only exists where the platform can share files;
            # headless chromium cannot, so the button is asked for directly.
            acts = tab.eval_js(SPY + ";window.__acts=[];"
                               "rcpGo('share');") or None
            acts = tab.eval_js(WAIT, await_promise=True, timeout=40) or []
            check("«فرستادن» فقط شیت اشتراک را باز می‌کند — نه دانلود",
                  [a[0] for a in acts] == ["share"], acts)

            print("\n── و همین لایه، «پایان عیار» را هم می‌دهد ──────────────")
            tab.eval_js("closeSheet()")
            tab.drain_events(0.9)
            tab.eval_js("exportSheet()")
            tab.drain_events(0.9)
            tab.eval_js("document.querySelector('[data-act=ex-all]').click()")
            tab.drain_events(0.4)
            tab.eval_js(SPY + ";window.__acts=[]")
            tab.eval_js("document.getElementById('ex_go').click()")
            acts = tab.eval_js(WAIT, await_promise=True, timeout=90) or []
            check("«خروجی بگیر» بدون تب و بدون شیت، مستقیم دانلود می‌کند",
                  [a[0] for a in acts] == ["save"], acts)

            print("\n── هیچ‌کدام ledger را قفل نمی‌کنند ───────────────────")
            check("گرفتن فایل، S.busy را نمی‌گیرد",
                  tab.eval_js("S.busy") in (False, 0, None),
                  tab.eval_js("S.busy"))

    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
