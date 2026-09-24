#!/usr/bin/env python3
"""عیار's button kit: every account gets it, and it decorates nothing twice.

The kit (gold primary, tinted ghost with an icon tile, eight accented quick
actions) was gated to the one account designing it while it was being drawn.
It ships to everybody since 2026-09-08, so what this suite proves changed with
it: the class rides on <html> in the file rather than arriving from a session,
and an ordinary shopkeeper, a manager and both admins see exactly the same
buttons. It still measures the things that only a browser can answer — real
password toggles, no clipped label at four widths in both themes, contrast on
every accent, and the cost of decorating a screenful.

It also covers the horizontal-scroll gutter on «مطالبات» and «روند بازار»: the
two buttons that scroll a chip strip must sit BESIDE the strip, never over the
chip you were reaching for, and must know which of them can still move.

All accounts and sample entries live in IsolatedServer's temporary database.
Only selected screenshots survive, in the explicitly supplied output folder.
Run: python3 scripts/test-gold-button-kit.py [screenshot-directory]
"""
import base64
import json
import os
import pathlib
import subprocess
import sys
import tempfile

from _cdp_driver import HeadlessChromium
from _test_server_harness import IsolatedServer

PASSWORD = "UI-test-only-2026"
BAD = []


def check(label, ok, detail=None):
    print(("PASS " if ok else "FAIL ") + label, flush=True)
    if not ok:
        BAD.append(label)
        print(detail, flush=True)


def seed(srv):
    env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir), GOLD_RATE_ONLINE="0")
    script = """
import sys
sys.path.insert(0, '/opt/mohsen-app/scripts')
import gold_shop as g, json
import _gold_demo_fixture as fx
for name in ('mohsenadmin','otheradmin'):
    g.provision_admin(name, 'UI-test-only-2026')
ids={}
for name in ('keeper','manager'):
    ids[name]=g.admin_create_user({'username':name,'password':'UI-test-only-2026',
        'email':name+'@example.test','phone':'0912000000'+str(len(ids)+1),
        'plan':'pro','display':'mohsenadmin'})
    fx.seed(ids[name])
fx.seed(0)
print(json.dumps(ids))
"""
    p = subprocess.run([sys.executable, "-c", script], cwd="/opt/mohsen-app",
                       env=env, text=True, capture_output=True, check=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


def login(tab, srv, username):
    tab.send("Network.clearBrowserCookies", {})
    tab.navigate(srv.base_url + "/apps/gold/login")
    result = tab.eval_js(
        "fetch('/api/gold/auth/login',{method:'POST',headers:"
        "{'Content-Type':'application/json'},body:JSON.stringify(%s)})"
        ".then(r=>r.json())" % json.dumps({"username": username + "@example.test"
                                          if username in ("keeper", "manager") else username,
                                          "password": PASSWORD}),
        await_promise=True)
    check("login " + username, result.get("ok"), result)
    tab.navigate(srv.base_url + "/apps/gold/?app=1")
    tab.eval_js("localStorage.setItem('goldInstallPromoDismissedAt',Date.now());"
                "localStorage.setItem('goldFxMotion','off');"
                "document.documentElement.classList.add('motion-off');")
    ready(tab)
    return tab.eval_js("S.data && S.data.session")


def ready(tab):
    tab.eval_js("""new Promise((resolve,reject)=>{
      let start=Date.now();function poll(){
        if(window.S && S.data){render();resolve(true);return;}
        if(Date.now()-start>12000){reject(new Error('app did not load'));return;}
        setTimeout(poll,50);
      }poll();
    })""", await_promise=True)
    tab.drain_events(.2)


def shot(tab, out, name, js=""):
    if js:
        tab.eval_js(js)
    tab.drain_events(.2)
    path = out / (name + ".png")
    path.write_bytes(base64.b64decode(tab.screenshot_png_b64()))
    print("SHOT " + str(path), flush=True)


def main():
    out = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(
        tempfile.mkdtemp(prefix="ayar-buttons-verified-"))
    out.mkdir(parents=True, exist_ok=True)
    with IsolatedServer(extra_env={"GOLD_ADMINS": "mohsenadmin,otheradmin",
                                  "GOLD_MANAGERS": "manager"}) as srv, HeadlessChromium() as browser:
        ids = seed(srv)
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/apps/gold/login")
        eyes = tab.eval_js("""(()=>{
          let results=[];
          document.querySelectorAll('.pw-toggle').forEach(b=>{
            let inp=b.closest('.pw-wrap').querySelector('input');inp.value='test-secret';
            let states=[];
            for(let i=0;i<4;i++){
              b.click();let visible=i%2===0;
              states.push(inp.type===(visible?'text':'password') &&
                inp.value==='test-secret' &&
                b.getAttribute('aria-pressed')===String(visible) &&
                b.querySelector('.eye-show').hasAttribute('hidden')===visible &&
                b.querySelector('.eye-hide').hasAttribute('hidden')===!visible &&
                getComputedStyle(b.querySelector(visible?'.eye-hide':'.eye-show')).display!=='none');
            }
            results.push({id:inp.id,ok:states.every(Boolean),keyboard:b.tabIndex===0});
          });return results;
        })()""")
        check("all five password controls alternate actual visible SVGs", len(eyes) == 5
              and all(e["ok"] and e["keyboard"] for e in eyes), eyes)
        tab.eval_js("document.getElementById('i_pass').value='test-secret';"
                    "document.querySelector('.pw-toggle').focus()")
        tab.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Enter",
                 "code": "Enter", "windowsVirtualKeyCode": 13})
        tab.send("Input.dispatchKeyEvent", {"type": "char", "text": "\r"})
        tab.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter",
                 "code": "Enter", "windowsVirtualKeyCode": 13})
        check("keyboard Enter toggles password without submitting", tab.eval_js(
            "document.getElementById('i_pass').type==='text' && !busy"),
            tab.eval_js("({type:document.getElementById('i_pass').type,busy:busy,"
                        "focus:document.activeElement.className})"))
        shot(tab, out, "login-visible")
        tab.eval_js("document.querySelector('.pw-toggle').click()")
        shot(tab, out, "login-hidden")

        session = login(tab, srv, "mohsenadmin")
        # The look is not a permission any more. Nothing in the session says
        # anything about it, and nothing has to: it is in the page's own markup.
        check("no account is singled out by the session", "ui_preview" not in session,
              session)
        check("the kit is on the element before the first paint", tab.eval_js(
            "document.documentElement.classList.contains('expressive')"))
        tab.eval_js("render();EXPORT.on={};exportSheet()")
        check("empty export has no removed instruction or blank note", tab.eval_js(
            "document.getElementById('ex_note').hidden && "
            "document.getElementById('ex_note').textContent==='' && "
            "document.getElementById('ex_go').classList.contains('dim')"))
        tab.eval_js("document.querySelector('[data-act=ex-one]').click()")
        check("export selection still enables action and count", tab.eval_js(
            "!document.getElementById('ex_note').hidden && exportCount()===1 && "
            "!document.getElementById('ex_go').classList.contains('dim')"))
        tab.eval_js("document.querySelector('[data-act=ex-one]').click()")
        check("clearing export selection hides note again", tab.eval_js(
            "document.getElementById('ex_note').hidden && exportCount()===0"))
        shot(tab, out, "export")
        tab.eval_js("closeSheet(false,true)")
        tab.drain_events(.4)

        # Scope follows the signed-in person even while viewing another ledger.
        result = tab.eval_js("api('admin/view',{id:%d}).then(j=>j.state.session)" % ids["keeper"],
                             await_promise=True)
        check("stepping into another ledger changes nothing about the look",
              "ui_preview" not in result and tab.eval_js(
                  "document.documentElement.classList.contains('expressive')"), result)
        tab.eval_js("api('admin/view',{id:0}).then(()=>render())", await_promise=True)

        # All destinations, both themes and phone/tablet/desktop widths.
        failures = []
        for width in (360, 390, 768, 1440):
            tab.set_viewport(width, 960 if width >= 768 else 844)
            for theme in ("dark", "light"):
                for view in ("home", "cust", "bank", "flow", "invest", "stock",
                             "melt", "bal", "ana", "ai", "tag", "tools"):
                    tab.eval_js("closeSheet(false,true);setNavMore(false);"
                                "applyTheme(%s,false);S.view=%s;render();"
                                "document.getElementById('stage').scrollTop=0" %
                                (json.dumps(theme), json.dumps(view)))
                    tab.drain_events(.08)
                    geometry = tab.eval_js("""(()=>{
                      let bad=[];
                      document.querySelectorAll('#app .btn,#app .qa,#app .more').forEach(e=>{
                        let r=e.getBoundingClientRect();if(!r.width||!r.height)return;
                        if(r.left < -1 || r.right > innerWidth+1 || e.scrollWidth>e.clientWidth+2)
                          bad.push({act:e.dataset.act,text:e.textContent.trim(),x:r.left,w:r.width,
                            scroll:e.scrollWidth,client:e.clientWidth});
                      });return bad;
                    })()""")
                    if geometry:
                        failures.append([width, theme, view, geometry])
                if width in (390, 1440):
                    tab.eval_js("S.view='home';render();document.getElementById('stage').scrollTop=0")
                    shot(tab, out, "home-%s-%s" % (width, theme))
                    tab.eval_js("document.querySelector('.quick-card').scrollIntoView({block:'start'})")
                    shot(tab, out, "actions-%s-%s" % (width, theme))
        check("96 page/theme/viewport combinations have no clipped buttons", not failures, failures)

        tab.set_viewport(390, 844)
        tab.eval_js("applyTheme('dark',false);S.view='home';render();settingsSheet()")
        tab.drain_events(.6)
        shot(tab, out, "settings")
        tab.eval_js("document.querySelector('[data-act=export-sheet]').scrollIntoView({block:'center'})")
        shot(tab, out, "settings-actions")
        tab.eval_js("closeSheet(false,true);S.view='home';render()")
        tab.drain_events(.3)
        # A click on the new glyph must still reach the original delegated action.
        tab.eval_js("document.querySelector('.qa[data-kind=buy] .ic svg').dispatchEvent("
                    "new MouseEvent('click',{bubbles:true}))")
        tab.drain_events(.5)
        check("clicking quick-action SVG opens the existing transaction form", tab.eval_js(
            "document.getElementById('sheet').classList.contains('open') && "
            "!!document.querySelector('[data-act=save-txn]')"))
        shot(tab, out, "transaction")
        tab.eval_js("closeSheet(false,true);S.view='home';render()")
        identity = tab.eval_js("""(()=>{
          let b=document.querySelector('.qa');b.__kept=true;render();render();
          return document.querySelector('.qa')===b && b.__kept &&
            !document.querySelector('.pv-icon .pv-icon');
        })()""")
        check("repeated rendering preserves buttons and never duplicates icons", identity)
        # A failed send is mocked locally; no message leaves the test browser.
        failure = tab.eval_js("""(async()=>{
          ticketSheet();document.getElementById('tk_email').value='test@example.test';
          document.getElementById('tk_msg').value='Isolated UI failure test';
          let b=document.getElementById('tk_submit'),before=b.innerHTML,realApi=api;
          let rejectSend;api=()=>new Promise((resolve,reject)=>{rejectSend=reject;});
          try{
            ticketSubmit();let blocked=b.disabled;
            rejectSend(new Error('test-only failure'));await new Promise(r=>setTimeout(r,0));
            return {blocked:blocked,restored:!b.disabled && b.innerHTML===before};
          }finally{api=realApi;closeSheet(false,true);}
        })()""", await_promise=True)
        check("loading and error preserve button behavior and icon", failure["blocked"]
              and failure["restored"], failure)
        tab.eval_js("S.view='home';render();document.documentElement.classList.remove('motion-off')")
        tab.send("Emulation.setEmulatedMedia", {"features": [
            {"name": "prefers-reduced-motion", "value": "reduce"}]})
        check("reduced-motion disables added button transitions", tab.eval_js(
            "getComputedStyle(document.querySelector('.qa')).transitionDuration==='0s'"))
        contrast = tab.eval_js("""(()=>{
          function rgb(s){let c=document.createElement('canvas').getContext('2d');
            c.fillStyle=s;c.fillRect(0,0,1,1);return Array.from(c.getImageData(0,0,1,1).data).slice(0,3);}
          function lum(v){return v.map(x=>{x/=255;return x<=.04045?x/12.92:Math.pow((x+.055)/1.055,2.4);})
            .reduce((s,x,i)=>s+x*[.2126,.7152,.0722][i],0);}
          function ratio(a,b){let x=lum(rgb(a)),y=lum(rgb(b));return (Math.max(x,y)+.05)/(Math.min(x,y)+.05);}
          let result=[];
          for(let theme of ['dark','light']){
            applyTheme(theme,false);let s=getComputedStyle(document.documentElement);
            let val=k=>s.getPropertyValue(k).trim();
            let primary=ratio(val('--pv-gold-ink'),val('--pv-gold-end'));
            let tones=['gold','teal','blue','purple','rose','copper'].map(t=>({tone:t,
              ratio:ratio(val('--pv-'+t),val('--surface2'))}));
            result.push({theme,primary,tones});
          }return result;
        })()""")
        check("both themes have readable primary labels and semantic icons",
              all(x["primary"] >= 4.5 and all(t["ratio"] >= 4.5 for t in x["tones"])
                  for x in contrast), contrast)
        cost = tab.eval_js("""(()=>{
          let html=viewHome(S.data),samples=[];
          for(let i=0;i<20;i++){let t=performance.now();decorateButtons(html);samples.push(performance.now()-t);}
          samples.sort((a,b)=>a-b);return {median_ms:samples[10],p95_ms:samples[18]};
        })()""")
        print("Decoration timing: " + json.dumps(cost), flush=True)
        # Decorating is real work, so a repaint that changes NOTHING must not
        # pay for it: the bail-out compares the raw markup, before decoration.
        check("an unchanged repaint does no decoration at all", tab.eval_js("""(()=>{
          let app=document.getElementById('app'), real=window.decorateButtons, calls=0;
          window.decorateButtons=function(h){calls++;return real(h);};
          try{ render(); render(); return calls===0; }
          finally{ window.decorateButtons=real; }
        })()"""))

        # ── the gutter beside a chip strip ────────────────────────────────
        # «مطالبات» and «روند بازار» scroll sideways and nothing on a phone
        # says so. Two buttons say it — from BESIDE the strip. The first
        # version put them over its two ends, and measured 14px of «پول»
        # underneath one: the chip you were reaching for was the one the
        # affordance swallowed.
        tab.eval_js("applyTheme('dark',false);closeSheet(false,true);"
                    "S.view='ana';render()")
        tab.drain_events(.7)
        strips = tab.eval_js("""(()=>{
          let out=[];
          document.querySelectorAll('.hscroll-wrap').forEach(w=>{
            w.scrollIntoView({block:'center'});
            let s=w.querySelector('.claimseg'), sr=s.getBoundingClientRect();
            let arrows=[...w.querySelectorAll('.hscroll-arrow')].map(a=>{
              let r=a.getBoundingClientRect();
              return {cls:a.className.replace('hscroll-arrow ',''), hidden:a.hidden,
                      disabled:a.getAttribute('aria-disabled'),
                      opacity:Number(getComputedStyle(a).opacity),
                      intrudes: !a.hidden && r.right>sr.left+1 && r.left<sr.right-1};});
            let swallowed=[...s.querySelectorAll('button')].filter(c=>{
              let rc=c.getBoundingClientRect();
              let x=(Math.max(rc.left,sr.left+2)+Math.min(rc.right,sr.right-2))/2;
              if(x<sr.left||x>sr.right) return false;
              let el=document.elementFromPoint(x,(sr.top+sr.bottom)/2);
              return !!(el&&el.closest('.hscroll-arrow'));}).map(c=>c.textContent.trim());
            out.push({id:s.id, scrollable:s.scrollWidth>s.clientWidth+2,
                      arrows, swallowed});});
          return out;})()""")
        check("both strips overflow, so both have a gutter",
              len(strips) == 2 and all(x["scrollable"] and
                  all(not a["hidden"] for a in x["arrows"]) for x in strips), strips)
        check("no scroll button sits over the strip or eats a chip",
              all(not any(a["intrudes"] for a in x["arrows"]) and not x["swallowed"]
                  for x in strips), strips)
        check("at the start of a strip only the forward button is live",
              all([a["disabled"] for a in x["arrows"]] == ["true", "false"]
                  and x["arrows"][0]["opacity"] < 0.6
                  and x["arrows"][1]["opacity"] > 0.9 for x in strips), strips)
        shot(tab, out, "strip-gutter")
        moved = tab.eval_js("""(async()=>{
          let s=document.getElementById('clmseg'), before=s.scrollLeft;
          document.querySelector('.hscroll-wrap .hscroll-arrow.left').click();
          await new Promise(r=>setTimeout(r,700));
          let after=s.scrollLeft;
          render(); await new Promise(r=>setTimeout(r,250));
          let arrows=[...document.querySelectorAll(
            '.hscroll-wrap .hscroll-arrow')].slice(0,2).map(a=>a.getAttribute('aria-disabled'));
          return {before, after, kept:s.scrollLeft===after, arrows};
        })()""", await_promise=True)
        check("the button really scrolls, and a repaint keeps where it got to",
              abs(moved["after"] - moved["before"]) > 50 and moved["kept"]
              and moved["arrows"] == ["false", "false"], moved)
        check("a strip with nothing to scroll shows no gutter at all", tab.eval_js("""(()=>{
          let s=document.getElementById('trendseg');
          [...s.children].slice(3).forEach(c=>c.remove());
          syncHScrollCues();
          let a=[...s.closest('.hscroll-wrap').querySelectorAll('.hscroll-arrow')];
          return s.scrollWidth<=s.clientWidth+2 && a.every(b=>b.hidden);})()"""))

        # ── every account, the same buttons ───────────────────────────────
        for username in ("keeper", "manager", "otheradmin"):
            session = login(tab, srv, username)
            check(username + " gets the same kit as everybody else",
                  "ui_preview" not in session and tab.eval_js(
                      "document.documentElement.classList.contains('expressive') && "
                      "document.querySelectorAll('.qa[data-ui-tone]').length>=6 && "
                      "!!document.querySelector('.btn .pv-icon')"), session)
            if username == "keeper":
                check("an ordinary shopkeeper sees the full unlocked app", tab.eval_js(
                    "!document.body.classList.contains('gated') && !!document.querySelector('.quick-card')"))
                tab.eval_js("applyTheme('dark',false);S.view='home';render();"
                            "document.querySelector('.quick-card').scrollIntoView({block:'start'})")
                shot(tab, out, "ordinary-user")
        tab.send("Network.clearBrowserCookies", {})
        tab.navigate(srv.base_url + "/login")
        tab.eval_js("fetch('/api/login',{method:'POST',headers:"
                    "{'Content-Type':'application/json'},body:JSON.stringify(%s)}).then(r=>r.json())" %
                    json.dumps({"username": srv.username, "password": srv.password}), await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        ready(tab)
        check("the system admin's door leads to the same buttons too", tab.eval_js(
            "document.documentElement.classList.contains('expressive') && "
            "!!document.querySelector('.qa[data-ui-tone]')"))
        check("no browser JavaScript exceptions", not tab.exceptions, tab.exceptions)
    print("Screenshots: " + str(out))
    if BAD:
        raise SystemExit("FAILED: " + ", ".join(BAD))
    print("All button-kit checks passed.")


if __name__ == "__main__":
    main()
