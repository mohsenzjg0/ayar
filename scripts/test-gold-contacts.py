#!/usr/bin/env python3
"""«مشتری‌ها» به شکل مخاطبین: کامپکت، الفبایی، و دو حالت کنار هم.

Mohsen: «بخش مشتری‌ها بهتر است به شکل مخاطبین دربیاید. هر کادر مشتری الکی
فضای خالی زیادی گرفته. الان دو تا حالتِ تسویه‌شده و تسویه‌نشده زیر هم قرار
گرفته‌اند؛ بهتر است کنار هم باشند و حالت کامپکت داشته باشد.»

Three claims, and each of them is a measurement rather than an opinion:
  • the rows are SHORTER than they were — a number, in pixels, with a ceiling;
  • the two states are one segment, not two stacked sections;
  • the names are in Persian alphabetical order, which SQLite's `COLLATE
    NOCASE` cannot give (it is UTF-8 byte order, and every Persian-only
    letter — پ چ ژ گ ک ی — sorts after the whole Arabic block).

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-contacts.py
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
# What a row measured before this change: 85px whether or not the customer
# owed anything. The ceiling is deliberately well under it and well over the
# rendered height, so ordinary typographic drift does not fail the suite but
# a return to the three-line row does.
OPEN_ROW_MAX = 70
FLAT_ROW_MAX = 58
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


SHAPE = r"""(function(){
  var rows = [].map.call(document.querySelectorAll('#custlist .row.cust'),
    function(r){
      return { h: Math.round(r.getBoundingClientRect().height),
               flat: r.classList.contains('flat'),
               name: (r.querySelector('.t1') || {}).firstChild
                     ? r.querySelector('.t1').firstChild.textContent.trim() : '',
               pills: r.querySelectorAll('.pill').length };
    });
  var seg = [].map.call(document.querySelectorAll('#custseg button'),
    function(b){ var x = b.getBoundingClientRect();
      return { t:b.textContent.trim(), x:Math.round(x.left),
               y:Math.round(x.top), on:b.classList.contains('on') }; });
  return { rows: rows, seg: seg,
           heads: [].map.call(document.querySelectorAll('#custlist .alphahead'),
                              function(e){ return e.textContent; }) };
})()"""


def main():
    print("\n── مشتری‌ها، به شکل مخاطبین ──────────────────────────")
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
        # `render` is a function the moment the script parses — long before
        # there is a ledger to render. Waiting on THAT seeded the shop before
        # the page had a session, so the shop never arrived, every customer
        # below was balance-less, and the one check about a customer WITH
        # books had nothing to measure.
        tab.eval_js("""new Promise(function(resolve, reject){
          var until = Date.now() + 15000;
          (function poll(){
            if(window.S && S.data){ resolve(true); return; }
            if(Date.now() > until){ reject(new Error('app did not load')); return; }
            setTimeout(poll, 50);
          })();
        })""", await_promise=True, timeout=20)
        tab.drain_events(0.6)
        check("دفترِ خالی دکمهٔ «داده نمونه» ندارد",
              not tab.eval_js("!!document.querySelector('[data-act=demo]')"))
        seed_tab(srv, tab)
        tab.drain_events(2.8)

        # A phone book, so give it enough names to BE one — and names whose
        # correct order is exactly what byte order gets wrong.
        names = ["یوسفی", "کریمی", "پارسا", "چاوشی", "گلستانی", "احمدی",
                 "آرین", "بهرامی", "زمانی", "ژاله", "شریفی", "مرادی"]
        tab.eval_js("""(async function(){
          var names = %s;
          for(var i=0;i<names.length;i++){
            await fetch('/api/gold/customer', {method:'POST',
              credentials:'same-origin', headers: goldHeaders(),
              body: JSON.stringify({name: names[i], kind:'مشتری'})});
          }
          await api('state').then(render);
        })()""" % json.dumps(names, ensure_ascii=False), await_promise=True)
        tab.drain_events(1.2)
        tab.eval_js("S.view='cust';render()")
        tab.drain_events(1.0)

        # ── the segment: side by side, one row, one of them selected ──────
        s = tab.eval_js(SHAPE)
        check("سه حالت در یک نوار، کنار هم", len(s["seg"]) == 3
              and len({b["y"] for b in s["seg"]}) == 1,
              s["seg"])
        check("و فقط یکی از آن‌ها روشن است",
              sum(1 for b in s["seg"] if b["on"]) == 1, s["seg"])
        print("     نوار: " + " | ".join(b["t"] for b in s["seg"]))

        # ── the rows: shorter than they were ──────────────────────────────
        opens = [r for r in s["rows"] if not r["flat"]]
        flats = [r for r in s["rows"] if r["flat"]]
        # A customer with three books wraps its pills onto a second line and
        # is allowed to; the ceiling is about the ORDINARY row.
        one_line = [r for r in opens if r["pills"] <= 2]
        check("سطرِ حساب‌دار زیر %dپیکسل است" % OPEN_ROW_MAX,
              one_line and max(r["h"] for r in one_line) <= OPEN_ROW_MAX,
              sorted((r["h"], r["name"], r["pills"]) for r in one_line))
        print("     بلندترین سطرِ حساب‌دار: %dpx (قبلاً ۸۵)"
              % (max(r["h"] for r in one_line) if one_line else 0))

        tab.eval_js("var b=document.querySelector("
                    "'#custseg button[data-f=\"done\"]'); b && b.click()")
        tab.drain_events(0.6)
        s2 = tab.eval_js(SHAPE)
        flats = [r for r in s2["rows"] if r["flat"]]
        check("«تسویه» فهرست دیگری نشان می‌دهد", len(flats) >= 10, len(flats))
        check("و سطرِ تسویه‌شده زیر %dپیکسل است" % FLAT_ROW_MAX,
              flats and max(r["h"] for r in flats) <= FLAT_ROW_MAX,
              sorted((r["h"], r["name"]) for r in flats)[-3:])
        print("     بلندترین سطرِ تسویه‌شده: %dpx"
              % (max(r["h"] for r in flats) if flats else 0))

        # ── alphabetical, the way a Persian phone book is ─────────────────
        got = [r["name"] for r in s2["rows"]]
        want = sorted(got, key=lambda n: _fa_key(n))
        check("نام‌ها به ترتیب الفبای فارسی‌اند", got == want,
              {"هست": got, "باید": want})
        print("     ترتیب: " + "، ".join(got))
        check("و بالای هر دسته، حرفش نوشته شده",
              len(s2["heads"]) >= 6, s2["heads"])
        print("     حرف‌ها: " + " ".join(s2["heads"]))

        # ── search still narrows both the bar and the rows ────────────────
        tab.eval_js("""(function(){
          var q = document.getElementById('q');
          q.value = 'کریمی';
          q.dispatchEvent(new Event('input', {bubbles:true}));
        })()""")
        tab.drain_events(0.6)
        s3 = tab.eval_js(SHAPE)
        check("جست‌وجو، هم سطرها و هم شمارشِ نوار را کم می‌کند",
              len(s3["rows"]) <= 2 and any("۱" in b["t"] for b in s3["seg"]),
              {"rows": [r["name"] for r in s3["rows"]],
               "seg": [b["t"] for b in s3["seg"]]})
        check("و جعبهٔ جست‌وجو با هر حرف بازساخته نمی‌شود",
              tab.eval_js("document.activeElement.id === 'q'"
                          " || document.getElementById('q').value === 'کریمی'"))

        print()
        if BAD:
            print("  %d شکست: %s" % (len(BAD), "، ".join(BAD)))
            sys.exit(1)
        print("  همه درست")


# The Persian alphabet, in the order a phone book uses it. Written out rather
# than derived: no locale on this box orders it, which is exactly why the app
# had to reach for `Intl.Collator('fa')` instead of the server's ORDER BY.
FA_ORDER = "آابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهی"
FOLD = {"أ": "ا", "إ": "ا", "ٱ": "ا", "ة": "ه", "ي": "ی", "ى": "ی", "ك": "ک"}


def _fa_key(name):
    out = []
    for ch in str(name).strip():
        ch = FOLD.get(ch, ch)
        out.append(FA_ORDER.index(ch) if ch in FA_ORDER else 99)
    return out


if __name__ == "__main__":
    main()
