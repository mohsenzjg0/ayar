#!/usr/bin/env python3
"""Regression for the home balance switch rebuilding the whole dashboard.

Before `balance_iban_checkout`, choosing «پول/طلا» replaced `.balance-tool`,
replayed its shimmer and then added a shared-layout ghost. To an eye that was
two loads. This drives the real page in Chromium and keeps screenshots when a
directory is supplied.

    python3 scripts/test-gold-balance-widget.py [/tmp/ayar-balance-shots]
"""
import base64
import json
import pathlib
import shutil
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from _cdp_driver import HeadlessChromium  # noqa: E402
from _test_server_harness import IsolatedServer  # noqa: E402

SHOTS = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % detail), flush=True)
    if not ok:
        FAILS.append(name)


def pause(tab, seconds):
    end = time.time() + seconds
    while time.time() < end:
        tab.drain_events(min(.2, end - time.time()))


def until(tab, code, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if tab.eval_js(code):
            return True
        pause(tab, .2)
    return False


def shot(tab, name):
    if not SHOTS:
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    data = tab.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
    (SHOTS / (name + ".png")).write_bytes(base64.b64decode(data["data"]))


def main():
    profile = tempfile.mkdtemp(prefix="ayar-balance-widget-")
    try:
        with IsolatedServer() as srv, HeadlessChromium(profile_dir=profile) as browser:
            tab = browser.new_tab()
            tab.enable_all()
            tab.send("Emulation.setDeviceMetricsOverride", {
                "width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
            tab.navigate(srv.base_url + "/login")
            tab.eval_js(
                "fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},"
                "body:JSON.stringify({username:%s,password:%s})}).then(r=>r.json())"
                % (json.dumps(srv.username), json.dumps(srv.password)), await_promise=True)
            tab.navigate(srv.base_url + "/apps/gold/")
            check("the real dashboard loads", until(tab,
                  "typeof S!=='undefined'&&!!S.data&&!!document.querySelector('.balance-tool')"))
            tab.eval_js("""(()=>{Object.assign(S.data.position,{net_money:284350000,cash:197000000,
              receivable:126500000,payable:39150000,net_gold:42.735,stock_gold:36.42,
              owed_to_us_gold:11.315,owed_by_us_gold:5,net_gold_value:418803000});render();
              window.__balanceFetch=0;const old=window.fetch;window.fetch=function(){window.__balanceFetch++;return old.apply(this,arguments)};return 1})()""")
            pause(tab, .3)

            geo = tab.eval_js("""(()=>{const w=document.querySelector('.balance-tool'),r=w.getBoundingClientRect();
              return {overflow:w.scrollWidth-w.clientWidth,left:r.left,right:r.right,width:r.width,
                buttons:w.querySelectorAll('.balance-tab').length,metrics:w.querySelectorAll('.balance-metric').length,
                loops:w.getAnimations({subtree:true}).filter(a=>a.effect&&a.effect.getTiming().iterations===Infinity).length}})()""")
            check("phone layout fits, with two choices and three compact facts",
                  geo["overflow"] <= 1 and geo["left"] >= -1 and geo["right"] <= 391
                  and geo["buttons"] == 2 and geo["metrics"] == 3, geo)
            check("the idle balance card runs no animation loop", geo["loops"] == 0, geo)
            shot(tab, "01-money-night-phone")

            switched = tab.eval_js("""(()=>{const root=document.querySelector('.balance-tool'),app=document.getElementById('app');
              window.__balanceRoot=root;window.__balanceAppFirst=app.firstElementChild;
              root.querySelector('[data-side=gold]').click();
              return {same:root===document.querySelector('.balance-tool'),side:root.dataset.balanceSide,
                gold:root.classList.contains('is-gold'),ghost:!!document.querySelector('.glide-ghost'),
                shimmer:root.getAnimations({subtree:true}).some(a=>a.animationName==='balanceShimmer'),
                fetches:window.__balanceFetch,label:root.querySelector('[data-bal-label]').textContent,
                pressed:root.querySelector('[data-side=gold]').getAttribute('aria-pressed')};})()""")
            pause(tab, .25)
            settled = tab.eval_js("({same:__balanceRoot===document.querySelector('.balance-tool'),"
                                  "sameFirst:__balanceAppFirst===document.getElementById('app').firstElementChild,"
                                  "ghost:!!document.querySelector('.glide-ghost'),fetches:__balanceFetch})")
            check("gold updates the existing widget — no dashboard rebuild",
                  switched["same"] and settled["same"] and settled["sameFirst"], (switched, settled))
            check("one tap causes no ghost, shimmer replay or network request",
                  not switched["ghost"] and not settled["ghost"] and not switched["shimmer"]
                  and settled["fetches"] == 0, (switched, settled))
            check("the accessible selected state and gold content change together",
                  switched["side"] == "gold" and switched["gold"] and switched["pressed"] == "true"
                  and switched["label"] == "خالص طلای تو", switched)
            shot(tab, "02-gold-night-phone")

            tab.eval_js("localStorage.setItem('goldTheme','light');applyTheme('light',false)")
            pause(tab, .2)
            shot(tab, "03-gold-day-phone")
            tab.send("Emulation.setDeviceMetricsOverride", {
                "width": 1366, "height": 800, "deviceScaleFactor": 1, "mobile": False})
            pause(tab, .25)
            desktop = tab.eval_js("""(()=>{const w=document.querySelector('.balance-tool');return {
              overflow:w.scrollWidth-w.clientWidth,r:w.getBoundingClientRect().toJSON(),
              font:parseFloat(getComputedStyle(w.querySelector('[data-bal-value]')).fontSize)}})()""")
            check("desktop card stays inside its column and keeps the hero readable",
                  desktop["overflow"] <= 1 and desktop["r"]["left"] >= 0
                  and desktop["r"]["right"] <= 1366 and desktop["font"] >= 23, desktop)
            shot(tab, "04-gold-day-desktop")
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    if FAILS:
        raise SystemExit("%d failed: %s" % (len(FAILS), ", ".join(FAILS)))
    print("PASS all balance-widget regression checks")


if __name__ == "__main__":
    main()
