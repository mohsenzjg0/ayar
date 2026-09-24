#!/usr/bin/env python3
"""«حواله‌خوانی» end-to-end, and the «آخرین کارها» sign flip — in a real browser.

Two things landed together in the same pass and both only really show up on
screen, not in the pure-arithmetic suite (test-gold-shop.py already proves the
ledger math for both):

  1. «حواله‌خوانی»: a customer who already holds a balance WITH the shop hands
     part of it to another customer. The sheet, the preview, the save, and the
     arrow direction on the resulting row.
  2. The sign in «آخرین کارها» for the four unambiguous در/خروج kinds
     (دریافت/پرداخت پول، ورود/خروج جنس) now reads as an activity feed — a
     withdrawal prints negative — while فروش/خرید/حواله/تسویه keep the raw
     stored (بدهکار/طلبکار) sign.

Needs a real chromium, so run OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-read-transfer.py
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


# The list on screen sorts by `day`, and the gold day boundary is a Tehran
# BUSINESS day, not the calendar date — a row saved a minute before that
# boundary can legitimately land on what the wall clock still calls «today»'s
# eve. Rather than lean on «the first row in the card is the one I just
# saved», find the exact row this test created (by kind + total, which the
# demo seed's rows never collide with at these amounts) and render IT through
# the real `txnRow()`, so the assertion reads the actual sign logic and
# nothing about list ordering.
def txn_row_html(tab, match_js):
    return tab.eval_js(
        "(function(){var t=S.data.txns.find(function(t){return %s});"
        "return t?txnRow(t):null;})()" % match_js)


def wait_txn_form(tab):
    """The sheet intentionally paints its skeleton before heavy form controls."""
    return tab.eval_js(
        "new Promise(function(resolve,reject){var until=performance.now()+5000;"
        "(function poll(){if(document.getElementById('t_total')||"
        "document.getElementById('t_w'))return resolve(true);"
        "if(performance.now()>until)return reject(new Error('transaction form timeout'));"
        "setTimeout(poll,25);})();})", await_promise=True, timeout=7)


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)

        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)

        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)

        seed_tab(srv, tab)
        tab.drain_events(1.5)
        n_cust = tab.eval_js("S.data.customers.length")
        check("دفتر آزمایشی چند مشتری دارد", n_cust >= 2, n_cust)

        # The retired nightly-close UI must not come back with a state refresh.
        tab.eval_js("S.view='home';render()")
        check("خانه هیچ رابط بستن شب ندارد",
              not tab.eval_js("document.getElementById('app').textContent.includes('بستن شب')"))
        tab.eval_js("S.view='bank';render()")
        check("بخش بانک هم رابط تطبیق شب ندارد",
              not tab.eval_js("document.getElementById('app').textContent.includes('تطبیق')")
              and not tab.eval_js("!!document.querySelector('[data-act=close-sheet-open]')"))

        # ── «آخرین کارها»: دریافت/پرداخت پول ───────────────────────────────
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=money_in]').click()")
        wait_txn_form(tab)
        check("فرم دریافت پول باز می‌شود",
              tab.eval_js("document.getElementById('sheet').classList.contains('open')"))
        tab.eval_js("var e=document.getElementById('t_total');e.value='500000';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.2)
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(0.8)
        row_html = txn_row_html(tab, "t.kind==='money_in'&&t.total===500000") or ""
        check("دریافت پول در «آخرین کارها» با علامت مثبت است",
              "+" in row_html and "−" not in row_html, row_html)
        check("...و سبز (pos)", ' num pos"' in row_html, row_html)

        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=money_out]').click()")
        wait_txn_form(tab)
        tab.eval_js("var e=document.getElementById('t_total');e.value='300000';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.2)
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(0.8)
        row_html = txn_row_html(tab, "t.kind==='money_out'&&t.total===300000") or ""
        check("پرداخت پول در «آخرین کارها» با علامت منفی است",
              "−" in row_html, row_html)
        check("...و قرمز (neg)", ' num neg"' in row_html, row_html)

        # A bank statement is shop-side too, but it uses server `moved`, not
        # the customer-perspective stored `money` field.
        bank_in = tab.eval_js("bankRowLine({id:991,moved:120000,run_money:0,day:'2026-01-01',kind:'money_in',title:'آزمون'})")
        bank_out = tab.eval_js("bankRowLine({id:992,moved:-120000,run_money:0,day:'2026-01-01',kind:'money_out',title:'آزمون'})")
        check("ورودی پول در گردش بانک مثبت و سبز است",
              '+' in bank_in and ' num pos"' in bank_in, bank_in)
        check("خروجی پول در گردش بانک منفی و قرمز است",
              '−' in bank_out and ' num neg"' in bank_out, bank_out)

        # ── «آخرین کارها»: ورود/خروج جنس (وزنی) ─────────────────────────────
        # Since 2026-09-05 ورود و خروج name the piece that moved, so the form
        # is filled the way a shopkeeper fills it: pick the shelf row first.
        piece = tab.eval_js(
            "(S.data.items.filter(function(i){"
            "return (i.cls==='gold'||i.cls==='melted') && !i.archived;"
            "})[0]||{}).id")
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=gold_in]').click()")
        wait_txn_form(tab)
        tab.eval_js("gsSet('t_item', %r)" % str(piece))
        tab.eval_js("var e=document.getElementById('t_w');e.value='10';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.2)
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(0.8)
        row_html = txn_row_html(tab, "t.kind==='gold_in'&&Math.abs(t.weight-10)<0.01") or ""
        check("ورود جنس در «آخرین کارها» با علامت مثبت است",
              "+" in row_html and "گرم" in row_html, row_html)

        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=gold_out]').click()")
        wait_txn_form(tab)
        tab.eval_js("gsSet('t_item', %r)" % str(piece))
        tab.eval_js("var e=document.getElementById('t_w');e.value='4';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.2)
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(0.8)
        row_html = txn_row_html(tab, "t.kind==='gold_out'&&Math.abs(t.weight-4)<0.01") or ""
        check("خروج جنس در «آخرین کارها» با علامت منفی است",
              "−" in row_html and "گرم" in row_html, row_html)

        # مطمئن شو فروش/خرید دست‌نخورده مانده — همان قاعدهٔ قدیمی.
        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-kind=sell]').click()")
        wait_txn_form(tab)
        tab.eval_js("gsSet('t_item', %r)" % str(piece))
        tab.eval_js("var e=document.getElementById('t_w');e.value='2';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.2)
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(0.8)
        row_html = txn_row_html(tab, "t.kind==='sell'&&Math.abs(t.weight-2)<0.01") or ""
        check("فروش دست‌نخورده مانده — علامت مثبت (بدهکار)",
              "+" in row_html, row_html)

        # ── حواله‌خوانی ──────────────────────────────────────────────────
        import json
        names = tab.eval_js(
            "JSON.stringify(S.data.customers.slice(0,2).map(c=>c.id))")
        cid_a, cid_b = json.loads(names)

        def cust_gold(cid):
            return tab.eval_js(
                "(S.data.customers.find(c=>String(c.id)===%r)||{}).gold" % str(cid))

        gold_a_pre = cust_gold(cid_a)
        # اولیِ این دو گیرد ۱۰ گرم طلا تا چیزی برای خواندن داشته باشد.
        tab.eval_js(
            "S.view='home';render();"
            "document.querySelector('[data-kind=gold_in]').click()")
        wait_txn_form(tab)
        tab.eval_js("gsSet('t_cust', %r)" % str(cid_a))
        tab.eval_js("gsSet('t_item', %r)" % str(piece))
        tab.eval_js("var e=document.getElementById('t_w');e.value='10';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.2)
        tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
        tab.drain_events(0.8)

        gold_a_before = cust_gold(cid_a)
        gold_b_before = cust_gold(cid_b)
        check("گرفتنِ ۱۰ گرم، حساب دهنده را طلبکار می‌کند",
              abs(gold_a_before - (gold_a_pre - 10)) < 0.01,
              (gold_a_pre, gold_a_before))

        tab.eval_js("S.view='home';render();"
                    "document.querySelector('[data-act=read-sheet]').click()")
        tab.drain_events(0.15)
        check("شیت حواله‌خوانی باز می‌شود",
              tab.eval_js("document.getElementById('sheet').classList.contains('open')"))
        check("اسکلت حواله‌خوانی پیش از hydrate دیده می‌شود",
              tab.eval_js("!!document.querySelector('#sheetbody .sheet-skeleton')"))
        tab.drain_events(0.8)
        tab.eval_js("gsSet('rd_from', 'cust:%s');gsSet('rd_to', 'cust:%s')"
                    % (cid_a, cid_b))
        tab.eval_js("var e=document.getElementById('rd_g');e.value='2';"
                    "e.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.2)
        prev = tab.eval_js("document.getElementById('rd_prev').textContent")
        check("پیش‌نمایش حواله‌خوانی چیزی نشان می‌دهد", bool(prev.strip()), prev)
        tab.eval_js("document.querySelector('[data-act=save-read]').click()")
        tab.drain_events(0.8)

        gold_a_after = cust_gold(cid_a)
        gold_b_after = cust_gold(cid_b)
        check("حواله‌خوانی حساب دهنده را ۲ گرم سبک‌تر می‌کند",
              abs(gold_a_after - (gold_a_before + 2)) < 0.01,
              (gold_a_before, gold_a_after))
        check("...و گیرنده را ۲ گرم سنگین‌تر",
              abs(gold_b_after - (gold_b_before - 2)) < 0.01,
              (gold_b_before, gold_b_after))

        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.3)
        arrow_row = tab.eval_js(
            "[...document.querySelectorAll('.card .row .t1')]"
            ".map(e=>e.textContent).find(t=>t.indexOf('→')>=0||t.indexOf('←')>=0)")
        check("ردیف حواله‌خوانی یک فلش دارد", bool(arrow_row), arrow_row)

        errs = list(tab.exceptions) + [t for (kind, t) in tab.console_messages
                                       if kind == "error"]
        errs = [e for e in errs if "favicon" not in str(e).lower()]
        check("هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])


if __name__ == "__main__":
    main()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("   ✗ " + f)
    print("═" * 62)
    sys.exit(1 if FAIL else 0)
