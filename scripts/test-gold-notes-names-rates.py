#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""عیار، ۲۰۲۶-۰۹-۲۴ — چهار ایرادی که محسن گزارش داد، در مرورگر واقعی.

۱. «حواله به حساب دیگر»: عنوانِ «حواله به فلانی» و «بابت» در گردش حساب.
   از ۲۰۲۶-۰۹-۱۴ سرور عنوانِ حواله را خالی ذخیره می‌کرد و گردش حساب هیچ‌وقت
   یادداشت را نشان نمی‌داد. ردیف‌های قدیمیِ بی‌عنوان هم باید درست خوانده شوند.
۲. دریافت/پرداخت جنس: نام کالا در گردش حساب. مرجوعی: بازهٔ دستیِ شمسی
   «از تاریخ … تا تاریخ …» و فقط تحویل‌های همان بازه.
۳. کارت تراز مالی: «طلب‌های من» و «بدهی‌های من».
۴. «اول در فرم ببینمش»: نرخ و مظنهٔ پیش‌نویسِ AI در فرم، و ثبت از همان فرم
   با همان نرخ.

اجرا:  python3 scripts/test-gold-notes-names-rates.py
عکس‌ها: GOLD_SHOT_DIR (پیش‌فرض /tmp/gold-notes-shots)
"""
import base64
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab           # noqa: E402

SHOTS = pathlib.Path(os.environ.get("GOLD_SHOT_DIR", "/tmp/gold-notes-shots"))
SHOTS.mkdir(parents=True, exist_ok=True)
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:400]) if (detail and not cond) else ""))
    return bool(cond)


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        js = lambda e, **k: tab.eval_js(e, **k)
        aw = lambda e, t=15: tab.eval_js(e, await_promise=True, timeout=t)

        def wait(expr, t=8.0):
            end = time.time() + t
            while time.time() < end:
                try:
                    if js("!!(" + expr + ")"):
                        return True
                except Exception:
                    pass
                time.sleep(0.1)
            return False

        def shot(name):
            time.sleep(0.6)
            (SHOTS / (name + ".png")).write_bytes(base64.b64decode(tab.screenshot_png_b64()))

        tab.navigate(srv.base_url + "/login")
        aw("fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},"
           "body:JSON.stringify({username:%r,password:%r})}).then(r=>r.json())"
           % (srv.username, srv.password))
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)
        seed_tab(srv, tab)
        tab.drain_events(1.5)

        cust = json.loads(js("JSON.stringify((S.data.customers||[]).filter(c=>!c.archived).slice(0,2).map(c=>({id:c.id,name:c.name})))"))
        check("دو مشتری برای آزمون هست", len(cust) == 2, cust)
        a, b = cust[0], cust[1]
        NOTE = "بابت اجارهٔ مغازه — مهر ۱۴۰۵"

        print("\n── ۱. حواله: عنوان و «بابت» ──")
        res = json.loads(aw("api('transfer',{from:{kind:'cust',id:%d},to:{kind:'cust',id:%d},"
                            "day:today(),note:%s,amount:7500000}).then(j=>JSON.stringify(j.ids||j),"
                            "e=>JSON.stringify({err:e.message}))" % (a["id"], b["id"], json.dumps(NOTE))))
        check("حواله ثبت شد", isinstance(res, list) and len(res) == 2, res)
        rows = json.loads(aw("api('statement?customer=%d').then(j=>JSON.stringify((j.rows||[]).slice(0,3)))" % a["id"]))
        tr = [r for r in rows if r.get("kind") == "transfer"]
        check("سرور عنوانِ «حواله به …» را نگه داشته",
              tr and tr[0].get("title") == "حواله به " + b["name"], tr[:1])
        check("…و «بابت» را هم", tr and tr[0].get("note") == NOTE, tr[:1])

        js("openCustomer(%d)" % a["id"])
        check("کارت مشتری باز شد", wait("document.querySelector('.row.stmt')", 10))
        first = json.loads(js("JSON.stringify([...document.querySelectorAll('.row.stmt')].slice(0,3).map(r=>({t1:(r.querySelector('.t1')||{}).textContent,note:(r.querySelector('.t2.note')||{}).textContent||''})))"))
        check("گردش حساب: «حواله به %s»" % b["name"],
              any(x["t1"] == "حواله به " + b["name"] for x in first), first)
        check("گردش حساب: «بابت: …» زیر همان حواله",
              any(NOTE in x["note"] for x in first), first)
        js("document.querySelector('.row.stmt').scrollIntoView({block:'start'})")
        shot("1-statement-transfer")
        js("closeSheet()")
        time.sleep(0.4)
        js("openCustomer(%d)" % b["id"])
        wait("document.querySelector('.row.stmt')", 10)
        other = json.loads(js("JSON.stringify([...document.querySelectorAll('.row.stmt')].slice(0,3).map(r=>({t1:(r.querySelector('.t1')||{}).textContent,note:(r.querySelector('.t2.note')||{}).textContent||''})))"))
        check("طرف دیگر: «حواله از %s» با همان «بابت»" % a["name"],
              any(x["t1"] == "حواله از " + a["name"] and NOTE in x["note"] for x in other), other)
        js("closeSheet()")
        time.sleep(0.4)

        # Rows written between 09-14 and today have an EMPTY title.
        named = json.loads(js("JSON.stringify(["
            "rowTitle({kind:'transfer',title:'',peer_label:'علی',money:-5,gold:0,pend:0,customer_id:1}),"
            "rowTitle({kind:'transfer',title:'',peer_label:'علی',money:5,gold:0,pend:0,customer_id:1}),"
            "rowTitle({kind:'transfer',title:'',peer_label:'علی',money:0,gold:-1.5,pend:0,customer_id:1}),"
            "rowTitle({kind:'transfer',title:'',mode:'read',peer_label:'علی',money:5,gold:0,pend:0,customer_id:1}),"
            "rowTitle({kind:'transfer',title:'',peer_label:'علی',money:5,gold:0,pend:0,bank_id:3}),"
            "rowTitle({kind:'transfer',title:'',peer_label:'علی',money:-5,gold:0,pend:0,bank_id:3})])"))
        check("ردیف قدیمیِ بی‌عنوان: فرستنده «حواله به علی»", named[0] == "حواله به علی", named)
        check("ردیف قدیمیِ بی‌عنوان: گیرنده «حواله از علی»", named[1] == "حواله از علی", named)
        check("حوالهٔ وزنی هم جهتش را می‌گیرد", named[2] == "حواله به علی", named)
        check("حواله‌خوانی برعکسِ حواله خوانده می‌شود", named[3] == "حواله‌خوانی به علی", named)
        check("طرفِ بانکی آینه است (پولِ رفته = مثبت)", named[4] == "حواله به علی" and named[5] == "حواله از علی", named)

        print("\n── ۲. دریافت/پرداخت جنس: نام کالا ──")
        item = json.loads(js("JSON.stringify((S.data.items||[]).filter(i=>i.cls==='gold' && !i.archived && i.weight>1)[0]||null)"))
        check("یک کالای ساخته در موجودی هست", bool(item), item)
        body = {"kind": "gold_out", "customer_id": a["id"], "trade": "item",
                "item_id": item["id"], "weight": 1, "purity": item.get("purity") or 750,
                "wage_kind": "pct", "wage_val": 0, "profit_pct": 0, "vat_pct": 0}
        res = json.loads(aw("api('txn',%s).then(j=>JSON.stringify(j.id||j),e=>JSON.stringify({err:e.message}))"
                            % json.dumps(body)))
        check("پرداخت جنس ثبت شد", isinstance(res, int), res)
        js("openCustomer(%d)" % a["id"])
        wait("document.querySelector('.row.stmt')", 10)
        goods = json.loads(js("JSON.stringify([...document.querySelectorAll('.row.stmt')].slice(0,4).map(r=>r.innerText))"))
        check("گردش حساب: نام کالا («%s») روی ردیف پرداخت جنس" % item["name"],
              any(item["name"] in g and "پرداخت جنس" in g for g in goods), goods)
        js("document.querySelector('.row.stmt').scrollIntoView({block:'start'})")
        shot("2-statement-goods")
        js("closeSheet()")
        time.sleep(0.4)
        feed = js("S.view='home';render();[...document.querySelectorAll('.row')].slice(0,12).map(r=>r.innerText).join('\\n')")
        check("آخرین کارها هم نام کالا را دارد", item["name"] in (feed or ""), (feed or "")[:300])
        check("آخرین کارها «بابت» حواله را هم دارد", NOTE in (feed or ""), (feed or "")[:300])

        print("\n── ۲-ب. مرجوعی: بازهٔ شمسی ──")
        js("closeSheet(); txnSheet('gold_in', %d, null, 'item', {mode:'ret_shop'})" % a["id"])
        check("فرم مرجوعی باز شد", wait("document.querySelector('[data-act=return-filter]')", 10))
        js("document.querySelector('[data-act=return-filter][data-filter=custom]').click()")
        check("«تاریخ دستی»: دو انتخاب‌گرِ شمسی", wait("document.getElementById('ret_from_m') && document.getElementById('ret_to_m')", 8))
        check("…و هیچ جعبهٔ تاریخِ میلادیِ مرورگر نیست",
              js("document.querySelectorAll('#sheet input[type=date], .sheet input[type=date], input[type=date]').length") == 0)
        months = js("[...document.getElementById('ret_from_m').options].map(o=>o.textContent).join(',')")
        check("ماه‌ها شمسی‌اند (فروردین…اسفند)", "فروردین" in months and "اسفند" in months, months)
        check("بازه به فارسی زیر دکمه‌ها نوشته شده",
              wait("/تحویل‌های/.test((document.getElementById('ret_range')||{}).textContent||'')", 4),
              js("(document.getElementById('ret_range')||{}).textContent"))
        shot("3-return-range")
        # A range that holds the delivery above, then one that does not.
        js("window.__rq=[];var f0=window.fetch;window.fetch=function(u,o){if(String(u).indexOf('returnable-deliveries')>=0)window.__rq.push(String(u));return f0.apply(this,arguments)}")
        js("var d=document.getElementById('ret_from_y');d.value=String(Number(d.value)-1);d.dispatchEvent(new Event('change',{bubbles:true}))")
        check("تغییر «از تاریخ» دوباره می‌پرسد، با بازهٔ میلادیِ درست به سرور",
              wait("__rq.length>0", 6) and "from=" in js("__rq[__rq.length-1]"), js("__rq"))
        check("…و تحویلِ امروز در این بازه هست",
              wait("RETURN_PICK.rows.some(r=>r.item_id===%d)" % item["id"], 8),
              js("JSON.stringify(RETURN_PICK.rows.map(r=>[r.id,r.day,r.item_name]))"))
        js("var t=document.getElementById('ret_to_y');t.value=String(Number(t.value)-1);t.dispatchEvent(new Event('change',{bubbles:true}))")
        check("بازه‌ای که تحویلی ندارد، فهرستش خالی است",
              wait("RETURN_PICK.rows.length===0", 8),
              js("JSON.stringify(RETURN_PICK.rows.map(r=>[r.id,r.day]))"))
        js("closeSheet()")
        time.sleep(0.4)

        print("\n── ۳. تراز مالی ──")
        js("S.view='home';render();")
        wait("document.querySelector('.balance-tool')", 6)
        labels = js("[...document.querySelectorAll('.balance-metric span')].map(s=>s.textContent).join('|')")
        check("«طلب‌های من» و «بدهی‌های من»", "طلب‌های من" in labels and "بدهی‌های من" in labels, labels)
        check("عنوان‌های قدیمی رفته‌اند", "مشتری‌ها" not in labels, labels)
        js("document.querySelector('.balance-tool').scrollIntoView({block:'center'})")
        shot("4-balance")

        print("\n── ۴. «اول در فرم ببینمش»: نرخ پیش‌نویس ──")
        MES = 423100000
        js("S.view='ai';AI.offer={op:'add',ready:true,kind_fa:'خرید',customer_name:%s,"
           "fields:{kind:'buy',trade:'gold',cash:true,customer_id:%d,weight:10,purity:750,mesghal:%d}};"
           "aiOfferOpen()" % (json.dumps(a["name"]), a["id"], MES))
        check("فرم باز شد", wait("document.getElementById('t_mes') && document.getElementById('t_r')", 10))
        time.sleep(0.4)
        mes_box = js("nval('t_mes')")
        r_box = js("nval('t_r')")
        check("مظنهٔ فرم همان مظنهٔ پیش‌نویس است (%d)" % MES, abs((mes_box or 0) - MES) < 1, mes_box)
        check("نرخ گرم ۷۵۰ = مظنه ÷ ۴٫۳۳۱۸", abs((r_box or 0) - MES / 4.3318) < 1, r_box)
        summ = js("[...document.querySelectorAll('.calc .l')].map(l=>l.innerText).join('|')")
        check("خلاصهٔ فاکتور همان مظنه را می‌گوید، نه ۴۲۳٬۱۰۰٬۰۰۱",
              "۴۲۳,۱۰۰,۰۰۰" in summ or "۴۲۳٬۱۰۰٬۰۰۰" in summ, summ)
        js("document.getElementById('t_mes').scrollIntoView({block:'center'})")
        shot("5-ai-preview-form")
        js("document.querySelector('[data-act=save-txn]').click()")
        time.sleep(2.5)
        # The statement is newest-first: the buy of 10 g just saved from the form.
        saved = json.loads(aw("api('statement?customer=%d').then(j=>JSON.stringify((j.rows||[]).filter(r=>r.kind==='buy'&&Math.abs(r.weight-10)<1e-6)[0]||{}))" % a["id"]))
        check("ثبت از فرمِ پیش‌نمایش انجام شد", bool(saved.get("id")), saved)
        check("ثبت از فرمِ پیش‌نمایش: مظنهٔ ذخیره‌شده همان است",
              abs((saved.get("mesghal") or 0) - MES) < 1, saved)
        check("…و نرخ گرمش هم", abs((saved.get("rate") or 0) - MES / 4.3318) < 2, saved)

        GRAM = 97500000
        js("closeSheet();S.view='ai';AI.offer={op:'add',ready:true,kind_fa:'خرید',"
           "fields:{kind:'buy',trade:'gold',cash:true,customer_id:%d,weight:3,purity:750,rate:%d}};"
           "aiOfferOpen()" % (a["id"], GRAM))
        wait("document.getElementById('t_mes') && nval('t_r')===%d" % GRAM, 10)
        check("پیش‌نویسِ گرمی: نرخ گرم همان است", js("nval('t_r')") == GRAM, js("nval('t_r')"))
        check("…و مظنهٔ کنارش هم همان نرخ است، نه نرخ روز",
              abs((js("nval('t_mes')") or 0) - GRAM * 4.3318) < 1, js("nval('t_mes')"))
        check("…و ثبتِ فرم نرخ گرم را می‌فرستد", js("S.lastRateTouched") == "t_r")
        js("closeSheet()")

        errs = [e for e in tab.exceptions if "ResizeObserver" not in e]
        check("خطای جاوااسکریپت نداشت", not errs, errs[:3])

    print("\nعکس‌ها: %s" % SHOTS)
    print("\n%d PASS, %d FAIL" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  ✗ " + f)
        sys.exit(1)


if __name__ == "__main__":
    main()
