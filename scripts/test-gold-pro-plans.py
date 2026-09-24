#!/usr/bin/env python3
"""Exercise the Pro showroom in Chromium against disposable application data.
Optional screenshot directory: python3 scripts/test-gold-pro-plans.py /tmp/ayar-pro-review
The harness removes its database and browser profile on exit.
"""
import base64
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _cdp_driver import HeadlessChromium
from _test_server_harness import IsolatedServer


def check(name, ok, detail=None):
    print(('PASS ' if ok else 'FAIL ') + name, detail if detail is not None else '', flush=True)
    assert ok, name


# A glyph is to the right of its label when its centre is to the right of the
# whole button's centre — true of an RTL row whose icon comes FIRST in markup.
ARROW_RIGHT = ("(()=>{const b=document.querySelector('%s');if(!b)return false;"
               "const mid=e=>{const r=e.getBoundingClientRect();return (r.left+r.right)/2;};"
               "return mid(b.querySelector('svg')) > mid(b);})()")


def key(tab, name, modifiers=0):
    tab.send('Input.dispatchKeyEvent', {'type': 'keyDown', 'key': name, 'code': name, 'modifiers': modifiers})
    tab.send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': name, 'code': name, 'modifiers': modifiers})


def main():
    shots = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    # The build customers run today still has the old Pro showroom; «pro_hub»
    # (its replacement) is covered by scripts/test-gold-pro-hub-browser.py.
    with IsolatedServer(extra_env={"AYAR_PREVIEW_HOLD": "pro_hub"}) as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(1440, 900)
        tab.navigate(srv.base_url + '/apps/gold/login')
        tab.eval_js("fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:'pro-review@example.com',phone:'09123456789',password:'TestPro2026!safe'})}).then(r=>r.json())", await_promise=True)
        tab.navigate(srv.base_url + '/apps/gold/')
        for _ in range(40):
            if tab.eval_js("!!document.querySelector('[data-act=pro-sheet]')"):
                break
            tab.drain_events(.25)
        tab.eval_js("var proEntry=document.querySelector('[data-act=pro-sheet]');proEntry.focus();proEntry.click()")
        tab.drain_events(1)
        check('demo entry opens Pro dialog', tab.eval_js("document.querySelector('#sheet.pro-mode [role=dialog]') !== null"))
        check('three durations and honest prices', tab.eval_js("document.querySelectorAll('input[name=pro-plan]').length===3 && [...document.querySelectorAll('.pr-price strong')].every(e=>e.textContent==='به‌زودی')"))
        # The effects switch is gone: an effect nobody has to find is on, and
        # «حرکت» in تنظیمات (and the OS) is still the way to turn it off.
        check('no effects switch anywhere on the card',
              tab.eval_js("!document.querySelector('#sheetbody [data-act=pro-motion]') && !document.getElementById('sheetbody').textContent.includes('جلوه')"))
        # In an RTL row the glyph belongs on the RIGHT of its label, which is
        # the side a reader's eye starts from. `pro-features-back` is the same
        # button on the next screen and is measured there, once it is visible.
        check('the back arrow sits to the right of its label', tab.eval_js(ARROW_RIGHT % '.pr-header [data-act=close-sheet]'))
        check('the artwork is alive on arrival', tab.eval_js(
            "document.querySelectorAll('.pr-art .pr-ring').length===3 && "
            "[...document.querySelectorAll('.pr-art .pr-ring')].every(e=>e.getAnimations().some(a=>a.playState==='running'))"))
        check('background inert and initial focus', tab.eval_js("document.getElementById('stage').inert && document.activeElement.id==='pr-title'"))
        # Observe mutations only after login and boot; selection must never call an API.
        tab.eval_js("window.proWrites=[];window.proFetch=window.fetch;window.fetch=function(u,o){if(o&&o.method&&o.method!=='GET')proWrites.push(String(u));return proFetch.apply(this,arguments)}")
        for w, h, name in [(1440, 900, 'desktop'), (1366, 768, 'laptop'), (1280, 720, 'compact'), (1024,768,'small-desktop'), (1920,1080,'wide'), (768,1024,'tablet'), (390,844,'mobile'), (320,640,'small-mobile')]:
            tab.set_viewport(w, h)
            tab.drain_events(.3)
            geo = tab.eval_js("""(()=>{let b=document.getElementById('sheetbody'),p=document.getElementById('sheetpanel');return {width:p.getBoundingClientRect().width,height:p.getBoundingClientRect().height,scroll:b.scrollHeight-b.clientHeight,overflow:b.scrollWidth-b.clientWidth,cards:[...document.querySelectorAll('.pr-plan')].map(e=>{let r=e.getBoundingClientRect();return {x:r.x,y:r.y,w:r.width,right:r.right}})}})()""")
            check(name + ' full viewport and no horizontal overflow', abs(geo['width']-w)<2 and abs(geo['height']-h)<2 and geo['overflow']<=1, geo)
            if w >= 1000:
                check(name + ' all plans fit without scrolling', geo['scroll'] <= 4, geo['scroll'])
                check(name + ' three cards in one row', max(c['y'] for c in geo['cards'])-min(c['y'] for c in geo['cards'])<2)
            art = tab.eval_js(
                "(()=>{const boxes=[...document.querySelectorAll('.pr-art .pr-orbit,.pr-art .hero-mark')]"
                ".map(e=>e.getBoundingClientRect());"
                "return {left:Math.min(...boxes.map(r=>r.left)),right:Math.max(...boxes.map(r=>r.right)),"
                "top:Math.min(...boxes.map(r=>r.top)),bottom:Math.max(...boxes.map(r=>r.bottom))};})()")
            # «کامل جا نشده»: on a phone the crest and its widest ring used to
            # start at x=-17. Nothing decorative may hang off either edge.
            check(name + ' artwork fits the screen whole',
                  art['left'] >= -1 and art['right'] <= w + 1, art)
            if shots and name in ('desktop','laptop','mobile'):
                tab.drain_events(.5)
                (shots / (name + '.png')).write_bytes(base64.b64decode(tab.screenshot_png_b64()))
        tab.eval_js("document.getElementById('sheetbody').scrollTop=1000")
        check('mobile back control remains visible while scrolling', tab.eval_js("document.querySelector('.pr-header [data-act=close-sheet]').getBoundingClientRect().top>=0"))
        tab.set_viewport(1366,768)
        tab.eval_js("document.getElementById('sheetbody').scrollTop=0;document.querySelector('input[value=lifetime]').click()")
        check('duration changes selection and summary', tab.eval_js("document.querySelector('input[value=lifetime]').checked && document.getElementById('pr-status').textContent.includes('بدون محدودیت زمانی')"))
        tab.eval_js("document.querySelector('input[value=monthly]').focus()")
        key(tab, 'ArrowLeft')
        check('native keyboard radio navigation', tab.eval_js("document.activeElement.name==='pro-plan' && document.activeElement.checked"))
        tab.eval_js("document.querySelector('[data-act=pro-features]').click()")
        check('all current capabilities available', tab.eval_js("!document.getElementById('pr-details').hidden && document.querySelectorAll('.pr-feature').length===PERKS.length && document.activeElement.id==='pr-features-title'"))
        check('and so does the one on the features screen', tab.eval_js(ARROW_RIGHT % '[data-act=pro-features-back]'))
        if shots:
            (shots/'features.png').write_bytes(base64.b64decode(tab.screenshot_png_b64()))
        tab.eval_js("document.querySelector('[data-act=pro-features-back]').click()")
        check('return preserves selected plan', tab.eval_js("!document.getElementById('pr-overview').hidden && document.querySelector('input[name=pro-plan]:checked')!==null"))
        key(tab,'Tab')
        check('focus loops inside dialog', tab.eval_js("document.activeElement.dataset.act==='close-sheet'"))
        key(tab,'Tab',8)
        check('reverse focus loop', tab.eval_js("document.activeElement.dataset.act==='pro-features'"))
        check('selection and features never write data', tab.eval_js('proWrites.length===0'))
        key(tab,'Escape')
        tab.drain_events(.7)
        check('Escape closes and restores focus and background', tab.eval_js("!sheetIsUp() && !document.getElementById('stage').inert && document.activeElement.dataset.act==='pro-sheet'"), tab.eval_js("({up:sheetIsUp(),inert:document.getElementById('stage').inert,focus:document.activeElement.outerHTML.slice(0,180)})"))
        tab.eval_js('proSheet();history.back()')
        tab.drain_events(.7)
        check('browser back closes Pro', tab.eval_js('!sheetIsUp()'))
        tab.eval_js("proSheet();openSheet('<div>Normal sheet</div>')")
        check('other sheets retain original geometry', tab.eval_js("!document.getElementById('sheet').classList.contains('pro-mode') && document.getElementById('sheetpanel').getBoundingClientRect().width<=640 && !document.getElementById('stage').inert"))
        tab.eval_js('closeSheet()')
        tab.drain_events(.6)
        tab.send('Emulation.setEmulatedMedia', {'features':[{'name':'prefers-reduced-motion','value':'reduce'}]})
        tab.eval_js("applyTheme('light');proSheet()")
        tab.drain_events(1)
        check('light-mode showroom is painted above app', tab.eval_js("!!document.elementFromPoint(innerWidth/2,innerHeight/2).closest('#sheet.pro-mode')"), tab.eval_js("({sheet:document.getElementById('sheet').className,transform:getComputedStyle(document.getElementById('sheetpanel')).transform,top:document.getElementById('sheetpanel').getBoundingClientRect().top})"))
        check('reduced motion honored in light theme', tab.eval_js("document.querySelector('.pr-art').getAnimations({subtree:true}).length===0 && getComputedStyle(document.querySelector('.pro-showroom')).color==='rgb(244, 240, 231)'"))
        if shots:
            (shots/'light-theme.png').write_bytes(base64.b64decode(tab.screenshot_png_b64()))
        tab.send('Emulation.setEmulatedMedia', {'features':[]})
        tab.eval_js('proSheet()')
        tab.drain_events(5)
        # Everything that ARRIVES still has to stop. What keeps going is the
        # artwork around the crest and nothing else — and what that costs is
        # measured, against a ceiling, in scripts/test-gold-idle-cost.py.
        loops = "['pr-lap','pr-glimmer','pr-breathe']"
        running = ("document.querySelector('.pro-showroom').getAnimations({subtree:true})"
                   ".filter(a=>a.playState==='running').map(a=>a.animationName)")
        check('only the crest artwork is still moving',
              tab.eval_js(running + ".every(n=>" + loops + ".includes(n))"),
              tab.eval_js("JSON.stringify(" + running + ")"))
        check('no browser exceptions', not tab.exceptions, tab.exceptions)
        check('no console errors', not [t for k,t in tab.console_messages if k=='error' and 'favicon' not in t], [t for k,t in tab.console_messages if k=='error'])
    print('Pro plans verified; isolated data and browser profile removed.', flush=True)


if __name__ == '__main__':
    main()
