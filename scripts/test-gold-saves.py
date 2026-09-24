#!/usr/bin/env python3
"""Every «ذخیره» in «عیار», pressed for real, and checked against the ledger.

Written after a one-line accident took most of them out at once and nothing
noticed. `var val = el.getAttribute('data-k')` in ONE branch of the app's
single giant click listener shadowed the global `val()` field reader for
EVERY branch of it — `var` is function-scoped — so «جنس جدید» could not be
saved, «ثبت سریع» could not change what was being traded, and the چک، ستون،
نرخ and تنظیمات forms all died the same silent way: an exception thrown
inside a listener, swallowed, no toast, a tap that goes nowhere.

The existing browser suite opens forms and types into them; it never pressed
their save buttons, so it stayed green through all of it. This one presses
them and then asks the SERVER what it has.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-saves.py
"""
import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:400]) if (detail and not cond) else ""))
    return bool(cond)


WATCH = ("window.__errs=[];"
         "window.addEventListener('error',function(e){"
         "  window.__errs.push(String(e.message)+' @'+e.lineno);});"
         "window.addEventListener('unhandledrejection',function(e){"
         "  window.__errs.push('rejected: '+String((e.reason&&e.reason.message)||e.reason));});")


def main():
    print("\n── هر «ذخیره»، واقعاً ذخیره ───────────────────────────────")
    with IsolatedServer() as srv, HeadlessChromium(
            profile_dir=tempfile.mkdtemp(prefix="gold-saves-")) as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js("fetch('/api/login',{method:'POST',"
                    "headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({username:%r,password:%r})})"
                    ".then(r=>r.json())" % (srv.username, srv.password),
                    await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.eval_js("""new Promise(function(resolve, reject){
          var until = Date.now() + 15000;
          (function poll(){
            if(window.S && S.data){ render(); resolve(true); return; }
            if(Date.now() > until){ reject(new Error('app did not load')); return; }
            setTimeout(poll, 50);
          })();
        })""", await_promise=True, timeout=20)
        tab.eval_js("localStorage.setItem('goldFxMotion','off');"
                    "document.documentElement.classList.add('motion-off');"
                    "window.confirm=function(){return true;};" + WATCH)
        tab.drain_events(0.5)

        def ledger():
            return tab.eval_js("api('state').then(function(j){return j.state;})",
                               await_promise=True, timeout=25)

        def click(selector):
            tab.eval_js("(function(){var e=document.querySelector(%s);"
                        "if(e) e.dispatchEvent(new MouseEvent('click',"
                        "{bubbles:true}));})()" % json.dumps(selector))

        def fill(pairs):
            tab.eval_js("(function(){var v=%s;Object.keys(v).forEach(function(k){"
                        "var e=document.getElementById(k); if(!e) return;"
                        "e.value=v[k];"
                        "e.dispatchEvent(new Event('input',{bubbles:true}));"
                        "e.dispatchEvent(new Event('change',{bubbles:true}));});})()"
                        % json.dumps(pairs, ensure_ascii=False))

        def errors():
            return json.loads(tab.eval_js("JSON.stringify(window.__errs)"))

        # A shop with something in it, so every form has something to point at.
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.4)
        seed_tab(srv, tab)
        tab.drain_events(3.0)
        base = ledger()
        check("دفتر آزمایشی پر شد", len(base.get("customers") or []) > 0,
              len(base.get("customers") or []))

        # ── 1. جنس جدید ───────────────────────────────────────────────────
        tab.eval_js("S.view='stock';render()")
        tab.drain_events(0.5)
        click("[data-act=item-sheet]")
        tab.drain_events(1.6)
        check("فرم «جنس جدید» باز می‌شود",
              tab.eval_js("!!document.getElementById('it_name')"))
        fill({"it_name": "انگشتر تست", "it_w": "5.25", "it_c": "1",
              "it_up": "1000000"})
        click("[data-act=save-item]")
        tab.drain_events(1.8)
        names = [i["name"] for i in (ledger().get("items") or [])]
        check("«جنس جدید» ذخیره می‌شود", "انگشتر تست" in names, names[-4:])

        # ── 2. مشتری ─────────────────────────────────────────────────────
        tab.eval_js("closeSheet(false,true);S.view='cust';render()")
        tab.drain_events(0.6)
        click("[data-act=cust-sheet]")
        tab.drain_events(1.4)
        fill({"cu_name": "مشتری تست", "cu_phone": "09120000009"})
        click("[data-act=save-cust]")
        tab.drain_events(1.8)
        names = [c["name"] for c in (ledger().get("customers") or [])]
        check("«مشتری» ذخیره می‌شود", "مشتری تست" in names, names[-4:])

        # ── 3. حساب بانکی ────────────────────────────────────────────────
        tab.eval_js("closeSheet(false,true);S.view='bank';render()")
        tab.drain_events(0.6)
        click("[data-act=bank-sheet]")
        tab.drain_events(1.4)
        fill({"bk_name": "صندوق تست", "bk_open": "500000"})
        click("[data-act=save-bank]")
        tab.drain_events(1.8)
        names = [b["name"] for b in (ledger().get("banks") or [])]
        check("«حساب بانکی» ذخیره می‌شود", "صندوق تست" in names, names[-4:])

        # ── 4. ستونِ خرج ─────────────────────────────────────────────────
        tab.eval_js("closeSheet(false,true);S.view='flow';render()")
        tab.drain_events(0.6)
        click("[data-act=cat-sheet]")
        tab.drain_events(1.4)
        fill({"ct_name": "ستون تست", "ct_icon": "🧾"})
        click("[data-act=save-cat]")
        tab.drain_events(1.8)
        names = [c["name"] for c in (ledger().get("cats") or [])]
        check("«ستون» ذخیره می‌شود", "ستون تست" in names, names[-4:])

        # ── 5. چک ────────────────────────────────────────────────────────
        tab.eval_js("closeSheet(false,true);S.view='home';render();chequeSheet()")
        tab.drain_events(1.4)
        fill({"ch_amt": "2500000", "ch_bank": "بانک تست", "ch_serial": "112233"})
        click("[data-act=save-cheque]")
        tab.drain_events(1.8)
        serials = [c.get("serial") for c in (ledger().get("cheques") or [])]
        check("«چک» ذخیره می‌شود", "112233" in serials, serials[-4:])

        # ── 6. نرخ امروز ─────────────────────────────────────────────────
        tab.eval_js("closeSheet(false,true);S.view='home';render();rateSheet()")
        tab.drain_events(1.4)
        # The two boxes are ONE number: typing a مثقال recomputes the gram
        # beside it (and the other way round), so only one of them is typed.
        fill({"r_gram": "8123456"})
        click("[data-act=save-rate]")
        tab.drain_events(1.8)
        rates = ledger().get("rates") or []
        check("«نرخ امروز» ذخیره می‌شود",
              bool(rates) and round(float(rates[0].get("gram18") or 0)) == 8123456,
              rates[:1])

        # ── 7. تنظیمات ───────────────────────────────────────────────────
        tab.eval_js("closeSheet(false,true);S.view='home';render();settingsSheet()")
        tab.drain_events(1.6)
        fill({"s_name": "زرگری تست"})
        click("[data-act=save-settings]")
        tab.drain_events(1.8)
        check("«تنظیمات» ذخیره می‌شود",
              (ledger().get("settings") or {}).get("shop_name") == "زرگری تست",
              (ledger().get("settings") or {}).get("shop_name"))

        # ── 8. ثبت سریع: عوض کردن جنسِ معامله، و بعد ثبتِ آن ──────────────
        # The strip is its own check because it is what «انتخاب دارایی» IS:
        # every tap on it REBUILDS the form from the fields currently on
        # screen, which is why it was the first thing to die.
        tab.eval_js("closeSheet(false,true);S.view='home';render()")
        tab.drain_events(0.6)
        click(".qa[data-kind=buy]")
        tab.drain_events(1.8)
        check("فرم خرید باز می‌شود",
              tab.eval_js("!!document.querySelector('[data-act=save-txn]')"))
        before = tab.eval_js("(document.getElementById('t_trade')||{}).value")
        for trade in ("coin", "melted", "gold", "item"):
            click("#sheetbody .seg button[data-trade=%s]" % trade)
            tab.drain_events(1.4)
            if not check("انتخاب «%s» در نوار جنس می‌نشیند" % trade,
                         tab.eval_js("(document.getElementById('t_trade')||{}).value")
                         == trade,
                         {"خواسته": trade,
                          "هست": tab.eval_js("(document.getElementById('t_trade')||{}).value"),
                          "از": before, "خطاها": errors()}):
                break

        picked = tab.eval_js("""(function(){
          var sel = document.getElementById('t_item');
          if(!sel) return {e:'no picker'};
          var trigger = gsTrigger(sel);
          if(!trigger) return {e:'no trigger'};
          trigger.click();
          /* Skip the placeholder AND «قطعهٔ تازه» — `new` is a request to
             invent a piece, and the form is right to ask for its name. */
          var opts = document.querySelectorAll('#gspop .gs-opt');
          var real = null;
          for(var i=0;i<opts.length;i++){
            var v = opts[i].getAttribute('data-v');
            if(v && v !== 'new' && Number(v)){ real = opts[i]; break; }
          }
          if(!real) return {e:'no option', n:opts.length};
          var want = real.getAttribute('data-v');
          real.dispatchEvent(new MouseEvent('click',{bubbles:true}));
          return {want:want, got:sel.value,
                  label:(gsTrigger(sel)||{}).textContent};})()""")
        tab.drain_events(0.8)
        check("انتخابِ قطعه از لیستِ جستجو می‌نشیند",
              picked.get("want") and picked.get("want") == picked.get("got"),
              picked)

        txns_before = len(ledger().get("txns") or [])
        fill({"t_w": "3.5", "t_r": "8000000"})
        tab.drain_events(0.6)
        click("[data-act=save-txn]")
        tab.drain_events(2.4)
        txns = ledger().get("txns") or []
        check("و خودِ معامله ثبت می‌شود", len(txns) > txns_before,
              {"قبل": txns_before, "بعد": len(txns),
               "پیام": tab.eval_js("(document.querySelector('.toast')||{}).textContent"),
               "خطاها": errors()})

        check("هیچ دکمه‌ای در راه خطایی نینداخت", not errors(), errors())
        check("هیچ خطای جاوااسکریپتی نداد", not tab.exceptions, tab.exceptions)

    print("\n" + "═" * 62)
    print("  قبول: %-6d رد: %d" % (len(PASS), len(FAIL)))
    for name in FAIL:
        print("   ✗ " + name)
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
