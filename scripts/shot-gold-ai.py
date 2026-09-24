#!/usr/bin/env python3
"""Photograph «عیار AI», so the screen can be LOOKED at rather than asserted.

The API suite proves the findings are right. It cannot tell you whether three
severity cards in a row read as a briefing or as a panic, whether the question
box looks like something you would type into, or whether an amber warning is
still legible on the light theme. Those are eye questions, so this drives the
real app and writes a PNG per stop.

The model is never called here: the isolated server has no bot and therefore no
keys, which is deliberate — the first shots are exactly what the screen looks
like with Gemini unreachable, and that is the state it must survive. The
model's own output is then injected client-side for the last few frames, so
the answer bubbles can be looked at too without spending a request.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-ai.py [outdir]
"""
import base64
import json
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

SEED = r"""
import os, sys
sys.path.insert(0, "/opt/mohsen-app")
import gold_shop
from datetime import timedelta
O = 0
sys.path.insert(0, "/opt/mohsen-app/scripts")
import _gold_demo_fixture
_gold_demo_fixture.seed(O)
c = gold_shop.db(); T = gold_shop.tehran_today(); now = gold_shop.now_iso()
d = lambda n: (T - timedelta(days=n)).isoformat()
cid = c.execute("SELECT id FROM gs_customer WHERE owner=? LIMIT 1", (O,)).fetchone()["id"]
for dirn, due, status, amt in (("in", d(20), "pending", 180_000_000),
                               ("out", d(-3), "pending", 90_000_000),
                               ("in", d(60), "returned", 55_000_000)):
    c.execute("INSERT INTO gs_cheque(customer_id,dir,amount,due_day,bank_name,"
              "serial,status,created_at,owner) VALUES(?,?,?,?,?,?,?,?,?)",
              (cid, dirn, amt, due, "بانک ملت", "8812", status, now, O))
c.execute("INSERT INTO gs_customer(name,kind,credit_limit,created_at,owner) "
          "VALUES(?,?,?,?,?)", ("حاج رضا امیری", "همکار", 100_000_000, now, O))
old = c.execute("SELECT id FROM gs_customer WHERE owner=? AND name=?",
                (O, "حاج رضا امیری")).fetchone()["id"]
c.execute("INSERT INTO gs_txn(ts,day,kind,customer_id,money,gold,total,title,"
          "created_at,owner) VALUES(?,?,?,?,?,?,?,?,?,?)",
          (now, d(75), "sell", old, 320_000_000, 4.2, 320_000_000, "دستبند", now, O))
c.execute("INSERT INTO gs_item(name,cls,purity,weight,created_at,owner) "
          "VALUES(?,?,?,?,?,?)", ("النگو ۷۵۰", "gold", 750, -12.5, now, O))
c.execute("INSERT INTO gs_bank(name,kind,opening,created_at,owner) "
          "VALUES(?,?,?,?,?)", ("کارت پاسارگاد", "bank", -8_000_000, now, O))
for _ in range(2):
    c.execute("INSERT INTO gs_txn(ts,day,kind,customer_id,money,total,title,"
              "created_at,owner) VALUES(?,?,?,?,?,?,?,?,?)",
              (now, d(2), "buy", cid, -47_000_000, 47_000_000, "خرید آبشده", now, O))
c.commit()
print("seeded")
"""

FAKE = """
AI.ready = true;
AI.brief = { text:'حاج رضا امیری ۲۲۰٬۰۰۰٬۰۰۰ ریال از سقف اعتبارش رد شده و چک '
  + '۱۸۰٬۰۰۰٬۰۰۰ ریالی هم بیست روز از سررسیدش گذشته. کنار اینها یک النگوی '
  + '۱۲٫۵ گرمی موجودی منفی دارد. اول برو سراغ حاج رضا.',
  model:'gemini-3.5-flash-lite', at:new Date().toISOString() };
AI.chat = [{ question:'سرمایه‌ام کجا خوابیده؟',
  answer:'بیشتر سرمایه‌ات، ۵۷٫۴۲ درصد، در طلای موجودی خوابیده و ۱۶٫۹۱ درصد '
    + 'دیگرش در سکه است. نقد و بانک فقط ۹٫۰۸ درصد است.',
  at:new Date().toISOString(), model:'gemini-3.5-flash-lite', confidence:92,
  numbers:[{label:'طلای موجودی',value:'۴٬۴۲۸٬۶۰۰٬۳۵۰'},
           {label:'سکه',value:'۱٬۳۶۳٬۲۳۰٬۸۰۰'},
           {label:'نقد و بانک',value:'۷۳۲٬۳۵۹٬۶۵۶'}],
  links:[] },
 { question:'بدهکاران بالای ۳۰ روز را نشان بده',
  answer:'حاج رضا امیری با ۳۲۰٬۰۰۰٬۰۰۰ ریال و ۴٫۲ گرم ۷۵۰، هفتاد و پنج روز '
    + 'است که بدهکار مانده.',
  at:new Date().toISOString(), model:'gemini-3.5-flash-lite', confidence:96,
  numbers:[{label:'مبلغ',value:'۳۲۰٬۰۰۰٬۰۰۰'},{label:'روز',value:'۷۵'}],
  links:[{kind:'customer',id:%d,label:'حاج رضا امیری',go:'cust'}] }];
render();
"""


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gold-ai-shots")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir),
                   GOLD_RATE_ONLINE="0")
        got = subprocess.run([sys.executable, "-c", SEED], cwd="/opt/mohsen-app",
                             env=env, capture_output=True, text=True)
        if "seeded" not in got.stdout:
            raise SystemExit("seed failed: " + (got.stderr or "")[-800:])

        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})}).then(r=>r.json())"
            % (srv.username, srv.password), await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(2.0)

        def shot(name, js="", wait=1.0, await_promise=False):
            if js:
                tab.eval_js(js, await_promise=await_promise)
            tab.drain_events(wait)
            path = out / (name + ".png")
            path.write_bytes(base64.b64decode(tab.screenshot_png_b64()))
            print("  ▸", path)

        cid = tab.eval_js(
            "(S.data.customers.filter(function(c){"
            "return c.name.indexOf('حاج رضا')===0;})[0]||{}).id || 0")
        if isinstance(cid, dict):
            cid = (cid.get("result") or {}).get("value") or 0
        cid = int(cid or 0)

        # ── the phone, exactly as it arrives with no model reachable ─────
        shot("01-phone-loading", "S.view='ai';AI.loaded=false;render()", 0.35)
        shot("02-phone-pulse", "", 2.2)
        shot("03-phone-sources",
             "document.querySelector('[data-act=ai-src]').click()", 1.0)
        shot("04-phone-more",
             "document.querySelector('[data-act=ai-src]').click();"
             "document.querySelector('[data-act=ai-all]').click()", 1.0)

        # ── and with the model's own words in place ──────────────────────
        tab.eval_js("AI.all=false;AI.open={};" + (FAKE % cid))
        shot("05-phone-answers", "", 1.4)
        shot("06-phone-light",
             "localStorage.setItem('goldTheme','light');"
             "applyTheme('light',false);render()", 1.2)
        tab.eval_js("localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);render()")

        # ── the whole screen in one frame, for reading ───────────────────
        tab.set_viewport(390, 2400)
        tab.drain_events(0.6)
        shot("07-tall-dark", "", 1.2)
        shot("08-tall-light",
             "localStorage.setItem('goldTheme','light');"
             "applyTheme('light',false);render()", 1.2)
        tab.eval_js("localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);render()")

        # ── the desktop rail ─────────────────────────────────────────────
        tab.set_viewport(1280, 1200)
        tab.drain_events(0.6)
        shot("09-desktop", "", 1.2)
        # …and the first impression: the panel before anything is asked, which
        # is the frame most shopkeepers will actually meet.
        shot("09b-desktop-empty", "AI.chat=[];AI._shownCount=null;render()", 1.2)
        tab.eval_js(FAKE % cid)

        # ── and what expired/unauthorized sees ───────────────────────────
        tab.set_viewport(390, 844)
        shot("10-ayar-pro-paywall",
             "S.data.ai.available=false;S.data.session.plan.expired=true;render()", 1.5)

    print("\nنوشته شد در " + str(out))


if __name__ == "__main__":
    main()
