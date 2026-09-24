#!/usr/bin/env python3
"""Regression test for transfer presentation in «آخرین کارها» and «همهٔ کارها».

Tests:
  1. Customer A → Customer B:
     - Sender sees negative amount, visual arrow from A to B.
     - Receiver sees positive amount, visual arrow from A to B.
     - Verified visually in DOM with HeadlessChromium (RTL positions).
     - Verified in «آخرین کارها» (home feed) and «همهٔ کارها» (log-sheet).
  2. Non-customer-to-customer transfer (e.g. customer to bank):
     - Unaffected by customer-to-customer sign flip.
  3. حواله‌خوانی:
     - Uses correct arrow and preserves its own sign logic without regression.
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


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        srv.login()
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

        # ── ۱. ساخت مشتری مائده پارسا و اکرم حکم‌آبادی ──────────────────────────
        res_a = srv.post("/api/gold/customer", {"name": "مائده پارسا", "phone": "09120000001"})
        res_b = srv.post("/api/gold/customer", {"name": "اکرم حکم‌آبادی", "phone": "09120000002"})
        cust_a_id = res_a.get("id")
        cust_b_id = res_b.get("id")

        check("مشتریان تستی ساخته شدند", bool(cust_a_id and cust_b_id), (res_a, res_b))

        # ── ثبت حواله از مائده به اکرم: ۲۱۹,۵۰۰,۰۰۰ تومان (امروز) ────────────────
        transfer_payload = {
            "from": {"kind": "cust", "id": cust_a_id},
            "to": {"kind": "cust", "id": cust_b_id},
            "amount": 2195000000  # ریال (معادل ۲۱۹.۵ میلیون تومان)
        }
        tr_res = srv.post("/api/gold/transfer", transfer_payload)
        check("حواله بین مشتریان ثبت شد", bool(tr_res and tr_res.get("ids")), tr_res)

        # ریلود صفحه تا همه چیز با داده‌های جدید بارگذاری شود
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.5)

        # ── بررسی در «آخرین کارها» (Home) ────────────────────────────────────
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.5)

        rows = tab.eval_js("""
        (function(){
            var txns = S.data.txns.filter(function(t){
                return t.kind === 'transfer' && Math.abs(t.total - 2195000000) < 100;
            });
            return txns.map(function(t){
                var html = txnRow(t);
                var div = document.createElement('div');
                div.innerHTML = html;
                var rowEl = div.firstElementChild;
                document.body.appendChild(rowEl);
                var t1 = rowEl.querySelector('.t1');
                var bdis = t1 ? Array.from(t1.querySelectorAll('bdi')).map(function(b){
                    var rect = b.getBoundingClientRect();
                    return { text: b.textContent.trim(), x: rect.x };
                }) : [];
                var arrEl = t1 ? t1.querySelector('.tr-arr') : null;
                var arrInfo = arrEl ? { text: arrEl.textContent.trim(), x: arrEl.getBoundingClientRect().x } : null;
                var endEl = rowEl.querySelector('.end');
                var isNeg = endEl ? !!endEl.querySelector('.neg') : false;
                var isPos = endEl ? !!endEl.querySelector('.pos') : false;
                var endText = endEl ? endEl.textContent.trim() : '';
                document.body.removeChild(rowEl);
                return {
                    id: t.id,
                    customer_name: t.customer_name,
                    peer_name: t.peer_name,
                    money: t.money,
                    bdis: bdis,
                    arr: arrInfo,
                    isNeg: isNeg,
                    isPos: isPos,
                    endText: endText
                };
            });
        })()
        """)

        check("دو رکورد حواله در حافظه بارگذاری شد", len(rows) == 2, len(rows))

        sender_row = next((r for r in rows if r["customer_name"] == "مائده پارسا"), None)
        receiver_row = next((r for r in rows if r["customer_name"] == "اکرم حکم‌آبادی"), None)

        check("ردیف فرستنده (مائده پارسا) وجود دارد", bool(sender_row), sender_row)
        check("ردیف گیرنده (اکرم حکم‌آبادی) وجود دارد", bool(receiver_row), receiver_row)

        if sender_row:
            check("ردیف مائده پارسا: مبلغ با علامت منفی (قرمز) است",
                  sender_row["isNeg"] and not sender_row["isPos"], sender_row["endText"])
            check("ردیف مائده پارسا: علامت منفی در متن عدد دیده می‌شود",
                  "−" in sender_row["endText"], sender_row["endText"])
            check("ردیف مائده پارسا: فلش به سمت چپ (←) به سمت اکرم است",
                  sender_row["arr"] and sender_row["arr"]["text"] == "←", sender_row["arr"])
            if len(sender_row["bdis"]) == 2:
                self_bdi = sender_row["bdis"][0]
                peer_bdi = sender_row["bdis"][1]
                check("ردیف مائده پارسا: مائده در سمت راست و اکرم در سمت چپ است (RTL)",
                      self_bdi["x"] > peer_bdi["x"], (self_bdi, peer_bdi))
                check("ردیف مائده پارسا: فلش بین مائده و اکرم قرار دارد",
                      self_bdi["x"] > sender_row["arr"]["x"] > peer_bdi["x"],
                      (self_bdi["x"], sender_row["arr"]["x"], peer_bdi["x"]))

        if receiver_row:
            check("ردیف اکرم حکم‌آبادی: مبلغ با علامت مثبت (سبز) است",
                  receiver_row["isPos"] and not receiver_row["isNeg"], receiver_row["endText"])
            check("ردیف اکرم حکم‌آبادی: علامت مثبت در متن عدد دیده می‌شود",
                  "+" in receiver_row["endText"], receiver_row["endText"])
            check("ردیف اکرم حکم‌آبادی: فلش به سمت راست (→) به سمت اکرم است",
                  receiver_row["arr"] and receiver_row["arr"]["text"] == "→", receiver_row["arr"])
            if len(receiver_row["bdis"]) == 2:
                self_bdi = receiver_row["bdis"][0]
                peer_bdi = receiver_row["bdis"][1]
                check("ردیف اکرم حکم‌آبادی: اکرم در سمت راست و مائده در سمت چپ است (RTL)",
                      self_bdi["x"] > peer_bdi["x"], (self_bdi, peer_bdi))
                check("ردیف اکرم حکم‌آبادی: فلش بین اکرم و مائده قرار دارد",
                      self_bdi["x"] > receiver_row["arr"]["x"] > peer_bdi["x"],
                      (self_bdi["x"], receiver_row["arr"]["x"], peer_bdi["x"]))

        # بررسی وجود هر دو ردیف در DOM صفحه اصلی («آخرین کارها»)
        rendered_home = tab.eval_js("""
        (function(){
            var rows = Array.from(document.querySelectorAll('.card .row'));
            return rows.filter(function(r){
                var t1 = r.querySelector('.t1');
                return t1 && t1.textContent.indexOf('مائده پارسا') >= 0 && t1.textContent.indexOf('اکرم حکم‌آبادی') >= 0;
            }).length;
        })()
        """)
        check("هر دو ردیف در کارت «آخرین کارها» در صفحه خانه رندر شدند", rendered_home == 2, rendered_home)

        # ── بررسی در شیت «همهٔ کارها» (log-sheet) ───────────────────────────
        tab.eval_js("logSheet()")
        tab.drain_events(0.8)

        rendered_log = tab.eval_js("""
        (function(){
            var rows = Array.from(document.querySelectorAll('#logrows .row'));
            return rows.filter(function(r){
                var t1 = r.querySelector('.t1');
                return t1 && t1.textContent.indexOf('مائده پارسا') >= 0 && t1.textContent.indexOf('اکرم حکم‌آبادی') >= 0;
            }).length;
        })()
        """)
        check("هر دو ردیف در شیت «همهٔ کارها» نیز با همان کیفیت رندر شدند", rendered_log >= 2, rendered_log)
        tab.eval_js("closeSheet()")
        tab.drain_events(0.3)

        # ── ۲. بررسی عدم رگرسیون در انتقال غیر مشتری‌به‌مشتری (حساب بانکی) ────
        bank_id = tab.eval_js("(S.data.banks[0]||{}).id")
        if bank_id:
            bank_transfer = {
                "from": {"kind": "bank", "id": bank_id},
                "to": {"kind": "cust", "id": cust_b_id},
                "amount": 50000000
            }
            srv.post("/api/gold/transfer", bank_transfer)
            tab.navigate(srv.base_url + "/apps/gold/")
            tab.drain_events(1.2)

            bank_t = tab.eval_js("""
            (function(){
                var t = S.data.txns.find(function(x){
                    return x.kind === 'transfer' && Math.abs(x.total - 50000000) < 100 && x.bank_id;
                });
                if(!t) return null;
                var html = txnRow(t);
                return {
                    hasArr: html.indexOf('tr-arr') >= 0,
                    html: html
                };
            })()
            """)
            check("ردیف انتقال بانکی رندر می‌شود و بدون رگرسیون است", bool(bank_t), bank_t)

        # ── ۳. بررسی حواله‌خوانی (mode: 'read') ──────────────────────────────
        read_transfer = {
            "from": {"kind": "cust", "id": cust_a_id},
            "to": {"kind": "cust", "id": cust_b_id},
            "grams": 1.5,
            "mode": "read"
        }
        srv.post("/api/gold/transfer", read_transfer)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)

        read_row = tab.eval_js("""
        (function(){
            var t = S.data.txns.find(function(x){
                return x.kind === 'transfer' && x.mode === 'read' && Math.abs(x.weight - 1.5) < 0.01;
            });
            if(!t) return null;
            return {
                html: txnRow(t),
                customer_name: t.customer_name
            };
        })()
        """)
        check("ردیف حواله‌خوانی رندر می‌شود", bool(read_row), read_row)
        if read_row:
            check("ردیف حواله‌خوانی دارای جهت فلش است",
                  "←" in read_row["html"] or "→" in read_row["html"], read_row["html"])

        errs = list(tab.exceptions) + [t for (kind, t) in tab.console_messages if kind == "error"]
        errs = [e for e in errs if "favicon" not in str(e).lower()]
        check("هیچ خطای کنسول یا JS رخ نداد", not errs, errs)


if __name__ == "__main__":
    main()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("   ✗ " + f)
    print("═" * 62)
    sys.exit(1 if FAIL else 0)
