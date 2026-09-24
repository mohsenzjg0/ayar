#!/usr/bin/env python3
"""Real Chromium form saves and PDFs at phone/PWA/desktop widths. Retain artifacts."""
import base64
import json
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _cdp_driver import HeadlessChromium
from _test_server_harness import IsolatedServer
from _gold_demo_fixture import seed_tab
import _pdf_read


class RetainedServer(IsolatedServer):
    def __exit__(self, *args):
        kept = self.tmp_dir
        self.tmp_dir = None
        try:
            return super().__exit__(*args)
        finally:
            self.tmp_dir = kept
            print('Retained isolated data:', kept)


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix='ayar-goods-visual-'))
    out.mkdir(parents=True, exist_ok=True)
    profile = tempfile.mkdtemp(prefix='ayar-goods-browser-')
    with RetainedServer() as srv, HeadlessChromium(profile_dir=profile) as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.navigate(srv.base_url + '/login')
        tab.eval_js("fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(%s)}).then(r=>r.json())" % json.dumps({'username':srv.username,'password':srv.password}), await_promise=True)
        tab.navigate(srv.base_url + '/apps/gold/')
        tab.drain_events(1.5)
        seed_tab(srv, tab)
        tab.eval_js("window.goodsErrors=[];window.addEventListener('error',e=>goodsErrors.push(e.message));window.addEventListener('unhandledrejection',e=>goodsErrors.push(String(e.reason)))")

        assert tab.eval_js('goodsWeight(0.1,0.5)') == 0.101
        assert tab.eval_js('goodsWeight(0.06,2.5)') == 0.062

        def api(action, body):
            result = tab.eval_js('api(%s,%s)' % (json.dumps(action), json.dumps(body)), await_promise=True)
            assert result.get('ok'), result
            return result

        cid = api('customer', {'name':'آزمون اجرت و فاکتور'})['id']
        iid = api('item', {'name':'النگوی آزمایشی', 'cls':'gold', 'weight':1000, 'purity':750,
                            'sale_wage_val':2, 'sale_profit_pct':3, 'sale_vat_pct':99})['id']
        mid = api('item', {'name':'آبشده آزمایشی', 'cls':'melted', 'weight':1000, 'purity':750,
                           'tag':'123', 'lab':'آزمایشگاه نمونه'})['id']
        tab.eval_js("api('state').then(()=>render())", await_promise=True)

        def wait_for(js):
            deadline = time.monotonic()+15
            while time.monotonic()<deadline:
                value = tab.eval_js(js)
                if value:
                    return value
                tab.drain_events(.2)
            raise AssertionError('Timeout: '+js)

        def shot(name):
            tab.drain_events(.5)
            (out/(name+'.png')).write_bytes(base64.b64decode(tab.screenshot_png_b64()))

        def form(kind, trade='item', edit=None):
            tab.eval_js('closeSheet();txnSheet(%s,%s,%s,%s,{cash:false})' % (json.dumps(kind),cid,json.dumps(edit),json.dumps(trade)))
            wait_for("!!document.getElementById('t_w')")
            tab.drain_events(.5)

        for mode,w,h in [('phone',390,844),('pwa',390,844),('desktop',1440,1000)]:
            tab.set_viewport(w,h)
            tab.eval_js("Object.defineProperty(navigator,'standalone',{configurable:true,value:%s})" % ('true' if mode=='pwa' else 'false'))
            for kind,expected in [('gold_in',-102),('gold_out',105)]:
                form(kind)
                assert tab.eval_js("!document.getElementById('t_vat')&&!document.getElementById('t_tag')&&!document.getElementById('t_lab')")
                tab.eval_js("gsSet('t_item',%s);setVal('t_w',100);setVal('t_p',750);setVal('t_pr',750);setVal('t_wage',2);setVal('t_wagekind','pct');setVal('t_prof',%s);recalcTxn()" % (json.dumps(str(iid)),3 if kind=='gold_out' else 0))
                assert tab.eval_js("document.getElementById('t_profnote').textContent.includes(gr(%s))" % abs(expected))
                assert tab.eval_js("!document.getElementById('sheetbody').textContent.includes('مالیات')")
                shot(mode+'-'+kind+'-top')
                tab.eval_js("document.getElementById('t_profnote').scrollIntoView({block:'center'})")
                shot(mode+'-'+kind+'-calculation')
                before = tab.eval_js('(S.data.txns||[]).map(t=>t.id)')
                tab.eval_js("document.querySelector('[data-act=save-txn]').click()")
                row = wait_for('(S.data.txns||[]).find(t=>t.customer_id===%s && t.kind===%s && !%s.includes(t.id))' % (cid,json.dumps(kind),json.dumps(before)))
                assert row['gold']==expected, row
                form(kind, edit=row)
                assert tab.eval_js("!document.getElementById('t_tag')&&!document.getElementById('t_vat')")
                tab.eval_js("setVal('t_note','edited');document.querySelector('[data-act=save-txn]').click()")
                edited = wait_for('(S.data.txns||[]).find(t=>t.id===%s&&t.note==="edited")' % row['id'])
                assert edited['gold']==expected, edited
            for cls,ident in [('gold',iid),('melted',mid)]:
                for editing in (False,True):
                    tab.eval_js('closeSheet();itemSheet(%s,%s)' % ('(S.data.items||[]).find(i=>i.id===%s)' % ident if editing else 'null',json.dumps(cls)))
                    wait_for("!!document.getElementById('it_cls')")
                    assert tab.eval_js("!!document.getElementById('it_tag')&&!!document.getElementById('it_lab')") == (cls=='melted')
                    shot(mode+'-'+cls+('-edit' if editing else '-new'))
                    tab.eval_js("document.getElementById(%s).scrollIntoView({block:'center'})" % json.dumps('it_tag' if cls=='melted' else 'it_note'))
                    shot(mode+'-'+cls+('-edit' if editing else '-new')+'-lower')
            form('gold_in','melted')
            assert tab.eval_js("!document.getElementById('t_title')")
            assert tab.eval_js("!!document.getElementById('t_note')")
            assert tab.eval_js("!!document.getElementById('t_tag')&&!!document.getElementById('t_lab')")
            assert tab.eval_js("Array.from(document.getElementById('t_item').options).some(o=>o.value==='new')")
            tab.eval_js("gsSet('t_item','new')")
            assert tab.eval_js("document.getElementById('t_newrow').style.display !== 'none'")
            shot(mode+'-melted-in')
            form('gold_in','scrap')
            assert tab.eval_js("!document.getElementById('t_title')")
            assert tab.eval_js("!!document.getElementById('t_note')")
            assert tab.eval_js("Array.from(document.getElementById('t_item').options).some(o=>o.value==='new')")
            tab.eval_js("gsSet('t_item','new')")
            assert tab.eval_js("document.getElementById('t_newrow').style.display !== 'none'")
            shot(mode+'-scrap-in')
            tab.eval_js("closeSheet();meltSheet()")
            wait_for("!!document.getElementById('ml_note')")
            assert tab.eval_js("!document.getElementById('ml_title')")
            assert tab.eval_js("!!document.getElementById('ml_note')")
            shot(mode+'-melt-sheet')
            form('sell')
            assert tab.eval_js("!document.getElementById('t_title')")
            assert tab.eval_js("!!document.getElementById('t_vat')&&!!document.getElementById('t_r')")
            shot(mode+'-sale-regression')
            tab.eval_js('closeSheet();printSheet("customer",%s)' % cid)
            shot(mode+'-print')
            url = tab.eval_js('rcpUrl()')
            b64 = tab.eval_js("fetch(%s).then(r=>{if(!r.ok)throw Error(r.status);return r.blob()}).then(b=>new Promise(resolve=>{let f=new FileReader();f.onload=()=>resolve(f.result.split(',')[1]);f.readAsDataURL(b)}))" % json.dumps(url), await_promise=True)
            raw = base64.b64decode(b64)
            assert raw.startswith(b'%PDF')
            text = _pdf_read.text(raw)
            assert 'نرخ' not in text and 'مظنه' not in text, text
            assert '۱۰۲' in text and '۱۰۵' in text, text
            (out/(mode+'-receipt.pdf')).write_bytes(raw)
            print('PASS',mode,'create/edit 102g/105g, assay fields, sale, PDF', flush=True)
        # A stored goods profit is net of the discount. Opening and saving it
        # must not deduct the same discount for a second time.
        discounted = api('txn', {'kind':'gold_out', 'trade':'item', 'item_id':iid,
                                'customer_id':cid, 'weight':10, 'purity':750,
                                'wage_kind':'pct', 'wage_val':2, 'profit_pct':3,
                                'disc_pct':1})['id']
        tab.eval_js("api('state')", await_promise=True)
        row = tab.eval_js('(S.data.txns||[]).find(t=>t.id===%s)' % discounted)
        assert row['gold']==10.4, row
        form('gold_out', edit=row)
        assert tab.eval_js("nval('t_prof')") == 3
        tab.eval_js("setVal('t_note','discount edit');document.querySelector('[data-act=save-txn]').click()")
        row = wait_for('(S.data.txns||[]).find(t=>t.id===%s&&t.note==="discount edit")' % discounted)
        assert row['gold']==10.4, row
        print('PASS discount edit preserves 10.4g', flush=True)
        assert not tab.eval_js('goodsErrors'), tab.eval_js('goodsErrors')
        print('PASS no browser errors; artifacts:',out)


if __name__=='__main__':
    main()
