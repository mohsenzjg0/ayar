#!/usr/bin/env python3
"""«عیار پرو» از نو (update `pro_hub`) in a real Chromium, on throwaway data.

Mohsen, 2026-09-13: the Pro card was broken on phones and in the installed
app, going back from an invoice looked like the page reloading, «ورود به عیار
پرو» landed on the demo, and a paid-but-unconfirmed invoice still read «در
انتظار پرداخت». This suite drives the rebuilt hub as a phone, as a
home-screen app (safe areas), as a laptop, and plays the payment worker's part
through `ayar_billing` on the server's own data directory.

    python3 scripts/test-gold-pro-hub-browser.py [screenshot_dir]

Needs a real chromium: run it outside the tool sandbox.
"""
import base64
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
from _test_server_harness import IsolatedServer  # noqa: E402

SHOTS = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
FAILS = []
FA = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
PWA_CSS = ":root{--safe-t:47px!important;--win-safe-b:34px!important}"
HUB_LOOPS = {"phFloat", "phRim", "phGuil", "phHolo", "phDust", "phGlint", "phFloor",
             "phInkGlow", "phInkWin", "phInkText", "phSpark", "phFlicker", "phSpin", "phBreathe"}
# The pieces the page's one beat plays together every seven seconds (hubBeat).
HUB_BEAT = {"phFloat", "phRim", "phGuil", "phHolo", "phDust", "phGlint", "phFloor",
            "phInkGlow", "phInkWin", "phInkText", "phSpark", "phFlicker"}
BEAT_PHASE = "((performance.now()-HUB.beatAt)%7000)"
RUNNING_BEAT = ("[...new Set(document.getElementById('phub').getAnimations({subtree:true})"
                ".filter(a=>a.playState==='running').map(a=>a.animationName))]")


def at_phase(tab, lo, hi, secs=14):
    end = time.time() + secs
    while time.time() < end:
        ph = tab.eval_js(BEAT_PHASE)
        if ph is not None and lo <= ph < hi:
            return True
        tab.drain_events(0.05)
    return False


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


def pause(tab, secs):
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


def device(tab, kind):
    if kind == "desktop":
        tab.send("Emulation.setDeviceMetricsOverride", {"width": 1366, "height": 800, "deviceScaleFactor": 1, "mobile": False})
    elif kind == "small":
        tab.send("Emulation.setDeviceMetricsOverride", {"width": 360, "height": 740, "deviceScaleFactor": 2, "mobile": True})
    else:
        tab.send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
    tab.eval_js("""(()=>{let s=document.getElementById('pwa-sim');
      if(%s){if(!s){s=document.createElement('style');s.id='pwa-sim';document.head.appendChild(s)}s.textContent=%s;document.documentElement.classList.add('standalone')}
      else{if(s)s.remove();document.documentElement.classList.remove('standalone')}return 1})()"""
                % ("true" if kind == "pwa" else "false", json.dumps(PWA_CSS)))


GEO = """(()=>{const b=document.getElementById('sheetbody'),t=document.getElementById('phx-top').getBoundingClientRect(),
  d=document.getElementById('phx-dock').getBoundingClientRect(),brand=document.querySelector('.phx-top .phx-brand').getBoundingClientRect(),
  back=document.querySelector('.phx-top .phx-back').getBoundingClientRect(),
  page=document.getElementById('phx-page').getBoundingClientRect();
  return {overX:b.scrollWidth-b.clientWidth,topTop:t.top,topBottom:t.bottom,brandTop:brand.top,backTop:back.top,
    dockBottom:d.bottom,dockH:d.height,innerH:innerHeight,innerW:innerWidth,pageL:page.left,pageR:page.right,
    dockPad:parseFloat(getComputedStyle(document.getElementById('phx-dock')).paddingBottom),
    dockSeen:document.getElementById('phub').classList.contains('buy-seen'),
    panelW:document.getElementById('sheetpanel').getBoundingClientRect().width}})()"""


def main():
    profile = tempfile.mkdtemp(prefix="pro-hub-")
    try:
        return run(profile)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def run(profile):
    with IsolatedServer() as srv, HeadlessChromium(profile_dir=profile) as browser:
        os.environ["MOHSEN_BASE_DIR"] = str(srv.tmp_dir)
        import gold_shop
        import ayar_billing as B
        srv.login()
        tab = browser.new_tab()
        tab.enable_all()
        device(tab, "phone")
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.eval_js("fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({email:'hub@example.com',phone:'09121112299',password:'HubPass2026!x'})}).then(r=>r.json())",
                    await_promise=True)
        uid = [u for u in srv.get("/api/gold/state")["state"]["admin"]["users"] if u["email"] == "hub@example.com"][0]["id"]

        def plan(body):
            assert srv.post("/api/gold/admin/user/plan", dict(body, id=uid)).get("ok")

        def refresh():
            tab.eval_js("api('state').then(()=>render())", await_promise=True)
            pause(tab, 1)

        srv.post("/api/gold/admin/billing/prices", {"monthly": "1,900,000", "yearly": "19,000,000", "lifetime": "59,000,000"})
        srv.post("/api/gold/admin/billing/card", {"number": "6037997599423515",
                 "iban": "IR270560611828005118670601", "holder": "محسن تست", "bank": "ملی"})
        tab.navigate(srv.base_url + "/apps/gold/")
        until(tab, "!!(window.S&&S.data)")
        pause(tab, 1.4)
        check("pro_hub is switched on for this test site", tab.eval_js("hubOn()"))

        # ── the demo shop: a page that sells, on every screen ─────────────
        for kind in ("phone", "pwa", "small", "desktop"):
            device(tab, kind)
            pause(tab, .5)
            tab.eval_js("proSheet()")
            pause(tab, 1.4)
            g = tab.eval_js(GEO)
            shot(tab, "demo-" + kind)
            check("%s: full screen, nothing wider than the screen" % kind,
                  g["overX"] <= 1 and abs(g["panelW"] - g["innerW"]) < 2 and g["pageL"] >= -1 and g["pageR"] <= g["innerW"] + 1, g)
            check("%s: the frame is on top and the price dock on the floor" % kind,
                  abs(g["topTop"]) < 1 and (g["dockSeen"] or abs(g["dockBottom"] - g["innerH"]) < 2) and g["dockH"] > 60, g)
            if kind == "desktop":
                ink = tab.eval_js("""(()=>{const i=document.querySelector('.ph-ink').getBoundingClientRect(),w=document.querySelector('.ph-ink-win').getBoundingClientRect(),
                  c=getComputedStyle(document.querySelector('.ph-ink-win > span')),g=document.querySelector('.ph-ink').getBoundingClientRect();
                  return {above:i.top-w.top,below:w.bottom-i.bottom,shadow:c.textShadow,clip:c.webkitBackgroundClip||c.backgroundClip,glowOut:parseFloat(getComputedStyle(document.querySelector('.ph-ink'),'::before').left)}})()""")
                check("laptop «عیار»: the light's window reaches past the letters (no lit box), the bright copy is drawn like the word (no glow)",
                      ink["above"] >= 10 and ink["below"] >= 10 and ink["shadow"] == "none" and ink["clip"] == "text" and ink["glowOut"] >= 0, ink)
            if kind == "pwa":
                check("pwa: the frame clears the status bar and the dock clears the home indicator",
                      g["brandTop"] >= 47 and g["backTop"] >= 47 and g["dockPad"] >= 34, g)
            tab.eval_js("document.getElementById('sheetbody').scrollTop=99999")
            pause(tab, .3)
            g2 = tab.eval_js(GEO)
            check("%s: scrolled to the end, the frame and the dock stay put" % kind,
                  abs(g2["topTop"]) < 1 and (g2["dockSeen"] or abs(g2["dockBottom"] - g2["innerH"]) < 2), g2)
            tab.eval_js("closeSheet()")
            pause(tab, .8)
        device(tab, "phone")
        pause(tab, .4)
        # «دیر بالا میاد» (2026-09-14): the tap pays only for what the first
        # sight of the page needs, nothing on the page moves while the view
        # rises, and nothing is patched under a moving panel.
        tap = tab.eval_js("""(()=>{window.__hubMut=0;const s0=document.getElementById('stage');
          proSheet();
          const pg=document.getElementById('phx-page'),mo=new MutationObserver(l=>{if(!document.body.classList.contains('pro-cover'))window.__hubMut+=l.length});
          mo.observe(pg,{subtree:true,childList:true,characterData:true,attributes:true});window.__hubMo=mo;
          hubPatchSoon();
          const pieces=pg.getAnimations({subtree:true}).filter(a=>typeof a.animationName==='string'&&a.effect.getTiming().iterations!==Infinity);
          return {still:document.getElementById('phub').classList.contains('still'),pieces:pieces.length,
            moving:pieces.filter(a=>a.playState!=='paused').map(a=>a.animationName),inert:s0.inert,
            cover:document.body.classList.contains('pro-cover'),more:document.querySelector('.ph-more').children.length,
            due:HUB.patchDue,focusIn:document.getElementById('sheetpanel').contains(document.activeElement)}})()""")
        check("the tap: the page is written held — every piece on it paused at its first frame",
              tap["still"] and tap["pieces"] >= 12 and not tap["moving"], tap)
        check("…the shop behind is not restyled in the tap (the cover and focus wait for the view to land)",
              not tap["inert"] and not tap["cover"] and not tap["focusIn"], tap)
        check("…the part below the fold is left for later, and a fresh answer waits instead of patching",
              tap["more"] == 0 and tap["due"], tap)
        pause(tab, 1.2)
        landed = tab.eval_js("""(()=>{window.__hubMo.disconnect();const pg=document.getElementById('phx-page');
          return {still:document.getElementById('phub').classList.contains('still'),mut:window.__hubMut,hidden:getComputedStyle(document.getElementById('stage')).visibility==='hidden',
            cover:document.body.classList.contains('pro-cover'),more:document.querySelectorAll('.ph-more .ph-perk').length,
            focus:document.activeElement&&document.activeElement.id,
            running:[...new Set(pg.getAnimations({subtree:true}).filter(a=>a.playState==='running').map(a=>a.animationName))]}})()""")
        check("while the view rose, nothing on the page was touched", landed["mut"] == 0, landed)
        check("landed: the shop behind is not drawn (so not reachable either), focus is on the title",
              landed["hidden"] and landed["cover"] and landed["focus"] == "ph-title", landed)
        check("…the perks, steps and questions are in, and the card has come alive",
              not landed["still"] and landed["more"] == 6 and {"phFloat", "phInkWin"} <= set(landed["running"]), landed)
        same = tab.eval_js("""(()=>{const pg=document.getElementById('phx-page');let n=0;const mo=new MutationObserver(l=>{n+=l.length});
          mo.observe(document.getElementById('phub'),{subtree:true,childList:true,characterData:true,attributes:true});
          const t0=performance.now();hubPatch();const ms=performance.now()-t0;const rec=mo.takeRecords().length;mo.disconnect();
          return {mut:n+rec,ghost:!!document.querySelector('.glide-ghost')}})()""")
        check("a refresh that changes nothing touches nothing (no write, no flight)", same["mut"] == 0 and not same["ghost"], same)
        dec = tab.eval_js("""(()=>{let parsed=0;Object.defineProperty(_DEC_TPL,'innerHTML',{configurable:true,
            set(v){parsed++;Object.getOwnPropertyDescriptor(Element.prototype,'innerHTML').set.call(this,v)},
            get(){return Object.getOwnPropertyDescriptor(Element.prototype,'innerHTML').get.call(this)}});
          const page=hubPageHTML(),out=decorateButtons(page),hubParsed=parsed;
          const btn=decorateButtons('<button class="btn ghost" data-act="cust-sheet">x</button>');
          delete _DEC_TPL.innerHTML;
          return {same:out===page,hubParsed:hubParsed,btnParsed:parsed-hubParsed,decorated:btn.indexOf('data-ui-tone')>=0}})()""")
        check("decorating the Pro page parses nothing (it has no .btn/.qa/.more); a real .btn is still decorated",
              dec["same"] and dec["hubParsed"] == 0 and dec["btnParsed"] > 0 and dec["decorated"], dec)
        home = " ".join(tab.eval_js("document.getElementById('phx-page').innerText").split())
        check("the demo card: the shop's name on a PRO card, «به دفترت عیار بده!», the demo days kept",
              tab.eval_js("document.querySelector('.ph-card.k-demo .ph-card-name').textContent.length>0")
              and "به دفترت عیار بده!" in home and "روی خریدت جمع می‌شوند" in home, home[:300])
        check("the demo account sees its Ayar wallet card, even when the balance is zero",
              tab.eval_js("(()=>{const s=[...document.querySelectorAll('.ph-stat')].find(e=>e.innerText.includes('اعتبار کیف عیار'));"
                          "return !!s && s.innerText.includes('۰ تومان')})()"), home[:300])
        check("…«عیار» in gold ink with a shine crossing it, and the heading still reads once",
              tab.eval_js("document.getElementById('ph-title').textContent.trim()==='به دفترت عیار بده!'"
                          " && getComputedStyle(document.querySelector('.ph-ink-win > span'),'::before').content==='\"عیار\"'"
                          " && document.getAnimations().some(a=>a.animationName==='phInkWin'&&a.playState==='running')"),
              tab.eval_js("document.getElementById('ph-title').textContent"))
        # «بخش پلن‌ها لپ‌تاپ و گوشی رو داغ می‌کنه»: nothing on the page is a loop
        # any more. Every piece plays once and the beat plays them all again,
        # together, every seven seconds — so the page keeps moving AND is fully
        # still for part of every beat.
        check("no loop on the page: every piece of the card plays once per beat",
              not tab.eval_js("document.getElementById('phub').getAnimations({subtree:true}).some(a=>/^ph(Float|Rim|Guil|Holo|Dust|Glint|Floor|Ink|Spark|Flicker)/.test(a.animationName)&&a.effect.getTiming().iterations===Infinity)"))
        at_phase(tab, 3200, 6600)
        still = tab.eval_js(RUNNING_BEAT)
        check("between beats nothing on the page is running at all", not (set(still) & HUB_BEAT), still)
        at_phase(tab, 150, 900)
        again = set(tab.eval_js(RUNNING_BEAT))
        check("…and the next beat plays the card, its light, the holo and the dust again",
              {"phFloat", "phRim", "phHolo", "phDust"} <= again, sorted(again))
        at_phase(tab, 700, 1300)
        check("…and the shine crosses «عیار» again", "phInkWin" in set(tab.eval_js(RUNNING_BEAT)))
        faq = tab.eval_js("document.querySelector('[data-fold=q3] p').textContent")
        check("the third question distinguishes fast card/crypto from slower IBAN settlement",
              faq == "رمزارز و کارت‌به‌کارت معمولاً در چند دقیقه بررسی می‌شوند؛ انتقال شبا ممکن است تا چرخهٔ بعدی بانک طول بکشد.", faq)
        tiles = tab.eval_js("[...document.querySelectorAll('.ph-tile')].map(t=>t.getAttribute('data-v')+':'+t.classList.contains('on')+':'+t.querySelector('.ph-tile-price').textContent)")
        check("three plans, yearly chosen, prices in short form", tiles == [
            "monthly:false:۱٫۹ میلیون", "yearly:true:۱۹ میلیون", "lifetime:false:۵۹ میلیون"], tiles)
        today = gold_shop.tehran_today()
        until_demo = gold_shop.user_row(uid)["plan_until"]
        base = max(today, gold_shop._parse_day(until_demo))
        detail = tab.eval_js("document.querySelector('.ph-detail').innerText")
        want_end = tab.eval_js("faDateLong(%s)" % json.dumps((base + timedelta(days=365)).isoformat()))
        check("yearly: 365 days, «ماهی حدود ۱٫۵۸ میلیون», 18% under monthly, the exact stacked end date",
              "۳۶۵ روز" in detail and "۱٫۵۸ میلیون" in detail and "۱۸٪" in detail and want_end in detail, (detail, want_end))
        tab.eval_js("document.querySelector('[data-act=hub-plan][data-v=lifetime]').click()")
        pause(tab, .4)
        detail = tab.eval_js("document.querySelector('.ph-detail').innerText")
        check("lifetime: once, forever, about 31 months of monthly", "برای همیشه" in detail and "۳۱ ماه" in detail, detail)
        check("the dock follows the chosen plan", "۵۹٬۰۰۰٬۰۰۰" in tab.eval_js("document.getElementById('phx-dock').innerText"))
        # «سوییچ پلن‌ها باید با افکت Shared-layout باشه»: the page is patched
        # part by part (the tiles and the card are the SAME elements after a
        # choice), and the «chosen» frame flies from the old tile to the new.
        fly = tab.eval_js("""(()=>{const tiles=[...document.querySelectorAll('.ph-tile')],float=document.getElementById('phub').getAnimations({subtree:true}).find(a=>a.animationName==='phFloat');
          const from=document.querySelector('.ph-tile.on'),to=document.querySelector('.ph-tile[data-v=monthly]');
          const fromBox=[from.offsetLeft,from.offsetWidth],toBox=[to.offsetLeft,to.offsetWidth];
          to.click();
          const g=document.querySelector('.ph-plans > .glide-ghost.ring'),kf=g?g.getAnimations()[0].effect.getKeyframes():null;
          const tx=kf&&kf[0].transform?parseFloat((String(kf[0].transform).match(/translate\((-?[\d.]+)px/)||[])[1]):null;
          return {ghost:!!g,from:fromBox,to:toBox,kf:kf&&[kf[0].left,kf[kf.length-1].left,kf[0].width],
            tx:tx,end:kf&&kf[kf.length-1].transform,at:g&&g.style.left,
            same:tiles.every((t,i)=>t===document.querySelectorAll('.ph-tile')[i]),card:document.getElementById('phub').getAnimations({subtree:true}).find(a=>a.animationName==='phFloat')===float,
            landing:to.classList.contains('glide-to'),onNow:to.classList.contains('on')}})()""")
        # Tiles are one size, so the frame sits on the new tile and slides there
        # by transform (compositor only); a flight between two sizes still
        # animates its box.
        moved = (fly["tx"] is not None and fly["end"] in ("none", "translate(0px, 0px)") and fly["at"] == "%dpx" % fly["to"][0]
                 and abs(fly["tx"] - (fly["from"][0] - fly["to"][0])) <= 1) \
            or (fly["kf"] and fly["kf"][0] == "%dpx" % fly["from"][0] and fly["kf"][1] == "%dpx" % fly["to"][0])
        check("choosing a plan: the chosen frame flies from the old tile to the new one",
              fly["ghost"] and fly["kf"] and moved and fly["landing"] and fly["onNow"], fly)
        check("…the tiles and the card are the same elements: nothing on the page was rebuilt", fly["same"] and fly["card"], fly)
        pause(tab, 1.1)
        check("…and it lands: no frame left behind, the tile carries its own again",
              tab.eval_js("!document.querySelector('.glide-ghost') && !document.querySelector('.glide-to') && document.querySelector('.ph-tile[data-v=monthly]').classList.contains('on')"))
        tab.eval_js("document.querySelector('[data-act=hub-plan][data-v=lifetime]').click()")
        pause(tab, .8)
        # «متن اعداد و پلن‌ها… کوچک است»
        sizes = tab.eval_js("""(()=>{const f=s=>parseFloat(getComputedStyle(document.querySelector(s)).fontSize);
          return {name:f('.ph-tile-name'),price:f('.ph-tile-price'),unit:f('.ph-tile-unit'),sub:f('.ph-tile-sub'),li:f('.ph-detail li'),dock:f('#phx-dock .phx-dock-sum b'),
            clipped:[...document.querySelectorAll('.ph-tile')].some(t=>t.scrollWidth>t.clientWidth+1)}})()""")
        check("phone: bigger plan text — name 15, price ≥15.5, «تومان» 11, details 14, the dock's price 20 — and nothing clipped",
              sizes["name"] >= 15 and sizes["price"] >= 15.5 and sizes["unit"] >= 11 and sizes["sub"] >= 11.5 and sizes["li"] >= 14
              and sizes["dock"] >= 20 and not sizes["clipped"], sizes)
        check("while the page is up, the shop under it is not drawn",
              tab.eval_js("document.body.classList.contains('pro-cover') && getComputedStyle(document.getElementById('stage')).visibility==='hidden'"))
        tab.eval_js("document.querySelector('[data-act=hub-plan][data-v=yearly]').click()")
        pause(tab, .3)
        tab.eval_js("document.querySelector('.ph-all summary').click();document.querySelector('.ph-q summary').click()")
        pause(tab, .3)
        tab.eval_js("document.querySelector('[data-act=hub-plan][data-v=yearly]').click()")
        pause(tab, .4)
        check("choosing a plan does not shut what the reader opened",
              tab.eval_js("document.querySelector('.ph-all').open && document.querySelector('.ph-q').open"))
        check("every perk of the app is listed under «همهٔ قابلیت‌ها»",
              tab.eval_js("document.querySelectorAll('.ph-all-list li').length===PERKS.length"))
        shot(tab, "demo-open-folds")

        # gestures and back
        tab.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        tab.eval_js("document.getElementById('sheetbody').scrollTop=0")
        tab.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": 200, "y": 300}]})
        for y in range(312, 760, 24):
            tab.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": 200, "y": y}]})
        tab.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        pause(tab, .9)
        check("dragging the full-screen page down does not throw it away", tab.eval_js("sheetIsUp() && !!document.getElementById('phub')"))
        tab.send("Emulation.setTouchEmulationEnabled", {"enabled": False})

        # ── checkout → invoice → back to the card, without a reload ─────
        tab.eval_js("document.getElementById('sheetbody').scrollTop=640")
        pause(tab, .3)
        tab.eval_js("document.querySelector('#phx-dock [data-act=hub-buy]').click()")
        check("«خرید و فعال‌سازی» opens the payment page in the same view",
              until(tab, "HUB.page==='checkout' && !!document.querySelector('.ph-checkout')", 5))
        tab.eval_js("history.back()")
        pause(tab, .9)
        check("the back gesture from the payment page returns to the card",
              tab.eval_js("sheetIsUp() && HUB.page==='home'"))
        check("…at the scroll it left", abs(tab.eval_js("document.getElementById('sheetbody').scrollTop") - 640) <= 2,
              tab.eval_js("document.getElementById('sheetbody').scrollTop"))
        tab.eval_js("document.querySelector('#phx-dock [data-act=hub-buy]').click()")
        pause(tab, .6)
        check("no method yet → the dock's button waits", tab.eval_js("document.querySelector('#phx-dock [data-act=bill-create]').disabled"))
        tab.eval_js("document.querySelector('[data-act=bill-method][data-v=crypto]').click()")
        pause(tab, .4)
        glide = tab.eval_js("""(()=>{const c=document.querySelector('[data-act=bill-method][data-v=card]');c.click();
          const g=document.querySelector('.ph-methods > .glide-ghost.ring');return {ghost:!!g,on:c.classList.contains('on')}})()""")
        check("payment method: the chosen frame flies to the other method too", glide["ghost"] and glide["on"], glide)
        pause(tab, 1)
        tab.eval_js("document.querySelector('[data-act=bill-method][data-v=crypto]').click()")
        pause(tab, 1)
        assets = tab.eval_js("[...document.querySelectorAll('.ph-asset b')].map(e=>e.textContent)")
        check("six assets, the two stablecoins first", assets == ["USDT", "USDC", "LTC", "SOL", "TON", "TRX"], assets)
        tab.eval_js("document.querySelector('[data-act=bill-asset][data-v=usdt_bep20]').click()")
        pause(tab, .4)
        shot(tab, "checkout")
        tab.eval_js("document.querySelector('#phx-dock [data-act=bill-create]').click()")
        check("the invoice opens as a page of the same view", until(tab, "HUB.page==='invoice' && sheetIsUp()", 8))
        inv = B.db().execute("SELECT id FROM bl_invoice ORDER BY id DESC LIMIT 1").fetchone()["id"]
        B.quote_invoice(inv, "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", 1, 226000, 1)
        check("the quote arrives: a clock ring counting its own 30 minutes",
              until(tab, "!!document.querySelector('.ph-orb.clock .ring [data-bill-ring]')", 15))
        shown = tab.eval_js("document.querySelector('.ph-clock').textContent").translate(FA).split(":")
        real = B.db().execute("SELECT expires_ts FROM bl_invoice WHERE id=?", (inv,)).fetchone()[0] - time.time()
        check("…that matches the server's deadline", abs(int(shown[0]) * 60 + int(shown[1]) - int(real)) <= 1, (shown, real))
        ivt = tab.eval_js("document.getElementById('iv-body').innerText")
        check("«لطفاً ارز مورد نظر را فقط به شبکهٔ BNB Smart Chain (BEP20) ارسال کنید.»",
              "لطفاً ارز مورد نظر را فقط به شبکهٔ BNB Smart Chain (BEP20) ارسال کنید." in ivt, ivt)
        shot(tab, "invoice-open")
        tab.eval_js("document.querySelector('[data-act=hub-back]').click()")
        pause(tab, .05)
        entering = tab.eval_js("document.getAnimations().filter(a=>a.playState==='running'&&a.effect&&a.effect.target&&a.effect.target.closest&&a.effect.target.closest('#phub')&&a.effect.getTiming().iterations!==Infinity).map(a=>a.animationName)")
        check("back to the card: nothing re-enters (only the page's short fade; the beat keeps its own time)",
              all(n in ("phTurn",) or n in HUB_BEAT for n in entering), entering)
        pause(tab, .6)
        rows = tab.eval_js("[...document.querySelectorAll('.ph-row')].map(r=>r.innerText)")
        check("the card already knows the invoice: «در انتظار پرداخت» with its clock",
              len(rows) == 1 and "در انتظار پرداخت" in rows[0] and ":" in rows[0], rows)

        meta = {"bsc:usdt": {"symbol": "USDT", "decimals": 18}}
        due = int(B.db().execute("SELECT due_raw FROM bl_invoice WHERE id=?", (inv,)).fetchone()["due_raw"])
        tab.eval_js("document.querySelector('.ph-row[data-act=bill-invoice]').click()")
        until(tab, "HUB.page==='invoice' && !!document.querySelector('.ph-orb')", 8)
        B.crypto_observe(inv, {"bsc:usdt": due // 4}, {"bsc:usdt": due // 4}, meta, {}, 226000)
        check("a quarter confirmed: «در انتظار باقی مبلغ», what arrived and what is left",
              until(tab, "!!document.querySelector('.ph-orb.part')", 12))
        ivt = tab.eval_js("document.getElementById('iv-body').innerText")
        check("…and at the bottom: send the rest to the same wallet address",
              "در انتظار باقی مبلغ" in ivt and "رسیده" in ivt and "باقی" in ivt
              and "مبلغ باقی‌مانده را دوباره به همان آدرس کیف پول بالا ارسال کنید تا خرید شما کامل شود." in ivt, ivt)
        check("…the copy button now copies the REMAINING amount",
              tab.eval_js("document.querySelector('[data-act=bill-copy]').getAttribute('data-v')")
              == B.invoice_view({"owner": uid}, inv)["remaining"])
        shot(tab, "invoice-partial")
        # «Cross fade»: the copy button says it worked, where the finger is
        tab.send("Browser.grantPermissions", {"permissions": ["clipboardReadWrite", "clipboardSanitizedWrite"]})
        tab.eval_js("document.querySelector('[data-act=bill-copy]').click()")
        copied = until(tab, "(()=>{const b=document.querySelector('[data-act=bill-copy]');return b.classList.contains('copied')&&b.textContent.indexOf('کپی شد')>=0&&!!b.querySelector('svg')})()", 3)
        check("copy: the button cross-fades to a tick and «کپی شد»", copied,
              tab.eval_js("document.querySelector('[data-act=bill-copy]').outerHTML"))
        check("…and back to «کپی» by itself",
              until(tab, "(()=>{const b=document.querySelector('[data-act=bill-copy]');return !b.classList.contains('copied')&&b.textContent.trim()==='کپی'&&!b.querySelector('.xf-out')})()", 4))
        B.crypto_observe(inv, {"bsc:usdt": due}, {"bsc:usdt": due // 4}, meta, {}, 226000)
        check("the rest seen, not yet confirmed: «در حال بررسی نهایی» with a spinner, no clock",
              until(tab, "!!document.querySelector('.ph-orb.spin .arc')", 12)
              and not tab.eval_js("!!document.querySelector('.ph-clock')"))
        ivt = tab.eval_js("document.getElementById('iv-body').innerText")
        check("…and «واریز شما را دریافت کردیم، لطفاً کمی صبر کن. پس از تأیید، اکانت شما خودکار تمدید می‌شود.»",
              "در حال بررسی نهایی" in ivt and "واریز شما را دریافت کردیم، لطفاً کمی صبر کن. پس از تأیید، اکانت شما خودکار تمدید می‌شود." in ivt, ivt)
        shot(tab, "invoice-arriving")
        tab.eval_js("document.querySelector('[data-act=hub-back]').click()")
        pause(tab, .7)
        rows = tab.eval_js("[...document.querySelectorAll('.ph-row')].map(r=>r.innerText)")
        check("in the list it reads «در حال بررسی نهایی», never «در انتظار پرداخت»",
              rows and "در حال بررسی نهایی" in rows[0] and "در انتظار پرداخت" not in rows[0], rows)
        tab.eval_js("document.querySelector('.ph-row[data-act=bill-invoice]').click()")
        until(tab, "HUB.page==='invoice'", 6)
        B.crypto_observe(inv, {"bsc:usdt": due}, {"bsc:usdt": due}, meta, {}, 226000)
        check("confirmed → «تبریک!»", until(tab, "!!document.querySelector('.iv-win')", 12))
        pause(tab, 1)
        tab.eval_js("document.querySelector('[data-act=pro-enter]').click()")
        check("«ورود به عیار پرو» lands on a PRO home at once, not the demo",
              until(tab, "!sheetIsUp() && planOf().plan==='pro' && !document.getElementById('proBadge').hidden && !document.querySelector('.planbar')", 5),
              tab.eval_js("[planOf().plan, document.getElementById('proBadge').className]"))
        shot(tab, "home-after-pay")

        # Credit is attached to the account, not its CURRENT plan. Reproduce
        # the reported edge case exactly: this account has a paid invoice in
        # its history, is moved back to demo, and still owns wallet credit.
        plan({"plan": "demo", "until": (today + timedelta(days=7)).isoformat()})
        B.admin_adjust_credit(uid, {"amount": "321000", "note": "UI regression"}, actor="test")
        refresh()
        tab.eval_js("proSheet()")
        pause(tab, 1.3)
        former = tab.eval_js("(()=>{const s=[...document.querySelectorAll('.ph-stat')].find(e=>e.innerText.includes('اعتبار کیف عیار'));"
                             "return {credit:s&&s.innerText,history:document.getElementById('phx-page').innerText.includes('پرداخت‌ها'),kind:document.querySelector('.ph-card').className}})()")
        check("a former payer who is demo again still sees the exact wallet credit",
              former["credit"] and "۳۲۱٬۰۰۰ تومان" in former["credit"] and former["history"]
              and "k-demo" in former["kind"], former)
        shot(tab, "former-payer-demo-credit")
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        B.admin_adjust_credit(uid, {"amount": "-321000", "note": "UI regression cleanup"}, actor="test")

        # ── the member's card ────────────────────────────────────────────
        for label, body, kind, text in (
                ("pro", {"plan": "pro", "until": (today + timedelta(days=40)).isoformat()}, "k-pro", "روز مانده"),
                ("soon", {"plan": "pro", "until": (today + timedelta(days=2)).isoformat()}, "k-soon", "فقط ۲ روز مانده"),
                ("over", {"plan": "pro", "until": (today - timedelta(days=3)).isoformat()}, "k-over", "دوباره به دفترت عیار بده!"),
                ("life", {"plan": "pro", "days": 0}, "k-life", "مادام‌العمر")):
            plan(body)
            refresh()
            tab.eval_js("document.getElementById('proBadge').click()")
            pause(tab, 1.3)
            got = tab.eval_js("[!!document.querySelector('.ph-card.%s'), document.getElementById('phx-page').innerText.replace(/\\s+/g,' '), document.getElementById('phx-dock').innerText]" % kind)
            check("%s: the card, the words and the right dock" % label,
                  got[0] and text in got[1] and ((label == "life") == (got[2].strip() == "")), (got[1][:160], got[2]))
            shot(tab, "member-" + label)
            tab.eval_js("closeSheet()")
            pause(tab, .8)

        # ── idle and theme ───────────────────────────────────────────────
        plan({"plan": "pro", "until": (today + timedelta(days=40)).isoformat()})
        refresh()
        tab.eval_js("applyTheme('light');proSheet()")
        pause(tab, 3.5)
        look = tab.eval_js("[getComputedStyle(document.getElementById('phub')).backgroundColor, getComputedStyle(document.querySelector('#sheet .pn')).backgroundColor,"
                           " getComputedStyle(document.getElementById('ph-title')).color, document.getElementById('themecolor').content]")
        check("day theme: the whole page is day — the view, the panel under it, dark words, the status bar",
              look == ["rgb(243, 245, 251)", "rgb(243, 245, 251)", "rgb(20, 33, 58)", "#f6f8fd"], look)
        shot(tab, "member-pro-light")
        moving = tab.eval_js("[...new Set(document.getAnimations().filter(a=>a.playState==='running'&&a.effect&&a.effect.target&&a.effect.target.closest&&a.effect.target.closest('#phub')).map(a=>a.animationName))]")
        check("once it has arrived only the card's own beat keeps moving",
              set(moving) <= HUB_LOOPS, moving)
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        check("closed: the status bar is the app's again", tab.eval_js("document.getElementById('themecolor').content") == "#eef4ff")
        tab.eval_js("applyTheme('dark');proSheet()")
        pause(tab, 2)
        look = tab.eval_js("[getComputedStyle(document.getElementById('phub')).backgroundColor, getComputedStyle(document.getElementById('ph-title')).color, document.getElementById('themecolor').content]")
        check("night theme: the night page", look == ["rgb(7, 9, 15)", "rgb(244, 240, 231)", "#07090f"], look)
        tab.eval_js("closeSheet()")
        pause(tab, .8)

        # ── the laptop: the black box in the menu, and a page that is a site ──
        device(tab, "desktop")
        pause(tab, .6)
        tab.eval_js("proSheet()")
        tab.drain_events(0.05)
        rail = tab.eval_js("[document.body.classList.contains('sheeting'), getComputedStyle(document.getElementById('navlayer')).transform,"
                           " getComputedStyle(document.querySelector('#navlayer nav')).backgroundColor]")
        check("opening «عیار پرو» on a laptop: the menu neither shrinks nor grows a black box",
              rail[0] and rail[1] == "none" and rail[2] in ("rgba(0, 0, 0, 0)", "transparent"), rail)
        pause(tab, 1.6)
        LAY = """(()=>{const h=document.querySelector('.ph-hero').getBoundingClientRect(),s=document.querySelector('.ph-side').getBoundingClientRect(),
          c=document.querySelector('.ph-card').getBoundingClientRect(),t=document.querySelector('.ph-tile').getBoundingClientRect(),
          b=document.querySelector('.ph-buyrow').getBoundingClientRect();
          return {heroLeft:h.left,sideRight:s.right,cardTop:c.top,tileTop:t.top,buyTop:b.top,buyBottom:b.bottom,innerH:innerHeight,
            dock:document.getElementById('phub').classList.contains('buy-seen'),dockOpacity:getComputedStyle(document.getElementById('phx-dock')).opacity}})()"""
        lay = tab.eval_js(LAY)
        check("laptop: the card on the right, the plans beside it, the plans and the buy button in the first screen",
              lay["heroLeft"] > lay["sideRight"] and lay["tileTop"] < lay["innerH"] and lay["buyBottom"] < lay["innerH"], lay)
        check("…the panel's button half under the dock: the dock stays", not lay["dock"] and lay["dockOpacity"] == "1", lay)
        tab.eval_js("document.getElementById('sheetbody').scrollTop=260")
        pause(tab, 1)
        lay = tab.eval_js(LAY)
        check("…the panel's button in plain sight: the floating dock steps aside",
              lay["dock"] and lay["dockOpacity"] == "0" and lay["buyTop"] > 90 and lay["buyBottom"] < lay["innerH"] - 110, lay)
        tab.eval_js("document.getElementById('sheetbody').scrollTop=99999")
        pause(tab, 1)
        end = tab.eval_js("""(()=>{const h=document.querySelector('.ph-hero').getBoundingClientRect(),m=document.querySelector('.ph-more').getBoundingClientRect();
          return {heroBottom:h.bottom,moreTop:m.top,dock:document.getElementById('phub').classList.contains('buy-seen'),
            dockOpacity:getComputedStyle(document.getElementById('phx-dock')).opacity}})()""")
        check("scrolled down: the standing card never rides over the perks",
              end["heroBottom"] <= end["moreTop"] + 1, end)
        shot(tab, "desktop-end")
        tab.eval_js("document.getElementById('sheetbody').scrollTop=0")
        pause(tab, .4)
        big = tab.eval_js("""(()=>{const f=s=>parseFloat(getComputedStyle(document.querySelector(s)).fontSize);
          return {name:f('.ph-tile-name'),price:f('.ph-tile-price'),unit:f('.ph-tile-unit'),li:f('.ph-detail li'),buy:f('.ph-buyrow .phx-dock-sum b'),head:f('.ph-detail-head b')}})()""")
        check("laptop: plans read at laptop size — name 17, price 26, «تومان» 12.5, details 15.5, the price by the button 27",
              big["name"] >= 17 and big["price"] >= 26 and big["unit"] >= 12.5 and big["li"] >= 15.5 and big["buy"] >= 27 and big["head"] >= 28, big)
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        device(tab, "phone")
        pause(tab, .5)

        # ── «آفر ویژه» ─────────────────────────────────────────────────────
        plan({"plan": "pro", "until": (today + timedelta(days=2)).isoformat()})
        ends = today + timedelta(days=3)
        got = srv.post("/api/gold/admin/billing/prices", {"monthly": "1,900,000", "yearly": "19,000,000", "lifetime": "59,000,000",
                                                          "offers": {"yearly": {"on": True, "price": "13,300,000", "timer": True, "title": "جشنوارهٔ پاییز",
                                                                                "end_date": ends.isoformat(), "end_time": "23:30"}}})
        check("the console saves an offer", got.get("ok") and got["billing"]["offers"]["yearly"]["status"] == "active", got)
        refresh()
        badge = tab.eval_js("document.getElementById('proBadge').innerText")
        check("home: the last-days badge carries «۳۰٪»", "۳۰٪" in badge, badge)
        tab.eval_js("proSheet()")
        pause(tab, 1.6)
        o = tab.eval_js("""(()=>({banner:(document.querySelector('.ph-offer')||{}).innerText||'',
          tile:!!document.querySelector('.ph-tile.offer.on[data-v=yearly] .ph-tag.hot'),
          was:(document.querySelector('.ph-tile.offer .ph-tile-was')||{}).textContent||'',
          price:(document.querySelector('.ph-tile.offer .ph-tile-price')||{}).textContent||'',
          detail:document.querySelector('.ph-detail').innerText, dock:document.getElementById('phx-dock').innerText,
          hot:!!document.querySelector('#phx-dock .ph-cta.hot')}))()""")
        check("the offer: a fire banner with its name and 30%, the yearly tile chosen and marked, the old price struck",
              "جشنوارهٔ پاییز" in o["banner"] and "۳۰٪" in o["banner"] and o["tile"] and o["was"] == "۱۹ میلیون" and o["price"] == "۱۳٫۳ میلیون", o)
        check("…the saving in toman and the dock's hot button with «به‌جای ۱۹ میلیون»",
              "۵٬۷۰۰٬۰۰۰ تومان" in o["detail"] and "سود تو" in o["detail"] and "۱۳٬۳۰۰٬۰۰۰" in o["dock"] and "به‌جای ۱۹ میلیون" in o["dock"] and o["hot"], o)
        s1 = tab.eval_js("document.querySelector('.ph-count [data-seg=s]').textContent")
        pause(tab, 1.6)
        s2 = tab.eval_js("document.querySelector('.ph-count [data-seg=s]').textContent")
        real = tab.eval_js("S.data.billing.offers.yearly.ends_ts") - time.time()
        d = tab.eval_js("[...document.querySelectorAll('.ph-count [data-seg]')].map(e=>e.textContent)")
        dd = [int(x.translate(FA)) for x in d]
        check("the countdown runs, to the server's own end", s1 != s2 and abs(dd[0] * 86400 + dd[1] * 3600 + dd[2] * 60 + dd[3] - real) <= 2, (s1, s2, d, real))
        shot(tab, "offer-phone")
        tab.eval_js("document.querySelector('[data-act=hub-offer]').click()")
        until(tab, "HUB.page==='checkout'", 5)
        co = tab.eval_js("document.querySelector('.ph-checkout').innerText")
        check("«دریافت آفر» goes straight to paying for it: original, discount, price with the offer",
              "قیمت اصلی" in co and "تخفیف آفر" in co and "۱۳٬۳۰۰٬۰۰۰" in co and "جشنوارهٔ پاییز" in co, co)
        tab.eval_js("document.querySelector('[data-act=bill-method][data-v=card]').click()")
        pause(tab, .4)
        tab.eval_js("document.querySelector('#phx-dock [data-act=bill-create]').click()")
        until(tab, "HUB.page==='invoice' && !!document.querySelector('.ph-iv-sum')", 8)
        pause(tab, 1)
        row = B.db().execute("SELECT id, price_toman, offer_json FROM bl_invoice ORDER BY id DESC LIMIT 1").fetchone()
        ivs = tab.eval_js("document.querySelector('.ph-iv-sum').innerText")
        check("the invoice is the offer price, and says «جشنوارهٔ پاییز · ۳۰٪ تخفیف»",
              row["price_toman"] == 13300000 and "30" in row["offer_json"] and "جشنوارهٔ پاییز" in ivs and "۳۰٪ تخفیف" in ivs, (dict(row), ivs))
        pay = B.invoice_view({"owner": uid}, row["id"])["pay_toman"]
        check("card/IBAN payment leads with the exact rial amount and offers both destinations",
              tab.eval_js("document.querySelector('.ph-amount b').textContent.includes('ریال')")
              and tab.eval_js("document.querySelector('[data-act=bill-copy]').getAttribute('data-v')") == str(pay * 10)
              and tab.eval_js("document.querySelector('.iv-copy.card b').textContent") == "6037 9975 9942 3515"
              and "IR27 0560 6118 2800 5118 6706 01" in tab.eval_js("document.getElementById('iv-body').innerText"))
        shot(tab, "invoice-card-iban-rial")
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        # the announcement, and a tap on it
        draft = B.offer_broadcast_draft()
        B.offer_broadcast({"run": draft["run"]})
        tab.eval_js("notifSheet('all')")
        check("the announcement arrives with «مشاهدهٔ آفر»", until(tab, "!!document.querySelector('[data-act=notif-offer]')", 8))
        tab.eval_js("document.querySelector('[data-act=notif-offer]').click()")
        check("…which opens the plans", until(tab, "hubUp() && HUB.page==='home' && !!document.querySelector('.ph-offer')", 6))
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        # an offer with no countdown: «آفر ویژه… اما فرصت محدود»
        raw = B.offers_raw()
        raw["yearly"]["timer"] = False
        B.meta_put(B.OFFERS_KEY, raw)
        refresh()
        tab.eval_js("proSheet()")
        until(tab, "!!document.querySelector('.ph-offer-limited')", 8)
        lim = tab.eval_js("document.querySelector('.ph-offer-limited').textContent.trim()")
        check("an offer without a clock says «آفر ویژه… اما فرصت محدود» (and no longer «…تا آفر تمام نشده، بخر»)",
              lim == "آفر ویژه… اما فرصت محدود" and "بخر" not in tab.eval_js("document.getElementById('phx-page').innerText"), lim)
        shot(tab, "offer-no-timer")
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        raw["yearly"]["timer"] = True
        B.meta_put(B.OFFERS_KEY, raw)
        # the offer runs out while somebody is looking at it
        raw = B.offers_raw()
        raw["yearly"]["ends_ts"] = time.time() + 4
        B.meta_put(B.OFFERS_KEY, raw)
        refresh()
        tab.eval_js("proSheet()")
        check("the offer runs out on screen: the fire goes, the price is the price again",
              until(tab, "!document.querySelector('.ph-offer') && !document.querySelector('.ph-tile.offer') && document.getElementById('phx-dock').innerText.indexOf('۱۹٬۰۰۰٬۰۰۰')>=0", 14),
              tab.eval_js("document.getElementById('phx-dock').innerText"))
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        kept = B.invoice_view({"owner": uid}, row["id"])
        check("…while the invoice made during it keeps 13,300,000", kept["price_toman"] == 13300000 and kept["offer"]["pct"] == 30, kept.get("offer"))
        B.cancel_invoice({"owner": uid}, row["id"])
        # the console's form, round trip
        form = tab.eval_js("""(()=>{const b={prices:{monthly:1900000,yearly:19000000,lifetime:59000000},
            offers:{yearly:{on:true,price:9000000,title:'یلدا',timer:false,ends_ts:%d,end_date:'%s',end_time:'21:45',status:'active',pct:53,seconds_left:5000}},
            offer_broadcast:{run:'x',title:'🔥 یلدا',body:'متن',count:7,sent:null},worker:{ok:true},queue:[],invoices:[],card:{}};
          const hole=document.createElement('div');hole.id='probe_admin';document.body.appendChild(hole);hole.innerHTML=adminBillingHTML(b);
          document.querySelector('#abo_monthly .ab-offer-tick').click();
          setVal('abo_monthly_price','1500000');
          document.querySelector('[data-act=adm-offer-quick][data-v=monthly][data-h="24"]').click();
          const out=abOffersBody();hole.remove();return out})()""" % (int(time.time()) + 5000, (today + timedelta(days=1)).isoformat()))
        check("the console form reads back: the switch, the price, the Tehran end, the countdown switch, the name",
              form["yearly"] == {"on": True, "price": "9000000", "end_date": (today + timedelta(days=1)).isoformat(), "end_time": "21:45", "timer": False, "title": "یلدا"}
              and form["monthly"]["on"] and form["monthly"]["price"] == "1500000" and form["monthly"]["timer"]
              and form["lifetime"]["on"] is False, form)
        B.meta_put(B.OFFERS_KEY, {})
        refresh()

        # ── the notification tick survives a published release ──────────
        for i in range(3):
            gold_shop.billing_notification(uid, "اعلان %d" % i, "متن", ref="inv:%d" % (i + 50))
        tab.navigate(srv.base_url + "/apps/gold/")
        until(tab, "!!(window.S&&S.data)")
        pause(tab, 1.2)
        tab.eval_js("sessionStorage.setItem('probe-before-reload','1');"
                    "(()=>{const f=window.fetch;window.fetch=function(u,o){if(String(u).includes('notifications/read-all')&&!window.__once){window.__once=1;"
                    "return Promise.resolve(new Response(JSON.stringify({ok:false,release_changed:true,error:'نسخه تغییر کرده است.'}),{status:409,headers:{'Content-Type':'application/json'}}));}"
                    "return f.apply(this,arguments)};return 1})()")
        tab.eval_js("notifSheet()")
        until(tab, "document.querySelectorAll('.notif-card.unread').length>=3", 8)
        tab.eval_js("window.__marker=1;document.querySelector('[data-act=notif-read-all]').click()")
        reloaded = until(tab, "!window.__marker && !!(window.S&&S.data)", 12)
        check("a write refused because a new version was published reloads the app by itself", reloaded)
        check("…and the tick given before it lands after the reload",
              until(tab, "!localStorage.getItem('ayarNotifReads')", 10)
              and gold_shop.unread_notification_count(uid) == 0, gold_shop.unread_notification_count(uid))
        check("…with the notification centre open again", until(tab, "sheetIsUp() && !!document.getElementById('notifrows')", 6))

        check("no page exceptions", not tab.exceptions, tab.exceptions)
        errors = [t for k, t in tab.console_messages if k == "error" and "favicon" not in t and "409" not in t]
        check("no console errors", not errors, errors)
    print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
