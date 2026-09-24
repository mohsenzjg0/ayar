#!/usr/bin/env python3
"""Photograph the seven changes of 2026-09-07, so they can be LOOKED at.

Every one of them is an eye question that no assertion settles: whether the
sticker fills the empty chat panel or floats in it, whether the red «پاک کردن»
reads as a button rather than as a second heading, whether the announcement
really has no way out but «متوجه شدم», whether four stone rows look like four
stones, and whether «عیار برداشت» sits where a shopkeeper's thumb expects it.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-2026-09-07.py [outdir]
"""
import base64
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
O = 0
sys.path.insert(0, "/opt/mohsen-app/scripts")
import _gold_demo_fixture
_gold_demo_fixture.seed(O)
c = gold_shop.db(); now = gold_shop.now_iso()
# Two stones and a coin that is taken below its own عیار — the two shapes the
# day's work is about.
for name, code, price in (("زمرد", "Z1", 3_000_000), ("برلیان", "B1", 5_000_000),
                          ("یاقوت", "Y1", 900_000)):
    gold_shop.save_item(O, {"name": name, "cls": "gem", "code": code,
                            "unit_price": price, "measure_unit": "ct",
                            "opening_qty": 20, "opening_unit": "ct"})
gold_shop.save_item(O, {"name": "پارسیان ۱ گرمی", "cls": "coin",
                        "weight": 1.0, "purity": 750, "count": 12,
                        "unit_price": 8_000_000})
c.commit()
print("seeded")
"""

FAKE_CHAT = """
AI.ready = true;
AI.chat = [{ question:'دیروز به حاج رضا چی فروختم؟',
  answer:'دیروز یک النگوی ۱۲٫۵ گرمی به او فروختی، جمعاً ۹۸٬۷۵۰٬۰۰۰ ریال.',
  at:new Date().toISOString(), model:'gemini-3.5-flash-lite', confidence:94,
  numbers:[{label:'وزن',value:'۱۲٫۵'},{label:'مبلغ',value:'۹۸٬۷۵۰٬۰۰۰'}],
  links:[] }];
AI.offer = { op:'add', id:0, kind_fa:'فروش', ready:true, warnings:[],
  customer_name:'حاج رضا امیری', customer_typed:'آقای حاج رضا',
  fields:{ kind:'sell', trade:'item', customer_id:%d, day:'2026-09-07',
           weight:3, purity:750, rate:7100000, wage_kind:'pct', wage_val:8 } };
AI._shownCount = null;
render();
"""


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else "/tmp/gold-0907-shots")
    out.mkdir(parents=True, exist_ok=True)

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir),
                   GOLD_RATE_ONLINE="0")
        got = subprocess.run([sys.executable, "-c", SEED], cwd="/opt/mohsen-app",
                             env=env, capture_output=True, text=True)
        if "seeded" not in got.stdout:
            raise SystemExit("seed failed: " + (got.stderr or "")[-1200:])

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
        tab.drain_events(2.2)

        def shot(name, js="", wait=1.0):
            if js:
                tab.eval_js(js)
            tab.drain_events(wait)
            path = out / (name + ".png")
            path.write_bytes(base64.b64decode(tab.screenshot_png_b64()))
            print("  ▸", path)

        cid = tab.eval_js("(S.data.customers[0]||{}).id || 0")
        if isinstance(cid, dict):
            cid = (cid.get("result") or {}).get("value") or 0
        cid = int(cid or 0)

        # ── ۷.۲ the sticker, and ۷.۱ the red «پاک کردن» ──────────────────
        # `#stage` is the scroller on this app, not the window — see the
        # note beside `body.sheeting #stage` in gold.html — so a
        # `scrollIntoView` on the panel moves nothing at all.
        SCROLL = ("var st=document.getElementById('stage');"
                  "var el=document.querySelector('.ai-ask');"
                  "if(st&&el) st.scrollTop = el.offsetTop - 40;")
        # The whole AI tab in one frame: `#stage` is the scroller here, and
        # a tall viewport photographs the panel without having to drive it.
        tab.set_viewport(390, 2200)
        tab.drain_events(0.5)
        shot("01-ai-empty", "S.view='ai';AI.chat=[];AI.offer=null;"
                            "AI._shownCount=null;render();" + SCROLL, 2.0)
        shot("02-ai-empty-light",
             "localStorage.setItem('goldTheme','light');"
             "applyTheme('light',false);render();" + SCROLL, 1.2)
        tab.eval_js("localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);render()")
        # ── ۷.۳ the prepared entry ───────────────────────────────────────
        shot("03-ai-draft", (FAKE_CHAT % cid) + SCROLL, 1.8)
        tab.set_viewport(1280, 1100)
        shot("04-ai-draft-desktop", SCROLL, 1.4)
        tab.set_viewport(390, 844)
        tab.drain_events(0.5)

        # ── ۲ the announcement that has to be acknowledged ───────────────
        shot("05-notice-locked",
             "checkProminentNotifications.call(null);"
             "openLockedSheet('<div class=\"sh-h\">📢 بروزرسانی عیار</div>'"
             "+'<div class=\"card\" style=\"margin-bottom:14px;border:1.5px "
             "solid var(--gold);background:var(--surface2)\">'"
             "+'<div style=\"font-size:13.5px;line-height:1.75;margin-bottom:16px\">"
             "از امروز می‌توانی چند نگین روی یک محصول ثبت کنی، و عیار برداشتِ "
             "سکه را هم خودت تعیین کنی.</div>'"
             "+'<button class=\"btn\" style=\"margin:0\">متوجه شدم</button></div>')",
             1.4)

        # ── ۵ several stones on one entry ────────────────────────────────
        shot("06-gems", "closeSheet(false,true);", 0.9)
        shot("07-gems-form",
             "txnSheet('sell', " + str(cid) + ", null, 'item', {});", 1.6)
        shot("08-gems-three",
             "document.getElementById('t_hasgem').value='1';"
             "document.getElementById('t_hasgem')"
             ".dispatchEvent(new Event('change',{bubbles:true}));"
             "gemAdd(); gemAdd();"
             "document.getElementById('sheetbody').scrollTop=99999;", 1.4)

        # ── ۴ the عیار a coin is taken at ────────────────────────────────
        shot("09-coin", "closeSheet(false,true);", 0.9)
        shot("10-coin-purity",
             "txnSheet('gold_in', " + str(cid) + ", null, 'coin', {});", 1.8)
        shot("11-coin-740",
             "var p=document.getElementById('t_p'); p.value='740';"
             "p.dispatchEvent(new Event('input',{bubbles:true}));"
             "var c=document.getElementById('t_c'); c.value='3';"
             "c.dispatchEvent(new Event('input',{bubbles:true}));", 1.2)

        note = tab.eval_js(
            "JSON.stringify({note:(document.getElementById('t_coin750')||{})"
            ".textContent, p:(document.getElementById('t_p')||{}).value,"
            "real:(document.getElementById('t_preal')||{}).value})")
        print("  coin:", note)

        # ── ۶ the amount that stays the amount ───────────────────────────
        shot("12-amount", "closeSheet(false,true);", 0.9)
        tab.eval_js("txnSheet('buy', " + str(cid) + ", null, 'melted', {cash:true});")
        tab.drain_events(1.6)
        shot("13-amount-typed",
             "var a=document.getElementById('t_amt'); a.value='5000000';"
             "a.dispatchEvent(new Event('input',{bubbles:true}));"
             "var m=document.getElementById('t_mes'); m.value='102000000';"
             "m.dispatchEvent(new Event('input',{bubbles:true}));", 1.4)
        boxes = tab.eval_js(
            "JSON.stringify({amt:(document.getElementById('t_amt')||{}).value,"
            "w:(document.getElementById('t_w')||{}).value,"
            "mes:(document.getElementById('t_mes')||{}).value,"
            "total:(document.getElementById('t_total')||{}).value,"
            "calc:(document.querySelector('#t_calc .tot .num')||{}).textContent})")
        print("  boxes:", boxes)

    print("\nنوشته شد در " + str(out))


if __name__ == "__main__":
    main()
