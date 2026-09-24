#!/usr/bin/env python3
"""Actual two-process web/gateway acceptance fixture; all writes are temporary."""
import contextlib
import http.client
import pathlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from ayar_releases import Store,registry
from ayar_gateway import Gateway
from ayar_web import schema_digest
A,B=['sha256:'+x*64 for x in 'ab']


def port():
    with socket.socket() as s:s.bind(('127.0.0.1',0));return s.getsockname()[1]


class Fixture:
    def __enter__(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='ayar-web-test-')
        self.root=Path(self.tmp.name)
        (self.root/'public').symlink_to(ROOT/'public',target_is_directory=True)
        self.env={'PATH':os.environ.get('PATH','/usr/bin:/bin'),'MOHSEN_BASE_DIR':str(self.root),
                  'SESSION_SECRET':'synthetic-session-key','GOLD_ADMINS':'mohsenadmin',
                  'GOLD_COOKIE_SECURE':'0','GOLD_RATE_ONLINE':'0','GOLD_REMINDER_OFF':'1',
                  'GOLD_HOSTS':'localhost','PYTHONPATH':str(ROOT)}
        seed="""import gold_shop as g,json
c=g.db()
for uid,name in [(6,'mohsen'),(9,'mohsenadmin'),(10,'customer')]:
 c.execute('INSERT INTO gs_user(id,username,salt,hash,iters,created_at,plan,email,phone) VALUES(?,?,?,?,?,?,?,?,?)',(uid,name,'unused','unused',1,g.now_iso(),'pro',str(uid)+'@example.invalid','09120000000'))
c.commit()
print(json.dumps({str(uid):g.make_token(uid) for uid in (6,9,10)}))
"""
        self.tokens=json.loads(subprocess.check_output([sys.executable,'-c',seed],cwd=ROOT,env=self.env,text=True))
        self.store=Store(self.root/'control.sqlite');self.store.initialize()
        self.store.register(A,3101,'پایدار آزمایش',registry(),{'passed':True},True)
        self.store.register(B,3102,'نسخه آزمایشی',registry(),{'passed':True})
        # A, B are customer artifacts; PREVIEW stands in for the main
        # container — the test site, which runs every update for everyone.
        self.procs=[];ports=[]
        for aid in (A,B,'preview'):
            number=port();ports.append(number)
            env={**self.env,'AYAR_SKIP_MIGRATIONS':'1','AYAR_SCHEMA_DIGEST':schema_digest(self.root/'data/gold-shop.sqlite'),
                 'AYAR_ARTIFACT':aid,'AYAR_RELEASE_DB':self.store.path,'PORT':str(number)}
            if aid=='preview':env['AYAR_PREVIEW_ALL']='1'
            p=subprocess.Popen([sys.executable,str(ROOT/'ayar_web.py')],cwd=ROOT,env=env,
                               stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            self.procs.append(p)
            for _ in range(60):
                if p.poll() is not None:raise RuntimeError(p.stderr.read().decode())
                try:
                    c=http.client.HTTPConnection('127.0.0.1',number,timeout=.3)
                    c.request('GET','/api/gold/release-health');resp=c.getresponse();resp.read();c.close()
                    if resp.status==200:break
                except OSError:pass
                time.sleep(.1)
            else:raise RuntimeError('web boot failed')
            if aid=='preview':self.preview_port=number;continue
            with self.store.transaction() as c:c.execute('UPDATE artifact SET port=? WHERE id=?',(number,aid))
        # The main container's door (legacy sessions, the shared AI service) is
        # the PREVIEW process, as on the host — not a customer artifact, or a
        # wrong fallback would still answer with an artifact's body.
        self.gateway=Gateway(('127.0.0.1',0),self.store,str(self.root/'data/gold-shop.sqlite'),
                             self.env['SESSION_SECRET'],{'mohsenadmin'},main_port=ports[2],
                             preview_hosts='preview.test')
        threading.Thread(target=self.gateway.serve_forever,daemon=True).start()
        self.url='http://localhost:'+str(self.gateway.server_port)
        return self

    def __exit__(self,*exc):
        self.gateway.shutdown();self.gateway.server_close()
        for p in self.procs:
            p.terminate();p.wait(timeout=5);p.stderr.close()
        self.tmp.cleanup()

    def direct(self,uid,path='/api/gold/state'):
        """Straight to the preview process — the main container's door, the
        one app.adaniamzo.com actually goes through."""
        c=http.client.HTTPConnection('127.0.0.1',self.preview_port,timeout=10)
        try:
            c.request('GET',path,None,{'Cookie':'gold_session='+self.tokens[str(uid)]})
            resp=c.getresponse();return resp.status,resp.read()
        finally:c.close()

    def request(self,uid,path='/api/gold/state',body=None,headers=None):
        c=http.client.HTTPConnection('localhost',self.gateway.server_port,timeout=10)
        h={'Cookie':('gold_session='+self.tokens[str(uid)]+'; ' if uid is not None else '')+'gold_csrf=test-csrf',
           'X-CSRF-Token':'test-csrf','Content-Type':'application/json',
           'X-Ayar-Release':self.store.snapshot()['stable']+':'+str(self.store.snapshot()['revision'])}
        h.update(headers or {})
        try:
            c.request('POST' if body is not None else 'GET',path,
                      json.dumps(body).encode() if body is not None else None,h)
            resp=c.getresponse();return resp.status,dict(resp.getheaders()),resp.read()
        finally:c.close()


class WebTests(unittest.TestCase):
    def test_live_web_contract(self):
        with Fixture() as f:
            stable=f.store.snapshot()['stable']
            # Everyone on ayardevelop.com gets the PUBLISHED build. A second
            # build is prepared and waiting, and no account is served it —
            # testing happens on the main site instead.
            for uid in (6,9,10):
                code,headers,body=f.request(uid)
                self.assertEqual(code,200,body.decode())
                data=json.loads(body)['state']
                self.assertEqual(headers['X-Ayar-Artifact'],stable)
                self.assertNotIn('daily_summary',data,'an unpublished update must not reach a customer')
                self.assertEqual(data['session']['actor_id'],uid)
            # The test site runs it for the very same accounts, unpublished.
            self.assertIn('daily_summary',json.loads(f.direct(10)[1])['state'],
                          'the test site runs every update, for every account')
            # Ticking it publishes it for everybody at once.
            f.store.set_update_state({'actor_id':9,'admin':True,'owner':0,'viewing':None},
                                     ['daily_summary'],'public')
            for uid in (6,10):
                self.assertIn('daily_summary',json.loads(f.request(uid)[2])['state'])
            # …and holding it back takes it away again without a rollback.
            f.store.set_update_state({'actor_id':9,'admin':True,'owner':0,'viewing':None},
                                     ['daily_summary'],'held')
            self.assertNotIn('daily_summary',json.loads(f.request(10)[2])['state'])
            self.assertEqual(f.store.snapshot()['stable'],stable)

            code,headers,body=f.request(9,'/?app=1')
            self.assertEqual(code,200);self.assertIn(b'window.__AYAR_RELEASE__',body)
            self.assertIn('مرکز انتشار'.encode(),body)
            self.assertEqual(f.request(10,'/api/gold/releases')[0],403)
            self.assertEqual(f.request(9,'/api/gold/releases')[0],200)
            centre=json.loads(f.request(9,'/api/gold/releases')[2])['state']
            self.assertTrue(centre['updates'],'the release centre lists the updates')
            self.assertIn(B,centre['pending'],'a prepared build waits, listed, until it is published')
            # Only the synthetic ledger is written.
            code,_,body=f.request(6,'/api/gold/customer',{'name':'synthetic customer'})
            self.assertEqual(code,200,body.decode())
            self.assertTrue(json.loads(body)['ok'],body.decode())
            # Direct access to other personal-system APIs is absent.
            self.assertEqual(f.request(6,'/api/work/state')[0],404)
            # Kill the waiting build: customers and the release centre live on.
            f.procs[1].terminate();f.procs[1].wait(timeout=5)
            self.assertEqual(f.request(10)[0],200)
            self.assertEqual(f.request(9,'/api/gold/releases')[0],200)

    def test_test_site_is_the_candidate_through_real_web_processes(self):
        """app.adaniamzo.com/apps/gold/ — here `preview.test` — answered by the
        prepared candidate, through the gateway, from real ayar_web processes."""
        from unittest import mock
        with Fixture() as f, mock.patch('ayar_gateway.HEALTH_TTL',0):
            snap=f.store.snapshot()
            stable,cand=snap['stable'],snap['candidate']
            self.assertEqual((stable,cand),(A,B))
            token=lambda aid:aid+':'+str(f.store.snapshot()['revision'])
            site={'Host':'preview.test'}
            # Signed out: the CANDIDATE's own login flow, never the main app.
            code,headers,_=f.request(None,'/apps/gold/',headers=site)
            self.assertEqual((code,headers.get('Location'),headers['X-Ayar-Artifact']),(302,'/apps/gold/login',B))
            code,headers,body=f.request(None,'/apps/gold/login',headers=site)
            self.assertEqual((code,headers['X-Ayar-Artifact']),(200,B))
            self.assertIn(b'GOLD_TRIAL_DAYS',body,'the gold login page itself')
            self.assertIn(('"token": "%s"'%token(B)).encode(),body)
            # Signed in, any account: the candidate's state and ledger.
            for uid in (9,10):
                code,headers,body=f.request(uid,headers={**site,'X-Ayar-Release':token(B)})
                self.assertEqual((code,headers['X-Ayar-Artifact']),(200,B),body.decode())
                self.assertEqual(json.loads(body)['state']['session']['actor_id'],uid)
            code,_,body=f.request(6,'/api/gold/customer',{'name':'preview customer'},
                                  headers={**site,'X-Ayar-Release':token(B)})
            self.assertEqual(code,200,body.decode())
            self.assertEqual(f.request(6,'/api/gold/customer',{'name':'stale page'},
                                       headers={**site,'X-Ayar-Release':token(A)})[0],409)
            # The customers' door, at the same moment, is still the published build.
            code,headers,_=f.request(10)
            self.assertEqual((code,headers['X-Ayar-Artifact']),(200,A))
            self.assertEqual(f.request(9,'/api/gold/releases',headers=site)[0],404,
                             'the release centre is not on the test site')
            # The candidate dies: the test site falls back to the published build.
            f.procs[1].terminate();f.procs[1].wait(timeout=5)
            code,headers,_=f.request(None,'/apps/gold/',headers=site)
            self.assertEqual((code,headers['X-Ayar-Artifact']),(302,A))
            code,headers,_=f.request(10,headers={**site,'X-Ayar-Release':token(A)})
            self.assertEqual((code,headers['X-Ayar-Artifact']),(200,A))
            self.assertEqual(f.store.snapshot()['stable'],A)


def browser():
    """Drive the real release centre in a real browser and photograph it.

    Was written against Playwright, which is not installed on this host and
    has not been since — so it never ran. Rewritten on the repo's own CDP
    driver, the one every other browser test here uses.

        python3 scripts/test-ayar-web.py --browser [outdir]
    """
    import base64
    sys.path.insert(0,str(ROOT/'scripts'))
    from _cdp_driver import HeadlessChromium
    out=pathlib.Path(sys.argv[2] if len(sys.argv)>2 else '/tmp/ayar-release-center')
    out.mkdir(parents=True,exist_ok=True)
    bad=[]
    def check(name,ok,detail=''):
        print(('  ✓ ' if ok else '  ✗ ')+name+(('  → '+str(detail)[:300]) if detail and not ok else ''))
        if not ok:bad.append(name)

    with Fixture() as f, HeadlessChromium() as chrome:
        tab=chrome.new_tab();tab.enable_all()
        def shot(name):
            (out/(name+'.png')).write_bytes(base64.b64decode(tab.screenshot_png_b64()))
            print('     ▸ '+str(out/(name+'.png')))
        def login(uid):
            tab.navigate(f.url+'/api/gold/release-health')
            tab.eval_js("document.cookie=%r"%('gold_session='+f.tokens[str(uid)]+'; path=/'))
        def centre():
            tab.navigate(f.url+'/api/gold/releases/center')
            tab.eval_js("""new Promise(function(res,rej){var t=Date.now()+8000;(function p(){
              if(document.querySelectorAll('#updates .u').length){res(1);return;}
              if(Date.now()>t){rej(new Error('centre did not render'));return;}
              setTimeout(p,60);})();})""",await_promise=True,timeout=12)

        print('\n── مرکز انتشار، در مرورگر واقعی ─────────────────────────')
        login(10);tab.navigate(f.url+'/api/gold/releases/center')
        check('یک مشتری مرکز انتشار را نمی‌بیند','مرکز انتشار عیار' not in tab.eval_js('document.body.innerText'))

        login(9)
        for width,height,tag in ((390,844,'mobile'),(1280,900,'desktop')):
            tab.set_viewport(width,height);centre()
            check('%s: صفحه سرریز افقی ندارد'%tag,
                  tab.eval_js('document.documentElement.scrollWidth<=window.innerWidth+1'),
                  tab.eval_js('document.documentElement.scrollWidth+" > "+window.innerWidth'))
            check('%s: قلم وزیرمتن است'%tag,
                  'Vazirmatn' in tab.eval_js("getComputedStyle(document.body).fontFamily"))
            shot(tag+'-centre')

        rows=int(tab.eval_js("document.querySelectorAll('#updates .u').length"))
        check('هر آپدیت یک ردیف دارد',rows==len(registry()),rows)
        check('تاریخ هر آپدیت نوشته شده',
              int(tab.eval_js("document.querySelectorAll('#updates .chip.date').length"))==rows)
        check('نسخهٔ آمادهٔ انتشار فهرست شده','آمادهٔ انتشار' in tab.eval_js("document.getElementById('versions').innerText"))
        check('الان دست مشتری‌ها معلوم است','ayardevelop.com' in tab.eval_js("document.getElementById('live').innerText"))

        # tick exactly one update and publish it
        tab.eval_js("document.querySelectorAll('#updates .u .tick')[0].click()")
        first=tab.eval_js("document.querySelectorAll('#updates .u')[0].querySelector('.t').textContent")
        check('تیک خورد',tab.eval_js("document.querySelectorAll('#updates .u .tick')[0].getAttribute('aria-checked')")=='true')
        shot('mobile-ticked')
        tab.eval_js("window.confirm=function(){return true}")
        tab.eval_js("[...document.querySelectorAll('#updates button')].find(b=>b.textContent.includes('انتشار')).click()")
        tab.eval_js("""new Promise(function(res,rej){var t=Date.now()+8000;(function p(){
          if(document.getElementById('msg').textContent.includes('انجام شد')){res(1);return;}
          if(Date.now()>t){rej(new Error(document.getElementById('msg').textContent));return;}
          setTimeout(p,60);})();})""",await_promise=True,timeout=12)
        live=[u for u in f.store.updates() if u['state']=='public']
        check('فقط همان یکی منتشر شد',len(live)==1,[u['id'] for u in live])
        check('و روی صفحه «منتشرشده» شد','منتشرشده' in tab.eval_js("document.querySelector('#updates .u').innerText"))
        shot('mobile-after-publish')

        # and holding it back takes it away again, with the version untouched
        stable_before=f.store.snapshot()['stable']
        tab.eval_js("document.querySelectorAll('#updates .u .tick')[0].click()")
        tab.eval_js("[...document.querySelectorAll('#updates button')].find(b=>b.textContent.includes('نگه‌داشتن')).click()")
        tab.eval_js("""new Promise(function(res,rej){var t=Date.now()+8000;(function p(){
          if(document.getElementById('msg').textContent.includes('انجام شد')){res(1);return;}
          if(Date.now()>t){rej(new Error(document.getElementById('msg').textContent));return;}
          setTimeout(p,60);})();})""",await_promise=True,timeout=12)
        check('نگه‌داشتن، آپدیت را از مشتری گرفت',
              not [u for u in f.store.updates() if u['state']=='public'])
        check('و نسخه دست‌نخورده ماند',f.store.snapshot()['stable']==stable_before)
        check('هیچ خطای جاوااسکریپتی نداد',not tab.eval_js("(window.__errs||[]).length"))
        shot('mobile-after-hold')

    print()
    if bad:
        print('رد شد:',*bad,sep='\n  - ');raise SystemExit(1)
    print('مرکز انتشار: همه‌چیز درست است ✓')


if __name__=='__main__':
    if '--browser' in sys.argv:browser()
    else:unittest.main(verbosity=2)
