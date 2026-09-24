#!/usr/bin/env python3
"""«نشان عیار پرو» and «خرید عیار پرو» in a real Chromium, on throwaway data.

The worker that mints addresses and reads chains runs beside the bot, which an
isolated server does not start — so this suite plays the worker's part through
`ayar_billing` directly, against the SAME temporary data dir the server uses.

    python3 scripts/test-gold-pro-billing-browser.py [screenshot_dir]

Needs a real chromium: run it outside the tool sandbox.
"""
import base64
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
from datetime import timedelta

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _cdp_driver import HeadlessChromium  # noqa: E402
from _test_server_harness import IsolatedServer, post_as  # noqa: E402

SHOTS = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


def pause(tab, secs):
    """Pump events in short slices: an open invoice polls the server, and one
    long drain would never see a quiet gap to return on."""
    end = time.time() + secs
    while time.time() < end:
        tab.drain_events(0.25)


def until(tab, js, secs=12):
    end = time.time() + secs
    while time.time() < end:
        if tab.eval_js(js):
            return True
        pause(tab, 0.3)
    return False


def shot(tab, name):
    if SHOTS:
        SHOTS.mkdir(parents=True, exist_ok=True)
        data = tab.send("Page.captureScreenshot", {"format": "png"})
        (SHOTS / (name + ".png")).write_bytes(base64.b64decode(data["data"]))


def main():
    # Our own profile dirs, removed at the end: a HeadlessChromium given a
    # profile_dir leaves it behind, and fifteen runs of this suite left 1.9GB
    # in /tmp — enough to trip deploy.sh's disk gate (2026-09-13).
    profiles = [tempfile.mkdtemp(prefix="pro-billing-"), tempfile.mkdtemp(prefix="pro-billing-admin-")]
    try:
        return run(profiles)
    finally:
        for d in profiles:
            shutil.rmtree(d, ignore_errors=True)


def run(profiles):
    # Two browsers, not two tabs: tabs share cookies, and the shop's gold
    # session would answer for the «admin» tab too.
    # The build customers run today still has the old Pro showroom; «pro_hub»
    # (its replacement) is covered by scripts/test-gold-pro-hub-browser.py.
    with IsolatedServer(extra_env={"AYAR_PREVIEW_HOLD": "pro_hub"}) as srv, \
            HeadlessChromium(profile_dir=profiles[0]) as browser, \
            HeadlessChromium(profile_dir=profiles[1]) as admin_browser:
        # The worker's half runs in THIS process, on the server's own files.
        os.environ["MOHSEN_BASE_DIR"] = str(srv.tmp_dir)
        import gold_shop
        import ayar_billing as B
        assert B.db_path().startswith(str(srv.tmp_dir)), B.db_path()
        srv.login()
        tab = browser.new_tab()
        tab.enable_all()
        tab.send("Emulation.setDeviceMetricsOverride",
                 {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.eval_js("fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({email:'buyer@example.com',phone:'09121112233',password:'BuyerPass2026!x'})}).then(r=>r.json())",
                    await_promise=True)
        users = srv.get("/api/gold/state")["state"]["admin"]["users"]
        uid = [u for u in users if u["email"] == "buyer@example.com"][0]["id"]

        def plan(body):
            r = srv.post("/api/gold/admin/user/plan", dict(body, id=uid))
            assert r.get("ok"), r

        def refresh():
            tab.eval_js("api('state').then(()=>render())", await_promise=True)
            pause(tab, 1.2)

        tab.navigate(srv.base_url + "/apps/gold/")
        until(tab, "!!(window.S&&S.data)")
        pause(tab, 1.5)
        check("a demo shop has no Pro badge", tab.eval_js("document.getElementById('proBadge').hidden"))
        check("…and keeps its countdown strip", tab.eval_js("!!document.querySelector('.planbar .plaque b')"))

        # ── the badge ───────────────────────────────────────────────────
        plan({"plan": "pro", "days": 25})
        refresh()
        check("a pro shop gets the badge", tab.eval_js(
            "(()=>{const b=document.getElementById('proBadge');return !b.hidden && b.classList.contains('pro')})()"))
        check("…and no day count anywhere on the home screen", tab.eval_js(
            "!document.querySelector('.planbar') && !document.getElementById('app').textContent.includes('روز مانده')"))
        tab.eval_js("api('settings',{shop_name:'طلا و جواهر فروشی بزرگ محسن'}).then(()=>render())", await_promise=True)
        pause(tab, 1.4)
        geo = tab.eval_js("""(()=>{const b=document.getElementById('proBadge').getBoundingClientRect(),
            n=document.getElementById('shopname').getBoundingClientRect(),
            c=document.getElementById('topctl').getBoundingClientRect();
            return {bl:b.left,br:b.right,nl:n.left,nw:n.width,cr:c.right,cls:document.getElementById('proBadge').className,
                    tight:document.body.classList.contains('pro-tight')}})()""")
        check("on a crowded phone header the badge compacts instead of eating the name",
              "compact" in geo["cls"] and geo["nw"] >= 60, geo)
        tab.eval_js("api('settings',{shop_name:'طلای زیبایی'}).then(()=>render())", await_promise=True)
        pause(tab, 1.2)
        fit = tab.eval_js("""(()=>{const n=document.getElementById('shopname'),r=document.createRange();r.selectNodeContents(n);
            return {text:r.getBoundingClientRect().width, box:n.getBoundingClientRect().width, fs:parseFloat(getComputedStyle(n).fontSize)}})()""")
        check("«طلای زیبایی» is shown whole on a phone: the name shrinks instead of «طلای …»",
              fit["text"] <= fit["box"] + 0.5 and 14 <= fit["fs"] < 27, fit)
        tab.eval_js("api('settings',{shop_name:'طلا و جواهر فروشی بزرگ محسن'}).then(()=>render())", await_promise=True)
        pause(tab, 1.2)
        check("…and never overlaps the name or the buttons",
              geo["br"] <= geo["nl"] + 1 and geo["bl"] >= geo["cr"] - 1, geo)
        shot(tab, "01-header")
        tab.send("Emulation.setDeviceMetricsOverride",
                 {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        pause(tab, 1)
        check("with room (a laptop) the full badge comes back",
              tab.eval_js("!document.getElementById('proBadge').classList.contains('compact') && !document.body.classList.contains('pro-tight')"))
        tab.send("Emulation.setDeviceMetricsOverride",
                 {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        pause(tab, .8)

        tab.eval_js("document.getElementById('proBadge').click()")
        pause(tab, 1.5)
        card = tab.eval_js("document.querySelector('.pro-member') && document.querySelector('.pro-member').textContent")
        # 30 demo days at signup + «پرو، ۲۵ روز» from the console = 55: the
        # console stacks like a purchase once pro_badge is on.
        check("the badge opens the plan card with days and the end date (30 + 25 = 55)",
              card and "روزهای باقی" in card and "اعتبار تا" in card and "۵۵ روز" in card, (card or "")[:200])
        check("…without «همهٔ امکانات عیار باز است…»", card and "همهٔ امکانات" not in card)
        check("…in the dark full-screen showroom", tab.eval_js("document.getElementById('sheet').classList.contains('pro-mode')"))
        shot(tab, "02-plan-card")
        tab.eval_js("closeSheet()")
        pause(tab, .8)

        # the account card agrees
        check("the account card no longer counts days for pro",
              "روز مانده" not in tab.eval_js("accountCard(S.data)"))

        # ≤3 days / expired / lifetime
        today = gold_shop.tehran_today()
        plan({"plan": "pro", "until": (today + timedelta(days=2)).isoformat()})
        refresh()
        check("three days or less: the badge turns and says «۲ روز»", tab.eval_js(
            "(()=>{const b=document.getElementById('proBadge');return b.classList.contains('soon') && b.textContent.includes('۲ روز')})()"))
        plan({"plan": "pro", "until": (today - timedelta(days=1)).isoformat()})
        refresh()
        check("expired: a locked badge and a subscriber's strip", tab.eval_js(
            "document.getElementById('proBadge').classList.contains('over') && !!document.querySelector('.planbar.pro-over')"))
        wrote = tab.eval_js("api('customer',{name:'x'}).then(()=>'ok',e=>e.message)", await_promise=True)
        check("…writes are refused in a subscriber's words, not the demo's",
              "اشتراک عیار پرو تمام شد" in wrote, wrote)
        pause(tab, 1)
        tab.eval_js("closeSheet()")
        pause(tab, .6)
        plan({"plan": "pro", "days": 0})
        refresh()
        check("lifetime: the badge carries ∞", tab.eval_js(
            "(()=>{const b=document.getElementById('proBadge');return b.classList.contains('life') && b.textContent.includes('∞')})()"))
        tab.eval_js("proPlanSheet()")
        pause(tab, 1.4)
        check("the lifetime card says so and offers nothing to buy", tab.eval_js(
            "document.querySelector('.pro-member').textContent.includes('مادام‌العمر') && !document.querySelector('.pro-member .pm-cta')"))
        shot(tab, "03-lifetime")
        tab.eval_js("closeSheet()")
        pause(tab, .6)

        # ── prices and the checkout ─────────────────────────────────────
        plan({"plan": "pro", "until": (today - timedelta(days=1)).isoformat()})
        check("prices save", srv.post("/api/gold/admin/billing/prices",
                                      {"monthly": "1,200,000", "yearly": "12000000", "lifetime": ""}).get("ok"))
        check("card saves", srv.post("/api/gold/admin/billing/card",
                                     {"number": "6037997599423515", "iban": "IR270560611828005118670601",
                                      "holder": "محسن تست", "bank": "ملی"}).get("ok"))
        refresh()
        tab.eval_js("proSheet()")
        pause(tab, 1.2)
        prices = tab.eval_js("[...document.querySelectorAll('.pr-price strong')].map(e=>e.textContent)")
        check("the showroom shows the admin's prices and «به‌زودی» for the unpriced plan",
              prices == ["۱٬۲۰۰٬۰۰۰", "۱۲٬۰۰۰٬۰۰۰", "به‌زودی"], prices)
        tab.eval_js("document.querySelector('input[name=pro-plan][value=lifetime]').click()")
        pause(tab, .3)
        check("an unpriced plan cannot be bought",
              tab.eval_js("document.getElementById('pr-buy').disabled"))
        tab.eval_js("document.querySelector('input[name=pro-plan][value=monthly]').click()")
        pause(tab, .3)
        tab.eval_js("document.getElementById('pr-buy').click()")
        pause(tab, 1.2)
        check("an EXPIRED shop reaches the checkout (the lock never blocks paying)",
              tab.eval_js("!!document.querySelector('.pro-checkout')"))
        tab.eval_js("document.querySelector('[data-act=bill-method][data-v=crypto]').click()")
        pause(tab, .4)
        tiles = tab.eval_js("[...document.querySelectorAll('.co-asset b')].map(e=>e.textContent)")
        check("six assets, the two stablecoins first and recommended",
              tiles == ["USDT", "USDC", "LTC", "SOL", "TON", "TRX"]
              and tab.eval_js("document.querySelectorAll('.co-rec').length") == 2, tiles)
        check("no asset chosen → no invoice button", tab.eval_js("document.querySelector('[data-act=bill-create]').disabled"))
        check("the checkout no longer explains the dollar price or the exchange fee",
              "کارمزد" not in tab.eval_js("document.querySelector('.pro-checkout').textContent")
              and "۳۰ دقیقه" not in tab.eval_js("document.querySelector('.pro-checkout').textContent"))
        tab.eval_js("document.querySelector('[data-act=bill-asset][data-v=usdt_bep20]').click()")
        pause(tab, .3)
        tab.eval_js("document.querySelector('[data-act=bill-create]').click()")
        check("the invoice opens waiting for its address",
              until(tab, "!!document.querySelector('.iv-status.s-creating')"))
        inv_id = B.db().execute("SELECT id FROM bl_invoice ORDER BY id DESC LIMIT 1").fetchone()["id"]
        B.quote_invoice(inv_id, "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", 1, 150000, 1)
        check("the worker's quote appears by itself: 8 USDT and the address",
              until(tab, "!!document.querySelector('.iv-amount') && document.querySelector('.iv-amount').textContent.includes('8 USDT')", 15))
        check("amount and address each have a copy button",
              tab.eval_js("document.querySelectorAll('[data-act=bill-copy]').length") == 2)
        check("the thirty-minute countdown runs", tab.eval_js(
            "(()=>{const c=document.getElementById('iv-count');return !!c && /۲۹:|۳۰:/.test(c.textContent)})()"))
        ivtext = tab.eval_js("document.querySelector('.iv-main').textContent")
        check("one network line, in Mohsen's words, and no fee paragraph",
              "لطفاً ارز مورد نظر را فقط به شبکهٔ BNB Smart Chain (BEP20) ارسال کنید." in ivtext
              and "کارمزد" not in ivtext and "نمی‌پردازد" not in ivtext, ivtext[-300:])

        def drift():
            shown = tab.eval_js("document.getElementById('iv-count').textContent").translate(
                str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")).split(":")
            real = B.db().execute("SELECT expires_ts FROM bl_invoice WHERE id=?", (inv_id,)).fetchone()[0] - time.time()
            return int(shown[-2]) * 60 + int(shown[-1]) - int(real)
        # A phone leaves for the wallet app with a poll in flight; its answer
        # is painted when they come back. The old page then showed the time as
        # it was when they left (the clock had «stopped while they were away»).
        tab.eval_js("""(()=>{const f=window.fetch;window.__held=0;window.fetch=function(u){const p=f.apply(this,arguments);
          if(String(u).includes('billing/invoice?id=')&&!window.__held){window.__held=1;return p.then(r=>new Promise(res=>setTimeout(()=>res(r),12000)));}
          return p;};return 1})()""")
        until(tab, "window.__held===1", 10)
        pause(tab, 13.5)
        check("an answer held 12 s (a frozen phone) does not wind the clock back",
              abs(drift()) <= 1, drift())
        tab.eval_js("closeSheet()")
        pause(tab, 1)
        tab.eval_js("proPlanSheet()")
        check("the plan card catches up with the invoice (not «در حال ساخت آدرس»)",
              until(tab, "!!document.querySelector('.pm-row-count') && !document.querySelector('.pm-row.s-creating')", 8))
        row_shown = tab.eval_js("document.querySelector('.pm-row-count').textContent").translate(
            str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")).split(":")
        row_real = B.db().execute("SELECT expires_ts FROM bl_invoice WHERE id=?", (inv_id,)).fetchone()[0] - time.time()
        check("…and its row counts down on that invoice's own deadline",
              abs(int(row_shown[-2]) * 60 + int(row_shown[-1]) - int(row_real)) <= 1, (row_shown, row_real))
        tab.eval_js("document.querySelector('.pm-row[data-act=bill-invoice]').click()")
        until(tab, "!!document.getElementById('iv-count')", 8)
        shot(tab, "04-invoice-crypto")
        meta = {"bsc:usdt": {"symbol": "USDT", "decimals": 18}}
        B.crypto_observe(inv_id, {"bsc:usdt": 3 * 10**18}, {"bsc:usdt": 3 * 10**18}, meta, {}, 150000)
        check("a short payment shows what is still owed",
              until(tab, "document.querySelector('.iv-main') && document.querySelector('.iv-main').textContent.includes('5 USDT')", 12))
        B.crypto_observe(inv_id, {"bsc:usdt": 6 * 10**18}, {"bsc:usdt": 3 * 10**18}, meta, {}, 150000)
        check("PART of the money seen: «دریافت کردیم، صبر کن» without promising the extension, clock still on",
              until(tab, "!!document.querySelector('.iv-received') && !!document.getElementById('iv-count')", 12)
              and "تمدید" not in tab.eval_js("document.querySelector('.iv-received').textContent"))
        B.crypto_observe(inv_id, {"bsc:usdt": 9 * 10**18}, {"bsc:usdt": 3 * 10**18}, meta, {}, 150000)
        check("money seen on the chain: «واریز شما را دریافت کردیم…», no clock racing it",
              until(tab, "!!document.querySelector('.iv-received') && document.querySelector('.iv-received').textContent.includes('تمدید')", 12)
              and "واریز شما را دریافت کردیم، لطفاً کمی صبر کن. پس از تأیید، اکانت شما خودکار تمدید می‌شود."
              in tab.eval_js("document.querySelector('.iv-received').textContent")
              and not tab.eval_js("!!document.getElementById('iv-count')")
              and "بلاک" not in tab.eval_js("document.querySelector('.iv-main').textContent"))
        B.crypto_observe(inv_id, {"bsc:usdt": 9 * 10**18}, {"bsc:usdt": 9 * 10**18}, meta, {}, 150000)
        check("the rest arrives → the «تبریک!» screen, without a reload",
              until(tab, "!!document.querySelector('.iv-win.play')", 12))
        pause(tab, 5.5)
        shot(tab, "04b-win")
        win = tab.eval_js("document.querySelector('.iv-win').textContent")
        check("…«تبریک! 🥳 — اشتراک پرو شما فعال شد» with the days added (counted up to ۳۰) and the new end date",
              "تبریک!" in win and "🥳" in win and "اشتراک پرو شما فعال شد" in win and "+۳۰" in win and "اعتبار تا" in win, win)
        check("…and every one of its animations has finished (nothing left running)",
              tab.eval_js("document.getAnimations().filter(a=>a.playState==='running'&&a.effect&&a.effect.target&&a.effect.target.closest&&a.effect.target.closest('.iv-win')).length") == 0)
        check("…and the header badge is live again", tab.eval_js(
            "document.getElementById('proBadge').classList.contains('pro')"))
        check("the extra dollar became toman credit", tab.eval_js("S.data.billing && S.data.billing.credit") == 150000,
              tab.eval_js("S.data.billing && S.data.billing.credit"))
        tab.eval_js("closeSheet()")
        pause(tab, .8)

        # ── card to card ───────────────────────────────────────────────
        tab.eval_js("proCheckout('monthly')")
        pause(tab, 1)
        credit_line = tab.eval_js("document.querySelector('.co-sum').textContent")
        check("the credit is taken off the price in the checkout", "۱۵۰٬۰۰۰" in credit_line, credit_line)
        tab.eval_js("document.querySelector('[data-act=bill-method][data-v=card]').click()")
        pause(tab, .3)
        tab.eval_js("document.querySelector('[data-act=bill-create]').click()")
        check("a card invoice opens", until(tab, "!!document.querySelector('.iv-amount.card')"))
        pay_rial = tab.eval_js("Number(document.querySelector('[data-act=bill-copy]').getAttribute('data-v'))")
        pay = pay_rial // 10
        check("its unique amount sits just under the price minus credit (1,050,000)",
              1_050_000 - 999 <= pay < 1_050_000, pay)
        check("the amount shown and copied is rial, with toman only as the conversion",
              pay_rial == pay * 10 and "ریال" in tab.eval_js("document.querySelector('.iv-amount.card').textContent")
              and "مبلغ (ریال)" in tab.eval_js("document.querySelector('.iv-main').textContent"))
        check("the card number is shown in four groups", tab.eval_js(
            "document.querySelector('.iv-copy.card b').textContent") == "6037 9975 9942 3515")
        check("the configured IBAN is shown and copyable", tab.eval_js(
            "document.querySelector('.iv-copy.iban b').textContent") == "IR27 0560 6118 2800 5118 6706 01")
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (640, 1100), (240, 240, 245)).save(buf, "PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()
        tab.eval_js("""(()=>{const bin=atob('%s'),arr=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)arr[i]=bin.charCodeAt(i);
          const input=document.querySelector('input.bill-receipt'),dt=new DataTransfer();dt.items.add(new File([arr],'r.png',{type:'image/png'}));
          input.files=dt.files;input.dispatchEvent(new Event('change',{bubbles:true}));return 1})()""" % b64)
        check("the card page has no 10 MB / duplicate / receipts-left note and no «۲۴ ساعت»",
              not any(w in tab.eval_js("document.querySelector('.iv-main').textContent")
                      for w in ("مگابایت", "ساختگی", "ارسال دیگر", "۲۴ ساعت")))
        check("the photo uploads and the invoice goes under review",
              until(tab, "!!document.querySelector('.iv-status.s-reviewing')", 12))
        check("…«رسیدت حداکثر تا چند دقیقهٔ دیگر بررسی می‌شود…»", until(tab,
              "document.querySelector('.iv-received') && document.querySelector('.iv-received').textContent.includes('رسیدت حداکثر تا چند دقیقهٔ دیگر بررسی می‌شود. پس از تأیید، اکانت شما خودکار تمدید می‌شود.')", 6))
        shot(tab, "05-invoice-card")
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        tab.eval_js("notifSheet()")
        check("the notice about it carries «مشاهدهٔ فاکتور»",
              until(tab, "!!document.querySelector('.notif-inv-btn')", 8))
        check("the centre's settings are a gear in the top-right corner, not a third tab",
              tab.eval_js("""(()=>{const g=document.getElementById('notifGear'),r=g.getBoundingClientRect(),p=document.getElementById('sheetpanel').getBoundingClientRect();
                return getComputedStyle(g).display!=='none' && p.right-r.right<20 && r.top-p.top<20
                  && ![...document.querySelectorAll('#notifbar button')].some(b=>b.textContent.trim()==='تنظیمات')})()"""))
        tab.eval_js("document.getElementById('notifGear').click()")
        check("…the gear opens them and lights up", until(tab,
              "document.getElementById('notifGear').classList.contains('on') && !!document.querySelector('#notifrows [data-act=push-toggle]')", 5))
        tab.eval_js("document.getElementById('notifGear').click()")
        check("…and closes them again", until(tab, "!document.getElementById('notifGear').classList.contains('on') && !!document.querySelector('.notif-card')", 5))
        titles = tab.eval_js("[...document.querySelectorAll('.notif-card')].map(c=>c.textContent).join(' || ')")
        check("the buyer's notices speak of outcomes only", "تبریک" in titles and "شما یک پرداخت معلق دارید!" in titles
              and not any(w in titles for w in ("مدیر", "دیده شد", "۳۰ دقیقه", "رسیدت رسید")), titles)
        tab.eval_js("document.querySelector('.notif-inv-btn').click()")
        check("…which opens that invoice", until(tab, "!!document.querySelector('.pro-invoice')", 6))
        tab.eval_js("closeSheet()")
        pause(tab, .8)

        # ── the admin's side, in the same browser ──────────────────────
        admin = admin_browser.new_tab()
        admin.enable_all()
        admin.navigate(srv.base_url + "/login")
        admin.eval_js("fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},"
                      "body:JSON.stringify({username:%s,password:%s})}).then(r=>r.json())"
                      % (json.dumps(srv.username), json.dumps(srv.password)), await_promise=True)
        admin.navigate(srv.base_url + "/apps/gold/")
        until(admin, "!!(window.S&&S.data)")
        admin.eval_js("adminSheet()")
        check("the console shows «فروش عیار پرو»", until(admin, "!!document.querySelector('#ad_bill .ab-sec')", 10))
        check("…with the saved prices in their boxes", admin.eval_js(
            "document.getElementById('abp_monthly').value") == "1,200,000")
        check("…and the IBAN is editable beside the card", admin.eval_js(
            "document.getElementById('ab_card_iban').value") == "IR270560611828005118670601")
        admin.eval_js("document.getElementById('ab_card_iban').scrollIntoView({block:'center'})")
        pause(admin, .3)
        shot(admin, "06a-admin-iban")
        admin.eval_js("document.getElementById('ab_card_iban').value='IR970560611828005118670602';"
                      "document.querySelector('[data-act=adm-bill-card]').click()")
        check("the console saves an edited IBAN through its own button", until(admin,
              "ADMB.data&&ADMB.data.card&&ADMB.data.card.iban==='IR970560611828005118670602'", 8))
        srv.post("/api/gold/admin/billing/card", {"number": "6037997599423515",
                 "iban": "IR270560611828005118670601", "holder": "محسن تست", "bank": "ملی"})
        rid = B.db().execute("SELECT id FROM bl_receipt ORDER BY id DESC LIMIT 1").fetchone()["id"]
        B.receipt_ai_failed(rid, "RuntimeError: model returned no reading")
        tab.eval_js("billInvoiceSheet(%d)" % B.db().execute("SELECT invoice_id FROM bl_receipt WHERE id=?", (rid,)).fetchone()[0])
        until(tab, "!!document.querySelector('.iv-received')", 8)
        pause(tab, 1)
        check("a model's error never reaches the buyer's screen",
              not tab.eval_js("/Error|model|مدیر/.test(document.getElementById('sheetbody').textContent)"))
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        with B._tx() as c:
            c.execute("UPDATE bl_receipt SET created_ts=? WHERE id=?", (time.time() - 3600, rid))
        B.receipt_ai_failed(rid, "busy")
        admin.eval_js("adminBillingLoad()")
        check("a receipt the model could not read waits for the admin, with its photo",
              until(admin, "(()=>{const i=document.querySelector('#ad_bill img.ab-img');return !!i && i.naturalWidth>0})()", 10))
        shot(admin, "06-admin")
        admin.eval_js("window.confirm=()=>true;document.querySelector('[data-act=adm-rcpt][data-v=approve]').click()")
        check("approving it from the console activates the shop",
              until(admin, "!document.querySelector('#ad_bill [data-act=adm-rcpt][data-v=approve]')", 10)
              and B.db().execute("SELECT status FROM bl_invoice WHERE id=(SELECT invoice_id FROM bl_receipt WHERE id=?)",
                                 (rid,)).fetchone()[0] == "paid")
        admin.eval_js("closeSheet()")
        pause(admin, .8)
        admin.eval_js("userSheet(%d)" % uid)
        pause(admin, 1.5)
        check("the user card explains the stacking rule and offers an exact date",
              admin.eval_js("document.getElementById('sheetbody').textContent.includes('۵۵ روز') && !!document.getElementById('au_until_y')"))
        check("…and shows the shop's credit", until(admin, "document.getElementById('au_credit_now').textContent.includes('تومان')", 8))
        admin.eval_js("document.getElementById('ab_credit_amt').value='50000';window.confirm=()=>true;"
                      "document.querySelector('[data-act=adm-credit]').click()")
        check("the admin can add credit by hand", until(admin,
              "document.getElementById('au_credit_now') && document.getElementById('au_credit_now').textContent.includes('۵۰٬۰۰۰')", 8))

        # ── idle ─────────────────────────────────────────────────────────
        pause(tab, 3)
        running = tab.eval_js("document.getAnimations().filter(a=>a.playState==='running' && (a.effect&&a.effect.target&&a.effect.target.closest&&a.effect.target.closest('#proBadge'))).length")
        check("the badge stops moving once it has arrived", running == 0, running)
        check("no page exceptions", not tab.exceptions and not admin.exceptions,
              (tab.exceptions, admin.exceptions))
        errors = [t for k, t in tab.console_messages + admin.console_messages
                  if k == "error" and "favicon" not in t and "403" not in t]
        check("no console errors", not errors, errors)
    print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
