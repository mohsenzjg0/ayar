#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A shop whose silver has not been migrated yet must still LOOK right.

Between «a candidate is ready» and «Mohsen publishes it», the shared ledger
still holds legacy silver — one `silver` book, counted in grams of pure metal.
The candidate build reads that shape on purpose, and this checks it on a real
screen rather than in a return value: the shelf says نقره, the quantity is the
pure-gram figure the published build would also show, and nothing about the
row is silently rewritten by having looked at it.

Needs a real chromium, so run OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-silver-legacy-ui.py
"""
import base64
import pathlib
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import tab_owner          # noqa: E402

PASS, FAIL = [], []
SHOTS = pathlib.Path("/opt/mohsen-app/data/shots/silver-legacy")


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


def closed_control_db():
    """A control plane that has NOT published the silver update."""
    f = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
    c = sqlite3.connect(f.name)
    c.execute("CREATE TABLE update_state(id TEXT PRIMARY KEY, state TEXT NOT NULL)")
    c.execute("INSERT INTO update_state VALUES('silver_types','pending')")
    c.commit()
    c.close()
    return f.name


def browser_errors(tab):
    """Every uncaught exception and console.error this tab has seen.

    Read straight from the CDP driver's own event lists — `exceptions` from
    Runtime.exceptionThrown, `console_messages` from Runtime.consoleAPICalled.
    An earlier version asked for a `console_errors()` method the driver does
    not have, behind a hasattr() that quietly returned «no errors» every time.
    """
    tab.drain_events(0.4)
    errs = list(tab.exceptions) + [text for kind, text in tab.console_messages
                                   if kind == "error"]
    return [e for e in errs if "favicon" not in str(e).lower()]


def shoot(tab, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    png = base64.b64decode(tab.screenshot_png_b64())
    path = SHOTS / (name + ".png")
    path.write_bytes(png)
    print("     ↪ %s (%d KB)" % (path, len(png) // 1024))
    return path


def main():
    control = closed_control_db()
    with IsolatedServer(extra_env={"AYAR_RELEASE_DB": control}) as srv, \
            HeadlessChromium() as browser:
        db = srv.tmp_dir / "data" / "gold-shop.sqlite"

        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.5)

        tab.eval_js("api('state')", await_promise=True, timeout=10)
        owner_id = tab_owner(tab)

        # A shelf exactly as an older build wrote it: one `silver` unit, the
        # assay in `purity`, nothing that names a book.
        conn = sqlite3.connect(str(db), timeout=30)
        conn.execute(
            "INSERT INTO gs_item(owner,name,cls,unit,purity,weight,count,"
            "created_at) VALUES(?,?,'silver','silver',?,?,0,'2026-09-01')",
            (owner_id, "ساچمهٔ قدیمی ۹۹۵", 995.0, 806.0))
        conn.execute(
            "INSERT INTO gs_item(owner,name,cls,unit,purity,weight,count,"
            "created_at) VALUES(?,?,'silver','silver',?,?,0,'2026-09-01')",
            (owner_id, "نقرهٔ متفرقهٔ قدیمی", 925.0, 100.0))
        conn.commit()
        before = conn.execute(
            "SELECT id,unit,purity,weight FROM gs_item WHERE cls='silver' "
            "ORDER BY id").fetchall()
        conn.close()

        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(2.0)
        tab.eval_js("api('state')", await_promise=True, timeout=10)
        tab.drain_events(0.6)

        rows = tab.eval_js(
            "JSON.stringify((S.data.items||[]).filter(function(i){"
            "return i.cls==='silver';}).map(function(i){return {"
            "name:i.name,unit:i.unit,purity:i.purity,weight:i.weight,"
            "silver_type:i.silver_type,wsilver:i.wsilver};}))")
        import json
        rows = json.loads(rows)
        by = {r["name"]: r for r in rows}

        check("۱. هر دو قفسهٔ قدیمی نقره به برنامه رسیدند", len(rows) == 2, rows)
        check("۲. واحدشان هنوز دقیقاً «silver» است",
              all(r["unit"] == "silver" for r in rows), rows)
        check("۳. عیار ۹۹۵ همان ۹۹۵ مانده",
              by["ساچمهٔ قدیمی ۹۹۵"]["purity"] == 995.0, by.get("ساچمهٔ قدیمی ۹۹۵"))
        check("۴. عیار ۹۲۵ همان ۹۲۵ مانده",
              by["نقرهٔ متفرقهٔ قدیمی"]["purity"] == 925.0, by.get("نقرهٔ متفرقهٔ قدیمی"))
        check("۵. وزن خالص ۹۹۵ روی صفحه ۸۰۱٫۹۷ است",
              abs(by["ساچمهٔ قدیمی ۹۹۵"]["wsilver"] - 801.97) < 0.01,
              by["ساچمهٔ قدیمی ۹۹۵"])
        check("۶. وزن خالص ۹۲۵ روی صفحه ۹۲٫۵ است",
              abs(by["نقرهٔ متفرقهٔ قدیمی"]["wsilver"] - 92.5) < 0.01,
              by["نقرهٔ متفرقهٔ قدیمی"])

        # The shelf, on screen — reached the way a shopkeeper reaches it.
        opened = tab.eval_js(
            "(function(){var b=[].slice.call(document.querySelectorAll("
            "'button,[data-view],[data-tab],a')).filter(function(e){"
            "return (e.innerText||'').trim().indexOf('موجودی')===0;});"
            "if(!b.length)return false;b[0].click();return true;})()")
        tab.drain_events(1.4)
        check("۷. تبِ «موجودی» باز شد", opened is True)
        tab.eval_js(
            "(function(){var e=[].slice.call(document.querySelectorAll('*'))"
            ".filter(function(x){return x.children.length===0 &&"
            " (x.innerText||'').indexOf('ساچمهٔ قدیمی')>=0;});"
            "if(e.length)e[0].scrollIntoView({block:'center'});})()")
        tab.drain_events(1.0)
        shoot(tab, "shelf-legacy-silver")

        text = tab.eval_js("document.body.innerText")
        check("۸. قفسهٔ نقرهٔ قدیمی روی صفحه دیده می‌شود",
              "ساچمهٔ قدیمی ۹۹۵" in text and "نقرهٔ متفرقهٔ قدیمی" in text,
              text[:400])
        check("۹. و «نقره» صدا زده می‌شود، نه «طلا»", "نقره" in text)
        # The shelf card states the assay it was bought at — the very number
        # the flawed migration overwrote with 999.9 on every silver row.
        check("۱۰. کارت قفسه عیار واقعی را می‌نویسد (۹۹۵ و ۹۲۵)",
              "عیار ۹۹۵" in text and "عیار ۹۲۵" in text, text[:600])
        check("۱۱. و وزن ترازویی هر ردیف سر جایش است",
              "۸۰۶ گرم" in text and "۱۰۰ گرم" in text, text[:600])

        # …and nothing was rewritten by the act of rendering it.
        conn = sqlite3.connect(str(db), timeout=30)
        after = conn.execute(
            "SELECT id,unit,purity,weight FROM gs_item WHERE cls='silver' "
            "ORDER BY id").fetchall()
        ledger = conn.execute(
            "SELECT count(*) FROM gs_meta WHERE owner=-1 AND key LIKE 'migration:%'"
        ).fetchone()[0]
        conn.close()
        check("۱۲. باز کردن برنامه هیچ ردیفی را جابه‌جا نکرد", after == before,
              (before, after))
        check("۱۳. و هیچ رکورد میگریشنی ثبت نشد — آپدیت هنوز منتشر نشده است",
              ledger == 0)

        errs = browser_errors(tab)
        check("۱۴. هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])

        # …and prove that check could have failed, on this very page:
        # `new_tab()` attaches to the browser's one page, so a separate probe
        # tab would share — and pollute — the lists above. Throw once, log
        # once, and both must be caught.
        tab.eval_js("setTimeout(function(){throw new Error('ayar-js-probe')},0);"
                    "console.error('ayar-console-probe')")
        caught = browser_errors(tab)
        check("۱۵. بررسی خطا واقعی است: استثنای عمدی گرفته شد",
              any("ayar-js-probe" in str(e) for e in caught), caught)
        check("۱۶. و console.error عمدی هم گرفته شد",
              any("ayar-console-probe" in str(e) for e in caught), caught)

    print("\n" + "═" * 62)
    print("  قبول: %-5d رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
