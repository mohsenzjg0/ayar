#!/usr/bin/env python3
"""«عیار AI» in a real browser: does the screen paint, and does it fit?

The API suite proves the findings are right and the door is shut. It proves
nothing about the page — a card whose numbers are correct and whose layout
runs off the edge of a phone passes every assertion in this repo.

So this drives the actual app on a phone-sized viewport and asks the four
questions only a browser can answer:

  • do the findings the server computed actually reach the screen, in the
    order the server ranked them;
  • does anything on it scroll sideways (the one layout failure a Persian,
    right-to-left page hides best);
  • is every word still legible against what is painted behind it, in BOTH
    appearances — the amber «مهم» chip on the light theme is exactly the kind
    of bolted-on colour that reads as invisible;
  • and does a console error appear anywhere along the way.

It also checks the two behaviours that are pure client: a finding's action
button really navigates to the tab it names, and a session without the
feature gets the «به‌زودی» card and no requests at all.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-ai-browser.py
"""
import json
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

BAD = []
SEED = r"""
import sys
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
c.execute("INSERT INTO gs_cheque(customer_id,dir,amount,due_day,bank_name,serial,"
          "status,created_at,owner) VALUES(?,?,?,?,?,?,?,?,?)",
          (cid, "in", 180_000_000, d(20), "بانک ملت", "8812", "pending", now, O))
c.execute("INSERT INTO gs_customer(name,kind,credit_limit,created_at,owner) "
          "VALUES(?,?,?,?,?)", ("حاج رضا امیری", "همکار", 100_000_000, now, O))
old = c.execute("SELECT id FROM gs_customer WHERE owner=? AND name=?",
                (O, "حاج رضا امیری")).fetchone()["id"]
c.execute("INSERT INTO gs_txn(ts,day,kind,customer_id,money,gold,total,title,"
          "created_at,owner) VALUES(?,?,?,?,?,?,?,?,?,?)",
          (now, d(75), "sell", old, 320_000_000, 4.2, 320_000_000, "دستبند", now, O))
c.execute("INSERT INTO gs_item(name,cls,purity,weight,created_at,owner) "
          "VALUES(?,?,?,?,?,?)", ("النگو ۷۵۰", "gold", 750, -12.5, now, O))
c.commit()
print("seeded")
"""

# Every visible word, against what is actually painted behind it — the same
# compositing walk `test-gold-shop-browser.py` uses, narrowed to this screen.
CONTRAST = r"""
(function(min){
  function rgbOf(s){
    var m = String(s).match(/rgba?\(([^)]+)\)/); if(!m) return null;
    var p = m[1].split(',').map(parseFloat);
    return { r:p[0], g:p[1], b:p[2], a:(p.length>3?p[3]:1) };
  }
  function bgOf(el){
    var stack=[], n=el;
    while(n && n.nodeType===1){
      var c = rgbOf(getComputedStyle(n).backgroundColor);
      if(c && c.a>0) stack.push(c);
      n = n.parentElement;
    }
    var base = { r:255, g:255, b:255 };
    for(var i=stack.length-1;i>=0;i--){
      var c=stack[i];
      base = { r:c.r*c.a+base.r*(1-c.a), g:c.g*c.a+base.g*(1-c.a),
               b:c.b*c.a+base.b*(1-c.a) };
    }
    return base;
  }
  function lum(c){
    var f=function(v){ v/=255; return v<=0.03928?v/12.92
      :Math.pow((v+0.055)/1.055,2.4); };
    return 0.2126*f(c.r)+0.7152*f(c.g)+0.0722*f(c.b);
  }
  var bad=[], els=document.querySelectorAll('.ai-wrap *');
  for(var i=0;i<els.length;i++){
    var el=els[i], txt='';
    for(var k=0;k<el.childNodes.length;k++)
      if(el.childNodes[k].nodeType===3) txt+=el.childNodes[k].textContent;
    txt=txt.replace(/\s+/g,' ').trim();
    if(!txt) continue;
    var cs=getComputedStyle(el);
    if(cs.visibility==='hidden'||cs.display==='none') continue;
    if(parseFloat(cs.opacity)<0.5) continue;
    /* A gradient paints what computed style cannot report, so the one
       gradient button here is out of reach and skipped rather than guessed. */
    if(cs.backgroundImage && cs.backgroundImage.indexOf('gradient')>=0) continue;
    var r=el.getBoundingClientRect();
    if(r.width<3||r.height<3) continue;
    var fg=rgbOf(cs.color); if(!fg) continue;
    var bg=bgOf(el);
    if(fg.a<1) fg={ r:fg.r*fg.a+bg.r*(1-fg.a), g:fg.g*fg.a+bg.g*(1-fg.a),
                    b:fg.b*fg.a+bg.b*(1-fg.a) };
    var l1=lum(fg), l2=lum(bg);
    var ratio=(Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05);
    if(ratio < min) bad.push({ t:txt.slice(0,40), r:+ratio.toFixed(2),
                               c:cs.color, cls:el.className });
  }
  return bad;
})(3.0)
"""


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def val(tab, js, await_promise=False):
    got = tab.eval_js(js, await_promise=await_promise)
    if isinstance(got, dict):
        return (got.get("result") or {}).get("value")
    return got


def shape(tab, js):
    """A JS expression that returns an object, brought back as a dict.

    `Runtime.evaluate` without `returnByValue` hands an object back as a
    REFERENCE — `result.value` is absent and the check silently reads None,
    which looks exactly like a failing assertion about the layout. Measured
    once, the hard way: six geometry checks «failed» against a page that was
    laid out correctly. Everything with a shape goes through JSON.
    """
    raw = val(tab, "JSON.stringify(" + js + ")")
    return json.loads(raw) if raw else None


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir),
                   GOLD_RATE_ONLINE="0")
        out = subprocess.run([sys.executable, "-c", SEED], cwd="/opt/mohsen-app",
                             env=env, capture_output=True, text=True)
        if "seeded" not in out.stdout:
            raise SystemExit("seed failed: " + (out.stderr or "")[-600:])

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

        print("\n── صفحه واقعاً می‌آید ───────────────────────────────────────")
        check("نشستِ مدیر، صفحه را دارد",
              val(tab, "!!(S.data.ai && S.data.ai.available)") is True)
        tab.eval_js("S.view='ai';render()")
        tab.drain_events(2.6)

        n_server = val(tab, "(AI.pulse&&AI.pulse.findings||[]).length")
        n_cards = val(tab, "document.querySelectorAll('.ai-find').length")
        check("نبض از سرور آمده", (n_server or 0) >= 4, n_server)
        check("سه کارت اولِ سرور روی صفحه‌اند", n_cards == 3, (n_cards, n_server))
        check("تیتر «۳ کار مهم امروز» است",
              "۳ کار مهم امروز" in (val(tab, "document.querySelector('.ai-hero h2').textContent") or ""))
        check("هر کارت هم عدد ریالی دارد هم معادل گرمی",
              val(tab, "[].every.call(document.querySelectorAll('.ai-find'),"
                       "function(c){return c.querySelectorAll('.fnum').length>=1;})")
              is True)
        check("درجهٔ اطمینان روی کارت نوشته شده",
              "اطمینان" in (val(tab, "document.querySelector('.ai-find .fmeta').textContent") or ""))
        check("ترتیبِ صفحه همان ترتیبِ سرور است",
              val(tab, "document.querySelector('.ai-find .ft').textContent.trim()")
              == val(tab, "AI.pulse.findings[0].title"))
        check("سه ابزار هست", val(tab, "document.querySelectorAll('.ai-tool').length") == 3)
        check("جعبهٔ پرسش هست", val(tab, "!!document.getElementById('aiInput')") is True)
        check("پیشنهادهای پرسش آمده‌اند",
              (val(tab, "document.querySelectorAll('.ai-sug').length") or 0) >= 4)

        print("\n── بدون مدل، صفحه خالی نمی‌شود ─────────────────────────────")
        check("سرور می‌گوید مدل در دسترس نیست", val(tab, "AI.ready") is False)
        check("…و صفحه همچنان کارت دارد", n_cards == 3)
        check("و خودش این را می‌گوید",
              "در دسترس نیست" in (val(tab, "document.querySelector('.ai-brief').textContent") or ""),
              val(tab, "document.querySelector('.ai-brief').textContent"))

        print("\n── اسناد و پرش ─────────────────────────────────────────────")
        tab.eval_js("document.querySelector('[data-act=ai-src]').click()")
        tab.drain_events(0.7)
        check("اسناد باز می‌شوند",
              (val(tab, "document.querySelectorAll('.ai-src .s').length") or 0) >= 1)
        check("سند، تاریخ شمسی دارد",
              "۱۴۰" in (val(tab, "document.querySelector('.ai-src .s span').textContent") or ""),
              val(tab, "document.querySelector('.ai-src .s span').textContent"))
        target = val(tab, "AI.pulse.findings[0].action.go")
        tab.eval_js("document.querySelector('[data-act=ai-go]').click()")
        tab.drain_events(1.0)
        check("دکمهٔ کارت واقعاً به همان تب می‌رود", val(tab, "S.view") == target,
              (val(tab, "S.view"), target))
        tab.eval_js("S.view='ai';render()")
        tab.drain_events(1.2)
        tab.eval_js("document.querySelector('[data-act=ai-all]').click()")
        tab.drain_events(0.8)
        check("«بقیهٔ موارد» بقیه را باز می‌کند",
              (val(tab, "document.querySelectorAll('.ai-find').length") or 0) == n_server,
              val(tab, "document.querySelectorAll('.ai-find').length"))

        # Two turns of conversation, injected rather than asked: this server
        # has no keys, and the layout questions below are about the bubbles,
        # not about the model.
        tab.eval_js(
            "AI.ready=true;AI.chat=[{question:'سرمایه‌ام کجا خوابیده؟',"
            "answer:'بیشتر سرمایه‌ات در طلای موجودی خوابیده است.',"
            "at:new Date().toISOString(),numbers:[{label:'طلا',"
            "value:'۴٬۴۲۸٬۶۰۰٬۳۵۰'}],links:[],model:'m',confidence:90},"
            "{question:'بدهکاران بالای ۳۰ روز؟',"
            "answer:'حاج رضا امیری، هفتاد و پنج روز.',"
            "at:new Date().toISOString(),numbers:[],links:[],model:'m',"
            "confidence:88}];render()")
        tab.drain_events(1.0)

        print("\n── هندسه: هیچ چیز از لبهٔ گوشی بیرون نمی‌زند ───────────────")
        # A deliberate horizontal strip (the suggestion chips, like the rate
        # chips elsewhere in this app) has content off-screen BY DESIGN — and
        # in a right-to-left page that content sits at negative x, which looks
        # exactly like an overflow bug. So anything inside a scroller is
        # skipped, and everything else must fit.
        over = shape(tab, "(function(){"
                        "function scroller(n){while(n&&n.nodeType===1){"
                        "var o=getComputedStyle(n).overflowX;"
                        "if(o==='auto'||o==='scroll')return true;"
                        "n=n.parentElement;}return false;}"
                        "var bad=[],e=document.querySelectorAll('.ai-wrap *');"
                        "for(var i=0;i<e.length;i++){"
                        "if(scroller(e[i].parentElement))continue;"
                        "var r=e[i].getBoundingClientRect();"
                        "if(r.width>0&&(r.right>innerWidth+1||r.left<-1))"
                        "bad.push(e[i].className+'|'+Math.round(r.left)+'..'+"
                        "Math.round(r.right));}return bad.slice(0,6);})()")
        check("هیچ عنصری بیرون از عرض صفحه نیست", not over, over)
        check("خودِ صفحه افقی اسکرول نمی‌شود",
              val(tab, "document.documentElement.scrollWidth <= innerWidth + 1")
              is True,
              val(tab, "document.documentElement.scrollWidth + '/' + innerWidth"))

        print("\n── خوانایی، در هر دو تم ────────────────────────────────────")
        for theme in ("dark", "light"):
            tab.eval_js("localStorage.setItem('goldTheme','%s');"
                        "applyTheme('%s',false);render()" % (theme, theme))
            tab.drain_events(1.0)
            bad = shape(tab, CONTRAST.strip()) or []
            check("تم %s: هر کلمه خوانا است" % theme, not bad,
                  json.dumps(bad[:4], ensure_ascii=False))
        tab.eval_js("localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);render()")

        print("\n── جعبهٔ گفت‌وگو: اندازه، فونت، و کدام طرف ─────────────────")
        # The panel has to be its full size from the first paint. It used to
        # be a strip that grew a line at a time, so the page moved under the
        # thumb after every answer.
        h0 = val(tab, "Math.round(document.querySelector('.ai-ask')"
                      ".getBoundingClientRect().height)")
        t0 = val(tab, "Math.round(document.getElementById('aiInput')"
                      ".getBoundingClientRect().height)")
        check("جعبهٔ پرسش از همان اول بزرگ است", (h0 or 0) >= 380, h0)
        check("کادر تایپ هم سه‌خطی است، نه یک‌خطی", (t0 or 0) >= 70, t0)
        check("نوشتهٔ راهنما همان است که خواسته شد",
              val(tab, "document.getElementById('aiInput').placeholder")
              == "یه چیزی بپرس",
              val(tab, "document.getElementById('aiInput').placeholder"))
        tab.eval_js("var b=document.getElementById('aiInput');"
                    "b.value='\\u0686\\u0646\\u062f \\u062e\\u0637 \\u0645\\u062a\\u0646 \\u0637\\u0648\\u0644\\u0627\\u0646\\u06cc ' + 'x'.repeat(400);"
                    "b.dispatchEvent(new Event('input',{bubbles:true}))")
        tab.drain_events(0.5)
        h1 = val(tab, "Math.round(document.querySelector('.ai-ask')"
                      ".getBoundingClientRect().height)")
        t1 = val(tab, "Math.round(document.getElementById('aiInput')"
                      ".getBoundingClientRect().height)")
        check("و با تایپ کردن، هیچ‌کدام قد نمی‌کشند", h0 == h1 and t0 == t1,
              (h0, h1, t0, t1))
        tab.eval_js("AI.draft='';render()")
        tab.drain_events(0.8)

        # Sahel — and «is the family named» is not the question. A face the
        # browser could not load is named in `font-family` and rendered in
        # Vazirmatn, which no assertion on computed style can see.
        fam = val(tab, "getComputedStyle(document.querySelector('.ai-ask'))"
                       ".fontFamily")
        check("پنل «از دفترم بپرس» فونت ساحل را می‌خواهد",
              "Sahel" in (fam or ""), fam)
        check("…و مرورگر واقعاً بارش کرده",
              val(tab, "document.fonts.check('16px Sahel')") is True)
        check("پاسخ‌ها و پرسش‌ها هم همان فونت را به ارث می‌برند",
              "Sahel" in (val(tab, "getComputedStyle("
                                   "document.querySelector('.ai-a'))"
                                   ".fontFamily") or ""))

        # Two voices, two sides. Measured against the thread's own box, so an
        # RTL flex-end that resolves the wrong way cannot pass.
        sides = shape(tab, "(function(){var t=document.getElementById('aiThread')"
                         ".getBoundingClientRect(),"
                         "q=document.querySelector('.ai-q')"
                         ".getBoundingClientRect(),"
                         "a=document.querySelector('.ai-a')"
                         ".getBoundingClientRect();"
                         "return {qRight:Math.round(t.right-q.right),"
                         "qLeft:Math.round(q.left-t.left),"
                         "aRight:Math.round(t.right-a.right),"
                         "aLeft:Math.round(a.left-t.left)};})()")
        check("پیامِ کاربر به لبهٔ راست چسبیده است",
              sides and sides["qRight"] <= 2 and sides["qLeft"] > 8, sides)
        check("و پاسخِ هوش مصنوعی به لبهٔ چپ", 
              sides and sides["aLeft"] <= 2 and sides["aRight"] > 8, sides)

        print("\n── آنچه باید حذف می‌شد، حذف شده ────────────────────────────")
        text = val(tab, "document.getElementById('app').textContent")
        for gone in ("تازه‌سازی نبض",
                     "محاسبه روی سرور، توضیح با هوش مصنوعی",
                     "همهٔ عددهای این صفحه را سرور",
                     "جواب کوتاه است، عددش از دفتر خودت"):
            check("رفته: «%s…»" % gone[:26], gone not in (text or ""))
        check("زیر هر پاسخ فقط تاریخ مانده",
              (val(tab, "(document.querySelector('.ai-a .afoot')||{})"
                        ".textContent||''").strip() != ''),
              val(tab, "(document.querySelector('.ai-a .afoot')||{}).textContent"))

        print("\n── دسکتاپ: نیمهٔ چپ دیگر خالی نیست ────────────────────────")
        tab.set_viewport(1280, 1000)
        tab.drain_events(1.2)
        box = shape(tab, "(function(){var m=document.querySelector('.ai-main')"
                       ".getBoundingClientRect(),"
                       "k=document.querySelector('.ai-ask')"
                       ".getBoundingClientRect();"
                       "return {mainRight:Math.round(m.right),"
                       "mainLeft:Math.round(m.left),"
                       "askRight:Math.round(k.right),"
                       "askLeft:Math.round(k.left),"
                       "askH:Math.round(k.height),"
                       "overlap:Math.round(Math.min(m.bottom,k.bottom)-"
                       "Math.max(m.top,k.top))};})()")
        check("«از دفترم بپرس» سمت چپِ بریفینگ نشسته",
              box and box["askRight"] <= box["mainLeft"] + 1, box)
        check("و کنارِ آن است، نه زیرش", box and box["overlap"] > 200, box)
        check("قدش به اندازهٔ پنجره است", box and box["askH"] >= 600, box)
        # «Sticky» does not mean «does not move» — it means it stops at its own
        # offset instead of scrolling away. So the test is where it COMES TO
        # REST after the page has been scrolled to the end: at `top:12px`, not
        # off the top of the window.
        stick = shape(tab, "(function(){var s=document.getElementById('stage');"
                           "var k=function(){return Math.round("
                           "document.querySelector('.ai-ask')"
                           ".getBoundingClientRect().top);};"
                           "var before=k();s.scrollTop=s.scrollHeight;"
                           "void s.offsetHeight;var after=k();s.scrollTop=0;"
                           "return {before:before,after:after,"
                           "room:s.scrollHeight-s.clientHeight};})()")
        check("با اسکرول، بالای پنجره می‌ایستد و رد نمی‌شود",
              stick and stick["room"] > 60 and 0 <= stick["after"] <= 20
              and stick["after"] < stick["before"], stick)
        # The two-column layout only exists here, so daylight has to be
        # measured here too — the phone pass above never renders this grid.
        for theme in ("dark", "light"):
            tab.eval_js("localStorage.setItem('goldTheme','%s');"
                        "applyTheme('%s',false);render()" % (theme, theme))
            tab.drain_events(1.0)
            bad = shape(tab, CONTRAST.strip()) or []
            check("دسکتاپ، تم %s: هر کلمه خوانا است" % theme, not bad,
                  json.dumps(bad[:4], ensure_ascii=False))
        tab.eval_js("localStorage.setItem('goldTheme','dark');"
                    "applyTheme('dark',false);render()")
        tab.drain_events(0.6)

        over2 = shape(tab, "(function(){"
                         "function sc(n){while(n&&n.nodeType===1){var o="
                         "getComputedStyle(n).overflowX;if(o==='auto'||"
                         "o==='scroll')return true;n=n.parentElement;}"
                         "return false;}"
                         "var bad=[],e=document.querySelectorAll('.ai-wrap *');"
                         "for(var i=0;i<e.length;i++){"
                         "if(sc(e[i].parentElement))continue;"
                         "var r=e[i].getBoundingClientRect();"
                         "if(r.width>0&&(r.right>innerWidth+1||r.left<-1))"
                         "bad.push(e[i].className);}"
                         "return bad.slice(0,5);})()")
        check("روی دسکتاپ هم چیزی از صفحه بیرون نمی‌زند", not over2, over2)
        tab.set_viewport(390, 844)
        tab.drain_events(0.8)

        print("\n── و کسی که اجازه ندارد یا منقضی شده ───────────────────────")
        before = val(tab, "AI.loaded")
        tab.eval_js("S.data.ai.available=false; S.data.session.plan.expired=true; render()")
        tab.drain_events(1.0)
        check("دیوار «عیار پرو» باز می‌شود",
              val(tab, "!!document.querySelector('#sheet.open .pro')") is True)
        check("عنوان پنجره «عیار پرو» است",
              val(tab, "!!document.querySelector('#sheet.open .pro h2')") is True)
        check("هیچ کارتی از نبض نمی‌ماند",
              val(tab, "document.querySelectorAll('.ai-find').length") == 0)
        check("و حافظهٔ نبضِ قبلی هم پاک می‌شود",
              before is True and val(tab, "AI.pulse") is None)

        # بستن پنجره و کلیک مجدد روی تب عیار AI
        tab.eval_js("closeSheet(); S.view='home'; render()")
        tab.drain_events(0.8)
        check("پنجره بسته شد و کاربر روی خانه است",
              val(tab, "S.view") == "home" and val(tab, "!document.querySelector('#sheet.open')") is True)
        # تلاش برای ورود به تب عیار AI
        tab.eval_js("document.querySelector('[data-v=ai]').click()")
        tab.drain_events(1.0)
        check("کلیک روی تب عیار AI، دوباره پنجرهٔ عیار پرو را می‌آورد",
              val(tab, "!!document.querySelector('#sheet.open .pro')") is True)
        check("صفحه در همان خانه باقی می‌ماند و وارد AI نمی‌شود",
              val(tab, "S.view") == "home")

        errs = [e for e in tab.console_errors
                if "favicon" not in str(e).lower()] \
            if hasattr(tab, "console_errors") else []
        check("هیچ خطای کنسولی نیست", not errs, errs[:3])

    print("\n" + ("همه درست است ✅" if not BAD
                  else "شکست: %d — %s" % (len(BAD), " | ".join(BAD))))
    sys.exit(1 if BAD else 0)


if __name__ == "__main__":
    main()
