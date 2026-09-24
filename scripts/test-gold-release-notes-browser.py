#!/usr/bin/env python3
"""«تغییرات نسخهٔ …» (update `release_versions`) in a real Chromium.

Mohsen, 2026-09-24: after a publish, a person who opens the updated app gets
ONE in-app card — «تغییرات نسخهٔ x», the bullets he wrote in «مرکز انتشار», and
a shiny green «فهمیدم» — never a push, never an email. Tapped once, it never
comes back; someone who skipped three versions sees only the last one; and it
has to look right on a phone, as a home-screen app and on a laptop.

The release gateway is what puts `window.__AYAR_RELEASE__` into the page on the
real sites. Here there is no gateway, so each phase injects that object the
same way, before the page's own scripts run.

    python3 scripts/test-gold-release-notes-browser.py [screenshot_dir]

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
PWA_CSS = ":root{--safe-t:47px!important;--win-safe-b:34px!important;--safe-b:34px!important}"
NOTES = ["ثبت چند واریزی، پرداخت یا حواله در یک فرم",
         "رفع اشکال نرخ در «اول در فرم ببینمش»",
         "«طلب‌های من» و «بدهی‌های من» در کارت تراز مالی"]


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)),
          flush=True)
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
    sizes = {"desktop": (1366, 800, 1, False), "small": (360, 640, 2, True),
             "phone": (390, 844, 2, True), "pwa": (390, 844, 3, True)}
    w, hgt, scale, mobile = sizes[kind]
    tab.send("Emulation.setDeviceMetricsOverride",
             {"width": w, "height": hgt, "deviceScaleFactor": scale, "mobile": mobile})
    tab.eval_js("""(()=>{let s=document.getElementById('pwa-sim');
      if(%s){if(!s){s=document.createElement('style');s.id='pwa-sim';document.head.appendChild(s)}s.textContent=%s;document.documentElement.classList.add('standalone')}
      else{if(s)s.remove();document.documentElement.classList.remove('standalone')}return 1})()"""
                % ("true" if kind == "pwa" else "false", json.dumps(PWA_CSS)))


class Release:
    """Stands in for the gateway: one injected `__AYAR_RELEASE__` per phase."""

    def __init__(self, tab):
        self.tab, self.ident = tab, None

    def set(self, cfg):
        if self.ident:
            self.tab.send("Page.removeScriptToEvaluateOnNewDocument",
                          {"identifier": self.ident})
            self.ident = None
        if cfg is not None:
            src = "window.__AYAR_RELEASE__=" + json.dumps(cfg, ensure_ascii=False) + ";"
            self.ident = self.tab.send("Page.addScriptToEvaluateOnNewDocument",
                                       {"source": src})["identifier"]


def cfg(seq, version, notes=NOTES, at=None, lane="stable", ahead=None):
    out = {"token": "t:1", "lane": lane, "version": version,
           "release": {"seq": seq, "version": version, "notes": list(notes),
                       "at": at if at is not None else int(time.time()) + 3600}}
    if ahead is not None:
        out["ahead"] = ahead
    return out


CARD = """(()=>{const s=document.getElementById('sheet'),b=document.getElementById('sheetbody');
  const rn=b&&b.querySelector('.rn');if(!rn||!s.classList.contains('open'))return null;
  const ok=rn.querySelector('.rn-ok'),r=ok.getBoundingClientRect(),x=s.querySelector('.grip .x');
  const cs=getComputedStyle(ok);
  return {title:rn.querySelector('.rn-h').textContent,items:[...rn.querySelectorAll('.rn-list li')].map(l=>l.textContent),
    button:ok.textContent,act:ok.getAttribute('data-act'),locked:s.classList.contains('locked'),
    xShown:!!x&&getComputedStyle(x).display!=='none',
    okTop:r.top,okBottom:r.bottom,okLeft:r.left,okRight:r.right,innerH:innerHeight,innerW:innerWidth,
    bg:cs.backgroundImage,color:cs.color,overX:b.scrollWidth-b.clientWidth,
    hit:(()=>{const e=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);return !!e&&(e===ok||ok.contains(e))})()}})()"""


def tap(tab, selector):
    r = tab.eval_js("""(()=>{const e=document.querySelector(%s);if(!e)return null;
      const r=e.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()"""
                    % json.dumps(selector))
    if not r:
        return False
    tab.dispatch_mouse("mouseMoved", r["x"], r["y"])
    tab.dispatch_mouse("mousePressed", r["x"], r["y"], button="left")
    tab.dispatch_mouse("mouseReleased", r["x"], r["y"], button="left")
    return True


def boot(tab, url):
    tab.navigate(url)
    until(tab, "!!(window.S&&S.data)")
    pause(tab, 1.6)


def main():
    profile = tempfile.mkdtemp(prefix="rel-notes-")
    try:
        return run(profile)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def run(profile):
    with IsolatedServer() as srv, HeadlessChromium(profile_dir=profile) as browser:
        srv.login()
        tab = browser.new_tab()
        tab.enable_all()
        rel = Release(tab)
        device(tab, "phone")
        app = srv.base_url + "/apps/gold/"
        tab.navigate(srv.base_url + "/apps/gold/login")
        signed = tab.eval_js(
            "fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({email:'rel@example.com',phone:'09121113344',password:'RelPass2026!x'})})"
            ".then(r=>r.json())", await_promise=True)
        check("a shopkeeper signs up", signed and signed.get("ok"), signed)

        # ── no gateway, no number: nothing at all ─────────────────────────
        rel.set(None)
        boot(tab, app)
        check("without the gateway's release there is no card",
              tab.eval_js(CARD) is None)
        who = tab.eval_js("S.data.release")
        check("the state says who this person is and that they have seen nothing",
              who and who.get("seen") == 0 and who.get("who") > 0 and who.get("joined") > 0, who)

        # ── the first open on a new version ───────────────────────────────
        rel.set(cfg(9, "1.8.0"))
        boot(tab, app)
        card = tab.eval_js(CARD)
        check("the card rises on its own", card is not None, card)
        if card:
            check("title is «تغییرات نسخهٔ ۱.۸.۰»",
                  card["title"].replace("‌", "") == "تغییرات نسخهٔ ۱.۸.۰", card["title"])
            check("each note is one bullet, in his order", card["items"] == NOTES, card["items"])
            check("one button, «فهمیدم»", card["button"] == "فهمیدم" and card["act"] == "rel-ack", card)
            check("it is locked: no ✕", card["locked"] and not card["xShown"], card)
            check("the button is green and glossy (a gradient, white text)",
                  "gradient" in card["bg"] and card["color"] in ("rgb(255, 255, 255)",), card)
            check("the button is on screen and is what a finger lands on",
                  card["hit"] and card["okBottom"] <= card["innerH"] and card["okTop"] >= 0, card)
            check("nothing wider than the screen", card["overX"] <= 1, card)
        for theme in ("dark", "light"):
            tab.eval_js("applyTheme(%s,false)" % json.dumps(theme))
            for kind in ("phone", "pwa", "small", "desktop"):
                device(tab, kind)
                pause(tab, .5)
                c = tab.eval_js(CARD)
                shot(tab, "card-%s-%s" % (theme, kind))
                check("%s/%s: card fits and the button can be tapped" % (theme, kind),
                      c and c["hit"] and c["okBottom"] <= c["innerH"] + .5 and c["overX"] <= 1
                      and c["okLeft"] >= 0 and c["okRight"] <= c["innerW"], c)
        device(tab, "pwa")
        pause(tab, .3)
        c = tab.eval_js(CARD)
        check("home-screen app: the button clears the home indicator",
              c and c["innerH"] - c["okBottom"] >= 34, c)
        tab.eval_js("applyTheme('dark',false)")
        device(tab, "phone")
        pause(tab, .3)

        # the other exits are shut
        tab.eval_js("document.querySelector('#sheet .bd').click()")
        tab.eval_js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))")
        tab.eval_js("closeSheet()")
        pause(tab, .8)
        check("scrim, Escape and a plain close do not dismiss it", tab.eval_js(CARD) is not None)

        # nothing keeps running once it has landed
        pause(tab, 2.2)
        running = tab.eval_js("document.getAnimations().filter(a=>a.playState==='running'"
                              "&&a.effect&&a.effect.getTiming().iterations===Infinity).map(a=>a.animationName)")
        glint = tab.eval_js("document.getAnimations().filter(a=>a.animationName==='rnGlint'"
                            "&&a.playState==='running').length")
        check("the glint played once and stopped; no endless animation", glint == 0 and not running,
              {"glint": glint, "running": running})

        # ── «فهمیدم» ─────────────────────────────────────────────────────
        check("tap «فهمیدم»", tap(tab, "#sheetbody .rn-ok"))
        pause(tab, 1.2)
        check("the card is gone", tab.eval_js(CARD) is None)
        check("the server remembers it for this person",
              srv_seen(tab) == 9, srv_seen(tab))
        local = tab.eval_js("relLocal(S.data.release.who)")
        check("the phone remembers it too, nothing pending", local == {"seq": 9, "pending": False}, local)

        boot(tab, app)
        check("reopening the app: not shown again", tab.eval_js(CARD) is None)
        tab.eval_js("localStorage.clear()")
        boot(tab, app)
        check("even on a wiped phone (the server's memory)", tab.eval_js(CARD) is None)

        # ── three versions later: only the last one ───────────────────────
        rel.set(cfg(12, "1.11.0", ["فقط آخرین نسخه"]))
        boot(tab, app)
        card = tab.eval_js(CARD)
        check("after skipping versions, only the latest one's notes",
              card and card["items"] == ["فقط آخرین نسخه"]
              and "۱.۱۱.۰" in card["title"], card)
        tab.eval_js("document.querySelector('#sheetbody .rn-ok').click()")
        pause(tab, 1)
        check("…acknowledged", srv_seen(tab) == 12, srv_seen(tab))
        # a rollback to an older version never brings an old note back
        rel.set(cfg(9, "1.8.0"))
        boot(tab, app)
        check("after a rollback, the older version's note does not come back",
              tab.eval_js(CARD) is None)

        # ── offline «فهمیدم»: counted here, sent later ────────────────────
        rel.set(cfg(13, "1.12.0", ["آفلاین"]))
        boot(tab, app)
        tab.eval_js("""(()=>{const f=window.fetch;window.fetch=function(u,o){
          if(String(u).indexOf('release/seen')>=0)return Promise.reject(new TypeError('offline'));
          return f.apply(this,arguments)}})()""")
        tab.eval_js("document.querySelector('#sheetbody .rn-ok').click()")
        pause(tab, 1)
        check("offline: the card still goes away", tab.eval_js(CARD) is None)
        check("offline: kept on the phone as pending",
              tab.eval_js("relLocal(S.data.release.who)") == {"seq": 13, "pending": True})
        check("offline: the server has not heard yet", srv_seen(tab) == 12, srv_seen(tab))
        boot(tab, app)
        check("back online: not shown again", tab.eval_js(CARD) is None)
        pause(tab, 1)
        check("back online: the tap reached the server", srv_seen(tab) == 13, srv_seen(tab))
        check("…and nothing is pending any more",
              tab.eval_js("relLocal(S.data.release.who)") == {"seq": 13, "pending": False})

        # ── a long note: the button never scrolls away ────────────────────
        long_notes = ["مورد %d — " % i + "توضیح بلندی دربارهٔ یک تغییر در دفتر " * 3 for i in range(20)]
        rel.set(cfg(14, "2.0.0", long_notes))
        for kind in ("small", "desktop"):
            device(tab, kind)
            boot(tab, app)
            c = tab.eval_js(CARD)
            shot(tab, "long-%s" % kind)
            check("%s, 20 long notes: the button is on screen before any scrolling" % kind,
                  c and c["hit"] and c["okBottom"] <= c["innerH"] + .5, c)
            tab.eval_js("document.getElementById('sheetbody').scrollTop=99999")
            pause(tab, .4)
            c2 = tab.eval_js(CARD)
            last = tab.eval_js("""(()=>{const l=[...document.querySelectorAll('#sheetbody .rn-list li')].pop().getBoundingClientRect(),
              b=document.querySelector('#sheetbody .rn-ok').getBoundingClientRect();return l.bottom<=b.top})()""")
            check("%s: scrolled to the end, the last note clears the button" % kind,
                  c2 and c2["hit"] and last, c2)
        device(tab, "phone")
        tab.eval_js("document.querySelector('#sheetbody .rn-ok').click()")
        pause(tab, 1)

        # ── the version at the end of تنظیمات ─────────────────────────────
        boot(tab, app)
        tab.eval_js("settingsSheet()")
        until(tab, "!!document.querySelector('#sheetbody .ver-foot')", 6)
        foot = tab.eval_js("""(()=>{const f=document.querySelector('#sheetbody .ver-foot');if(!f)return null;
          const all=[...document.querySelectorAll('#setall > *')];
          return {text:f.textContent,last:all[all.length-1]===f,link:!!f.querySelector('[data-act=rel-open]')}})()""")
        tab.eval_js("document.getElementById('sheetbody').scrollTop=99999")
        pause(tab, .4)
        shot(tab, "settings-version")
        check("تنظیمات ends with the version", foot and foot["last"] and "۲.۰.۰" in foot["text"], foot)
        check("…with «تغییرات این نسخه» to read the note again", foot and foot["link"], foot)
        tab.eval_js("document.getElementById('sheetbody').scrollTop=99999")
        tap(tab, "#sheetbody [data-act=rel-open]")
        pause(tab, 1)
        again = tab.eval_js(CARD)
        check("reading it again: an ordinary card with a ✕ and a way back",
              again and not again["locked"] and again["act"] == "rel-close"
              and tab.eval_js("SH.stack.length") == 1, again)
        tab.eval_js("document.querySelector('#sheetbody .rn-ok').click()")
        pause(tab, 1)
        check("…«فهمیدم» there goes back to تنظیمات",
              tab.eval_js("!!document.querySelector('#sheetbody .ver-foot')"))
        tab.eval_js("closeSheet()")
        pause(tab, .8)

        rel.set(cfg(14, "2.0.0", long_notes, lane="test", ahead=3))
        boot(tab, app)
        tab.eval_js("settingsSheet()")
        until(tab, "!!document.querySelector('#sheetbody .ver-foot')", 6)
        text = tab.eval_js("document.querySelector('#sheetbody .ver-foot').textContent")
        tab.eval_js("applyTheme('light',false);document.getElementById('sheetbody').scrollTop=99999")
        pause(tab, .4)
        shot(tab, "settings-version-test")
        tab.eval_js("applyTheme('dark',false)")
        check("the test site says so, and how far ahead of customers it is",
              text and "سایت تست" in text and "+ ۳ آپدیت" in text, text)
        tab.eval_js("closeSheet()")
        pause(tab, .8)

        # ── a brand-new account is not told what changed ──────────────────
        joined = tab.eval_js("S.data.release.joined")
        rel.set(cfg(15, "2.1.0", ["قبل از ثبت‌نام"], at=joined - 60))
        boot(tab, app)
        check("a version published before the account existed is not shown",
              tab.eval_js(CARD) is None)

        # ── it goes before an اعلام, and the اعلام follows it ────────────
        srv.post("/api/gold/notifications/send",
                 {"title": "اعلام تست", "body": "متن", "mode": "prominent", "audience": "all"})
        rel.set(cfg(16, "2.2.0", ["اول نسخه"]))
        boot(tab, app)
        c = tab.eval_js(CARD)
        check("the release note comes first", c is not None, c)
        tab.eval_js("document.querySelector('#sheetbody .rn-ok').click()")
        pause(tab, 1.4)
        nxt = tab.eval_js("(()=>{const b=document.getElementById('sheetbody');return b&&b.querySelector('[data-act=notif-ack]')?b.textContent:null})()")
        check("…then the waiting اعلام rises", nxt and "اعلام تست" in nxt, nxt)

    print("\n%d failure(s)" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


def srv_seen(tab):
    return tab.eval_js("fetch('/api/gold/state',{cache:'no-store'}).then(r=>r.json())"
                       ".then(j=>j.state.release.seen)", await_promise=True)


if __name__ == "__main__":
    sys.exit(main())
