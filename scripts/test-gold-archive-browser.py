#!/usr/bin/env python3
"""«بایگانی موجودی» in a real Chromium at phone/PWA/desktop widths.

A zero piece stays on the active shelf until the shopkeeper files it; filing
and restoring only move where it is LISTED. The ledger (txns, gems, item
weights) is fingerprinted straight from the throwaway SQLite before, during
and after, and the item statement must read the same. Retains screenshots.
Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-archive-browser.py [screenshot-dir]
"""
import base64, hashlib, json, pathlib, sqlite3, sys, tempfile, time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab            # noqa: E402

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="ayar-archive-shots-"))
OUT.mkdir(parents=True, exist_ok=True)
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (("  → " + str(detail)[:300]) if detail and not cond else ""))
    return bool(cond)


def ledger_fp(db):
    c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        txn = c.execute("SELECT * FROM gs_txn ORDER BY id").fetchall()
        gem = c.execute("SELECT * FROM gs_txn_gem ORDER BY rowid").fetchall()
        items = c.execute("SELECT id,owner,name,cls,code,purity,weight,count,folder_id "
                          "FROM gs_item ORDER BY id").fetchall()
    finally:
        c.close()
    return hashlib.sha256(json.dumps([txn, gem, items], default=str).encode()).hexdigest()


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        db = srv.tmp_dir / "data" / "gold-shop.sqlite"
        tab = browser.new_tab(); tab.enable_all(); tab.set_viewport(390, 844)

        def wait_for(js, timeout=15):
            end = time.time() + timeout
            while time.time() < end:
                v = tab.eval_js(js)
                if v:
                    return v
                tab.drain_events(.2)
            raise AssertionError("Timeout: " + js)

        def shot(name):
            tab.drain_events(.4)
            (OUT / (name + ".png")).write_bytes(base64.b64decode(tab.screenshot_png_b64()))

        def stmt(iid):
            return tab.eval_js("api('item?id=%d').then(function(j){return JSON.stringify("
                               "{rows:j.rows,in_sum:j.in_sum,out_sum:j.out_sum})})" % iid,
                               await_promise=True)

        tab.navigate(srv.base_url + "/login")
        tab.eval_js("fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({username:%r,password:%r})}).then(r=>r.json())"
                    % (srv.username, srv.password), await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/"); tab.drain_events(1.5)
        seed_tab(srv, tab)
        wait_for("S.data && (S.data.items||[]).length > 0")
        check("هر دو آپدیت در سرور تست روشن‌اند",
              tab.eval_js("F('inventory_archive') && F('ai_market_language')"))

        pile = tab.eval_js("(S.data.items.filter(function(i){return i.cls==='melted'&&!i.archived"
                           "&&Number(i.weight)>0})[0]||{}).id")
        check("آبشدهٔ دارای موجودی پیدا شد", bool(pile), pile)
        tab.eval_js("(function(){var p=S.data.items.filter(function(i){return i.id===%d})[0];"
                    "return api('txn',{kind:'gold_out',trade:'melted',customer_id:S.data.customers[0].id,"
                    "item_id:p.id,weight:p.weight,purity:p.purity,day:S.data.today}).then(function(){render()})})()"
                    % pile, await_promise=True)
        wait_for("(function(){var i=itemById(%d);return i&&Number(i.weight)===0&&i.archive_eligible})()" % pile)
        positive = tab.eval_js("(S.data.items.filter(function(i){return ['gold','scrap','melted'].indexOf(i.cls)>=0"
                               "&&!i.archived&&Number(i.weight)>0.01})[0]||{}).id")
        fp0 = ledger_fp(db); st0 = stmt(pile)
        check("سابقهٔ کلشِ صفرشده خوانده شد", st0 and len(json.loads(st0)["rows"]) > 0, st0)

        outside = ("Array.from(document.querySelectorAll('#app [data-act=item-edit][data-id=\"%d\"]'))"
                   ".filter(function(e){return !e.closest('[id^=fold-gfa]')}).length" % pile)
        inside = ("(function(f){var b=document.getElementById('fold-gfa'+f);return b?b.querySelectorAll("
                  "'[data-act=item-edit][data-id=\"%d\"]').length:0})" % pile)

        for mode, w, h in (("phone", 390, 844), ("pwa", 390, 844), ("desktop", 1440, 1000)):
            print("\n── %s ──" % mode)
            tab.set_viewport(w, h)
            tab.eval_js("Object.defineProperty(navigator,'standalone',{configurable:true,value:%s})"
                        % ("true" if mode == "pwa" else "false"))
            tab.eval_js("closeSheet();S.view='stock';render()"); tab.drain_events(.8)

            check(mode + ": کلشِ صفر تا بایگانی نشود در موجودی فعال می‌ماند",
                  tab.eval_js("!itemById(%d).archived" % pile) and tab.eval_js(outside) >= 1)
            check(mode + ": دکمهٔ «افزودن به بایگانی» فقط برای جنس صفر هست",
                  tab.eval_js("document.querySelectorAll('[data-act=archive-add][data-id=\"%d\"]').length" % pile) >= 1
                  and (not positive or tab.eval_js(
                      "document.querySelectorAll('[data-act=archive-add][data-id=\"%d\"]').length" % positive) == 0))
            shot("archive-%s-1-active-zero" % mode)

            name = "بایگانی تست " + mode
            tab.eval_js("document.querySelector('[data-act=archive-folder-sheet][data-cls=melted]').click()")
            wait_for("!!document.getElementById('fo_name')")
            check(mode + ": فرم پوشهٔ بایگانی، نوعش را بایگانیِ آبشده می‌گذارد",
                  tab.eval_js("val('fo_purpose')==='archive' && val('fo_cls')==='melted'"))
            tab.eval_js("document.getElementById('fo_name').value=%s;"
                        "document.querySelector('[data-act=save-folder]').click()" % json.dumps(name))
            fid = wait_for("(((S.data.archive_folders||{}).melted||[]).filter(function(f){return f.name===%s})[0]||{}).id"
                           % json.dumps(name))
            check(mode + ": پوشهٔ بایگانی ساخته شد", bool(fid), fid)
            wait_for("!S.busy")

            tab.eval_js("document.querySelector('[data-act=archive-add][data-id=\"%d\"]').click()" % pile)
            wait_for("!!document.getElementById('ar_folder')")
            shot("archive-%s-2-archive-sheet" % mode)
            tab.eval_js("(function(){var v=%s;if(window.gsSet)gsSet('ar_folder',v);"
                        "document.getElementById('ar_folder').value=v})()" % json.dumps(str(fid)))
            check(mode + ": پوشه در فرم انتخاب شد", tab.eval_js("nval('ar_folder')") == fid)
            tab.eval_js("document.querySelector('[data-act=archive-save]').click()")
            wait_for("(function(){var i=itemById(%d);return i&&i.archived&&Number(i.archive_folder_id)===%d})()"
                     % (pile, fid))
            wait_for("!S.busy"); tab.eval_js("S.view='stock';render()"); tab.drain_events(.8)
            check(mode + ": بعد از بایگانی از موجودی فعال رفت", tab.eval_js(outside) == 0, tab.eval_js(outside))
            check(mode + ": و داخل همان پوشهٔ بایگانی نشست", tab.eval_js(inside + "(%d)" % fid) == 1)
            check(mode + ": دکمهٔ بازگردانی دارد",
                  tab.eval_js("document.querySelectorAll('[data-act=archive-restore][data-id=\"%d\"]').length" % pile) >= 1)
            # A filed piece offered «افزودن به بایگانی» right beside «بازگردانی».
            check(mode + ": جنسِ بایگانی‌شده دوباره «افزودن به بایگانی» نمی‌گیرد",
                  tab.eval_js("document.querySelectorAll('[data-act=archive-add][data-id=\"%d\"]').length" % pile) == 0)
            tab.eval_js("(function(){var b=document.getElementById('fold-gfa%d');if(b)b.scrollIntoView({block:'center'})})()" % fid)
            shot("archive-%s-3-archived" % mode)
            check(mode + ": بایگانی به تراکنش/وزن/سابقه دست نزد", ledger_fp(db) == fp0)
            check(mode + ": ریزحساب جنسِ بایگانی‌شده همان است", stmt(pile) == st0)

            tab.eval_js("document.querySelector('#fold-gfa%d [data-act=item-history][data-id=\"%d\"]').click()" % (fid, pile))
            wait_for("(function(){var r=document.getElementById('ithrows');var c=document.getElementById('ithcount');"
                     "return r&&c&&/\\d|[۰-۹]/.test(c.textContent)&&r.children.length>0})()")
            rows = len(json.loads(st0)["rows"])
            check(mode + ": تاریخچهٔ جنس بایگانی‌شده باز می‌شود",
                  tab.eval_js("document.getElementById('ithcount').textContent").find(
                      tab.eval_js("gr(%d)" % rows)) >= 0,
                  tab.eval_js("document.getElementById('ithcount').textContent"))
            shot("archive-%s-4-history" % mode)
            tab.eval_js("closeSheet()"); tab.drain_events(.6)

            tab.eval_js("document.querySelector('[data-act=archive-restore][data-id=\"%d\"]').click()" % pile)
            wait_for("(function(){var i=itemById(%d);return i&&!i.archived&&!i.archive_folder_id})()" % pile)
            wait_for("!S.busy"); tab.eval_js("S.view='stock';render()"); tab.drain_events(.8)
            check(mode + ": بازگردانی، جنس را به موجودی فعال برگرداند",
                  tab.eval_js(outside) >= 1 and tab.eval_js(inside + "(%d)" % fid) == 0)
            check(mode + ": و دوباره قابل بایگانی است",
                  tab.eval_js("document.querySelectorAll('[data-act=archive-add][data-id=\"%d\"]').length" % pile) >= 1)
            shot("archive-%s-5-restored" % mode)
            check(mode + ": بازگردانی هم به تراکنش/وزن/سابقه دست نزد", ledger_fp(db) == fp0)
            check(mode + ": ریزحساب بعد از بازگردانی همان است", stmt(pile) == st0)

        print("\n── گاردها ──")
        fid = tab.eval_js("((S.data.archive_folders||{}).melted||[])[0].id")
        if positive:
            cls = tab.eval_js("itemById(%d).cls" % positive)
            pf = tab.eval_js("(((S.data.archive_folders||{})[%s]||[])[0]||{}).id" % json.dumps(cls)) or fid
            refused = tab.eval_js("api('item/archive',{id:%d,folder_id:%s}).then(function(j){return {ok:true}},"
                                  "function(e){return {ok:false,error:String(e&&e.message||e)}})"
                                  % (positive, json.dumps(pf)), await_promise=True)
            check("جنس دارای موجودی بی‌صدا بایگانی نمی‌شود (پیام خودِ قاعده)",
                  tab.eval_js("!itemById(%d).archived" % positive) and not (refused or {}).get("ok")
                  and "صفر" in (refused or {}).get("error", ""), refused)
            check("و این تلاش هم چیزی در دفتر عوض نکرد", ledger_fp(db) == fp0)

        errs = list(tab.exceptions) + [t for (k, t) in tab.console_messages if k == "error"]
        check("هیچ خطای کنسولی نیست", not errs, errs[:5])
    print("\nقبول: %d   رد: %d   تصویرها: %s" % (len(PASS), len(FAIL), OUT))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
