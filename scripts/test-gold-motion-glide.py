#!/usr/bin/env python3
"""«عیار»: Shared-layout between choices and a cross-fade on changing icons
(update `motion_glide`), in a real Chromium on throwaway data.

Mohsen, 2026-09-14: «سوییچ پلن‌ها و همچنین سوییچ بین منوهای عیار باید با افکت
Shared-layout باشه» and «تمام دکمه‌های آیکون‌دار رو Cross fade پیاده کن».

What is pinned here, outside the Pro view (which has its own suite):
  • the desktop rail's capsule (#railpill) sits exactly on the chosen row,
    travels to the next one and follows the rail when it collapses — and the
    rows no longer paint their own highlight under it;
  • a segmented row and the balance tabs fly a copy of the «chosen» pill from
    the old button to the new one, and leave nothing behind;
  • the eye, sound, the password eye and the dock's «بیشتر» swap their picture
    as a cross-fade: two faces in one box for a moment, then one;
  • with the update HELD, none of it exists: the app is exactly as before.

    python3 scripts/test-gold-motion-glide.py [screenshot_dir]

Needs a real chromium: run it outside the tool sandbox.
"""
import base64
import json
import pathlib
import shutil
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _cdp_driver import HeadlessChromium  # noqa: E402
from _test_server_harness import IsolatedServer  # noqa: E402

SHOTS = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


def pause(tab, secs):
    end = time.time() + secs
    while time.time() < end:
        tab.drain_events(0.25)


def until(tab, js, secs=10):
    end = time.time() + secs
    while time.time() < end:
        if tab.eval_js(js):
            return True
        pause(tab, 0.2)
    return False


def shot(tab, name, clip=None):
    if not SHOTS:
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    params = {"format": "png"}
    if clip:
        r = tab.eval_js("(()=>{const b=document.querySelector(%s).getBoundingClientRect();return [b.left,b.top,b.width,b.height]})()" % json.dumps(clip))
        params["clip"] = {"x": r[0], "y": r[1], "width": r[2], "height": r[3], "scale": 2}
    data = tab.send("Page.captureScreenshot", params)
    (SHOTS / (name + ".png")).write_bytes(base64.b64decode(data["data"]))


def desktop(tab):
    tab.send("Emulation.setDeviceMetricsOverride", {"width": 1366, "height": 800, "deviceScaleFactor": 1, "mobile": False})


def phone(tab):
    tab.send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})


def open_shop(srv, tab, email):
    tab.navigate(srv.base_url + "/apps/gold/login")
    tab.eval_js("fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
                "body:JSON.stringify({email:%s,phone:'09121113377',password:'GlidePass2026!x'})}).then(r=>r.json())" % json.dumps(email),
                await_promise=True)
    tab.navigate(srv.base_url + "/apps/gold/")
    until(tab, "!!(window.S&&S.data)")
    pause(tab, 1.2)


PILL = """(()=>{const p=document.getElementById('railpill'),on=document.querySelector('#navlayer .n.on');
  const a=p.getBoundingClientRect(),b=on.getBoundingClientRect();
  return {pill:[a.top,a.height,a.left,a.width],row:[b.top,b.height,b.left,b.width],shown:getComputedStyle(p).opacity==='1'&&getComputedStyle(p).display!=='none',
    rowBg:getComputedStyle(on).backgroundImage,view:S.view}})()"""


def aligned(p):
    return all(abs(p["pill"][i] - p["row"][i]) <= 1.5 for i in range(4))


def run_on(srv, tab):
    check("the update is on for this test site", tab.eval_js("F('motion_glide') && document.documentElement.classList.contains('mglide')"))

    # ── the desktop rail ─────────────────────────────────────────────────
    desktop(tab)
    tab.eval_js("document.querySelector('#navlayer .n[data-v=home]').click()")
    pause(tab, 1)
    p = tab.eval_js(PILL)
    check("rail: the capsule sits exactly on the chosen row", p["shown"] and aligned(p), p)
    check("…and the row paints no highlight of its own under it", p["rowBg"] == "none", p["rowBg"])
    start = p["pill"][0]
    tab.eval_js("document.querySelector('#navlayer .n[data-v=tools]').click()")
    pause(tab, .12)
    mid = tab.eval_js(PILL)
    check("rail: choosing «ابزار» — the capsule is on its way, between the two rows",
          start < mid["pill"][0] < mid["row"][0] + 12 and not aligned(mid), (start, mid))
    shot(tab, "rail-flight", "#navlayer")
    pause(tab, .8)
    p = tab.eval_js(PILL)
    check("…and lands on «ابزار»", p["view"] == "tools" and aligned(p), p)
    tab.eval_js("document.getElementById('railtoggle').click()")
    pause(tab, .7)
    p = tab.eval_js(PILL)
    check("rail collapsed: the capsule is the width of the narrow row", aligned(p), p)
    shot(tab, "rail-shut", "#navlayer")
    tab.eval_js("document.getElementById('railtoggle').click()")
    pause(tab, .7)
    tab.eval_js("document.querySelector('#navlayer .n[data-v=cust]').click()")
    pause(tab, .9)
    check("…opened again and moved to «مشتری»: still exactly on the row", aligned(tab.eval_js(PILL)))

    # ── the phone: the dock's fifth slot, the eye, sound ─────────────────
    phone(tab)
    pause(tab, .6)
    check("phone: no rail capsule", tab.eval_js("getComputedStyle(document.getElementById('railpill')).display==='none'"))
    tab.eval_js("document.querySelector('#navlayer .n[data-v=home]').click()")
    pause(tab, .8)
    tab.eval_js("document.getElementById('navMoreTrigger').click()")
    pause(tab, .5)
    swap = tab.eval_js("""(()=>{document.querySelector('#navmore .n[data-v=tools]').click();
      const ic=document.getElementById('navMoreIcon');return {out:ic.querySelectorAll(':scope > .xf-out').length,inn:ic.querySelectorAll(':scope > .xf-in').length,
      anim:[...ic.querySelectorAll('.xf-in,.xf-out')].map(e=>e.getAnimations().map(a=>a.animationName).join('')).join(',')}})()""")
    check("dock: «بیشتر» turns into «ابزار» as a cross-fade — old picture out, new one in, same box",
          swap["out"] == 1 and swap["inn"] >= 1 and "xfOut" in swap["anim"] and "xfIn" in swap["anim"], swap)
    pause(tab, .6)
    check("…and settles to one picture and the new name",
          tab.eval_js("!document.querySelector('#navMoreIcon .xf-out') && document.getElementById('navMoreLabel').textContent.trim()==='ابزار'"))
    tab.eval_js("document.querySelector('#navlayer .n[data-v=home]').click()")
    pause(tab, .9)
    tab.eval_js("document.getElementById('stage').scrollTop=0")
    eye = tab.eval_js("""(()=>{const b=document.getElementById('privBtn');b.click();
      return {out:b.querySelectorAll(':scope > .xf-out svg').length,inn:b.querySelectorAll(':scope > .xf-in').length}})()""")
    check("the eye: open eye out, crossed eye in", eye["out"] == 1 and eye["inn"] == 1, eye)
    pause(tab, .6)
    check("…one picture after", tab.eval_js("document.getElementById('privBtn').querySelectorAll('svg').length===1"))
    tab.eval_js("document.getElementById('privBtn').click()")
    pause(tab, .6)
    fx = tab.eval_js("""(()=>{const b=document.getElementById('fxBtn'),on=b.querySelector('[data-fx-on]'),off=b.querySelector('[data-fx-off]');
      b.classList.add('muted');void b.offsetWidth;
      return new Promise(r=>setTimeout(()=>{const res={onAnims:on.getAnimations().map(a=>a.transitionProperty),offShown:getComputedStyle(off).display,
        offOpacity:parseFloat(getComputedStyle(off).opacity),onOpacity:parseFloat(getComputedStyle(on).opacity)};b.classList.toggle('muted',!fxSoundOn());r(res)},90))})()""", await_promise=True)
    check("sound: both faces stay in the box and trade places by fading (no display:none jump)",
          fx["offShown"] != "none" and "opacity" in fx["onAnims"] and 0 < fx["offOpacity"] < 1 and 0 < fx["onOpacity"] < 1, fx)
    tab.eval_js("(()=>{const b=document.createElement('button');b.dataset.act='pass-sheet';b.id='probe_pass';document.body.appendChild(b);b.click();b.remove();return 1})()")
    until(tab, "!!document.querySelector('.pw-toggle')", 5)
    pause(tab, .6)
    pw = tab.eval_js("""(()=>{const t=document.querySelector('.pw-toggle');t.click();const s=t.querySelector('.eye-show'),h=t.querySelector('.eye-hide');
      return new Promise(r=>setTimeout(()=>r({showDisp:getComputedStyle(s).display,hideDisp:getComputedStyle(h).display,showHidden:s.hasAttribute('hidden')&&!h.hasAttribute('hidden'),
        moving:s.getAnimations().length+h.getAnimations().length,type:t.closest('.pw-wrap').querySelector('input').type}),80))})()""", await_promise=True)
    check("password eye: both drawings stay drawn and cross-fade while the field turns to text",
          pw["showDisp"] != "none" and pw["hideDisp"] != "none" and pw["showHidden"] and pw["moving"] >= 2 and pw["type"] == "text", pw)
    tab.eval_js("closeSheet()")
    pause(tab, .8)

    # ── a segmented row and the balance tabs ─────────────────────────────
    tabs = until(tab, "!!document.querySelector('.balance-tabs')", 4)
    if tabs:
        tab.eval_js("document.querySelector('.balance-tabs').scrollIntoView({block:'center'})")
        pause(tab, .4)
        got = tab.eval_js("""(()=>{const g=document.querySelector('.balance-tabs'),from=g.querySelector('.active'),to=[...g.querySelectorAll('button')].find(b=>b!==from);
          window.__glide=null;const mo=new MutationObserver(()=>{const gh=document.querySelector('.balance-tabs > .glide-ghost.fill');
            if(gh&&!window.__glide){const k=gh.getAnimations()[0].effect.getKeyframes(),m=String(k[0].transform||'').match(/translate\\((-?[\\d.]+)px/);
              window.__glide={from:k[0].left||null,to:k[k.length-1].left||null,tx:m?parseFloat(m[1]):null,at:gh.style.left,bg:gh.style.backgroundColor}}});
          mo.observe(document.getElementById('app'),{subtree:true,childList:true});window.__mo=mo;
          const f=from.offsetLeft,t=to.offsetLeft;to.click();return {f:f,t:t}})()""")
        pause(tab, .15)
        seen = tab.eval_js("window.__glide")
        # Two tabs of one size: the pill sits on the new tab and slides there by
        # transform (compositor only); two sizes still animate the box itself.
        flew = bool(seen) and ((seen.get("from") == "%dpx" % got["f"] and seen.get("to") == "%dpx" % got["t"])
                               or (seen.get("tx") is not None and seen.get("at") == "%dpx" % got["t"]
                                   and abs(seen["tx"] - (got["f"] - got["t"])) <= 1))
        check("balance tabs: the chosen pill flies from «پول» to «طلا»", flew, (got, seen))
        pause(tab, .9)
        check("…and leaves nothing behind", tab.eval_js("!document.querySelector('.glide-ghost') && !document.querySelector('.glide-to')"))
        tab.eval_js("window.__mo&&window.__mo.disconnect()")
    else:
        check("the balance tabs are on the home screen", False)

    # any segmented row the app shows
    found = None
    for view in ("home", "cust", "stock", "bal", "flow", "ana", "tools", "melt", "invest"):
        tab.eval_js("S.view=%s;render();document.getElementById('stage').scrollTop=0" % json.dumps(view))
        pause(tab, .7)
        if tab.eval_js("[...document.querySelectorAll('#app .seg')].some(s=>s.querySelectorAll(':scope > button').length>1&&s.querySelector(':scope > button.on'))"):
            found = view
            break
    if found:
        got = tab.eval_js("""(()=>{const g=[...document.querySelectorAll('#app .seg')].find(s=>s.querySelectorAll(':scope > button').length>1&&s.querySelector(':scope > button.on'));
          g.scrollIntoView({block:'center'});const to=[...g.querySelectorAll(':scope > button')].find(b=>!b.classList.contains('on'));
          window.__seg=null;const mo=new MutationObserver(()=>{const gh=document.querySelector('.seg > .glide-ghost.fill');if(gh&&!window.__seg)window.__seg=gh.style.backgroundImage||gh.style.backgroundColor});
          mo.observe(document.getElementById('app'),{subtree:true,childList:true,attributes:false});window.__mo2=mo;to.click();return to.textContent})()""")
        pause(tab, .3)
        check("a segmented row (%s: «%s»): the chosen pill travels" % (found, got), bool(tab.eval_js("window.__seg")), tab.eval_js("window.__seg"))
        pause(tab, .9)
        check("…and leaves nothing behind", tab.eval_js("!document.querySelector('.glide-ghost') && !document.querySelector('.glide-to')"))
        tab.eval_js("window.__mo2&&window.__mo2.disconnect()")
    else:
        print("SKIP no segmented row on a fresh shop's screens")
    tab.eval_js("S.view='home';render()")


def run_held(srv, tab):
    check("held: the update is off and the page carries no trace of it",
          tab.eval_js("!F('motion_glide') && !document.documentElement.classList.contains('mglide')"))
    desktop(tab)
    tab.eval_js("document.querySelector('#navlayer .n[data-v=cust]').click()")
    pause(tab, .8)
    rail = tab.eval_js("[getComputedStyle(document.getElementById('railpill')).display, getComputedStyle(document.querySelector('#navlayer .n.on')).backgroundImage]")
    check("held rail: no capsule, the chosen row paints its own highlight as before",
          rail[0] == "none" and rail[1].startswith("linear-gradient"), rail)
    phone(tab)
    tab.eval_js("document.querySelector('#navlayer .n[data-v=home]').click()")
    pause(tab, .9)
    eye = tab.eval_js("(()=>{const b=document.getElementById('privBtn');b.click();return b.querySelectorAll('.xf-out').length})()")
    check("held eye: swaps at once, as before", eye == 0, eye)
    tab.eval_js("document.getElementById('privBtn').click()")
    if tab.eval_js("!!document.querySelector('.balance-tabs')"):
        ghost = tab.eval_js("""(()=>{const g=document.querySelector('.balance-tabs');[...g.querySelectorAll('button')].find(b=>!b.classList.contains('active')).click();
          return new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(!!document.querySelector('.glide-ghost')))))})()""", await_promise=True)
        check("held balance tabs: no flying pill", not ghost)


def main():
    profile = tempfile.mkdtemp(prefix="motion-glide-")
    try:
        with IsolatedServer() as srv, HeadlessChromium(profile_dir=profile) as browser:
            srv.login()
            tab = browser.new_tab()
            tab.enable_all()
            phone(tab)
            open_shop(srv, tab, "glide@example.com")
            run_on(srv, tab)
            check("no page exceptions", not tab.exceptions, tab.exceptions)
        with IsolatedServer(extra_env={"AYAR_PREVIEW_HOLD": "motion_glide"}) as srv, HeadlessChromium(profile_dir=profile + "-held") as browser:
            srv.login()
            tab = browser.new_tab()
            tab.enable_all()
            phone(tab)
            open_shop(srv, tab, "glide-held@example.com")
            run_held(srv, tab)
            check("held: no page exceptions", not tab.exceptions, tab.exceptions)
    finally:
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(profile + "-held", ignore_errors=True)
    print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
