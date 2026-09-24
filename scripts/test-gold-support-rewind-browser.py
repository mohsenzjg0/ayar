#!/usr/bin/env python3
"""«پشتیبانی عیار»، «بازگردانی دفتر»، «تغییر رمز با کد ایمیل» و «هشدار حذف» —
in a real Chromium, against a throwaway server and invented shops.

Mohsen, 2026-09-15. Nothing here touches a real ledger: the server is an
IsolatedServer in a temp dir, the shops are made up, and this process reaches
the server's files only through that temp dir (MOHSEN_BASE_DIR is set before
any module is imported).

    python3 scripts/test-gold-support-rewind-browser.py [screenshot_dir]
"""
import base64
import http.cookiejar
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")
os.environ["RESEND_API_KEY"] = ""

from _cdp_driver import HeadlessChromium  # noqa: E402
from _test_server_harness import IsolatedServer, post_as  # noqa: E402

SHOTS = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
FAILS = []
EMAIL, PHONE, PASSWORD = "shop.test@example.com", "09121234567", "ShopPass2026!x"


def _png(width=160, height=100):
    """A real, decodable PNG (a gold gradient) — big enough to be a picture."""
    import struct
    import zlib
    raw = b"".join(b"\x00" + b"".join(bytes((200, 150 + (x * 90 // width), 60 + (y * 120 // height)))
                                       for x in range(width)) for y in range(height))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


PNG = _png()


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


def pause(tab, secs):
    end = time.time() + secs
    while time.time() < end:
        tab.drain_events(0.25)


def until(tab, js, secs=12):
    end = time.time() + secs
    while time.time() < end:
        try:
            if tab.eval_js(js):
                return True
        except Exception:
            pass
        pause(tab, 0.3)
    return False


def shot(tab, name):
    if SHOTS:
        SHOTS.mkdir(parents=True, exist_ok=True)
        data = tab.send("Page.captureScreenshot", {"format": "png"})
        (SHOTS / (name + ".png")).write_bytes(base64.b64decode(data["data"]))


def device(tab, kind):
    if kind == "desktop":
        tab.send("Emulation.setDeviceMetricsOverride",
                 {"width": 1366, "height": 800, "deviceScaleFactor": 1, "mobile": False})
    else:
        tab.send("Emulation.setDeviceMetricsOverride",
                 {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})


def js(tab, expr, wait=False):
    return tab.eval_js(expr, await_promise=wait)


def api(tab, path, body=None):
    if body is None:
        return js(tab, "api(%s).then(j=>j,e=>({ok:false,error:e.message}))" % json.dumps(path), True)
    return js(tab, "api(%s,%s).then(j=>j,e=>({ok:false,error:e.message}))"
              % (json.dumps(path), json.dumps(body)), True)


def act(tab, name, data_id=None, extra=""):
    """Fire one data-act the way a tap does (the app's single click handler)."""
    return js(tab, "(()=>{const b=document.createElement('button');b.dataset.act=%s;%s%s"
                   "document.body.appendChild(b);b.click();b.remove();return 1})()"
              % (json.dumps(name), ("b.dataset.id=%s;" % json.dumps(str(data_id))) if data_id else "", extra))


def click(tab, selector):
    return js(tab, "(()=>{const e=document.querySelector(%s);if(!e)return false;e.click();return true})()"
              % json.dumps(selector))


def text(tab, selector):
    return js(tab, "(()=>{const e=document.querySelector(%s);return e?e.innerText:''})()" % json.dumps(selector)) or ""


def no_overflow(tab):
    return js(tab, "(()=>{const b=document.getElementById('sheetbody');return b.scrollWidth-b.clientWidth<=1"
                   "&&document.documentElement.scrollWidth<=innerWidth+1})()")


def fresh_login(srv, ident, password):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    return post_as(opener, srv.base_url, "/api/gold/auth/login", {"username": ident, "password": password})


def live_code(srv, ticket):
    rows = srv.get("/api/gold/state")["state"]["admin"]["resets"]
    return next((r["code"] for r in rows if r["ticket"] == ticket), "")


def main():
    profile = tempfile.mkdtemp(prefix="support-rewind-")
    try:
        return run(profile)
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def run(profile):
    with IsolatedServer(extra_env={"AYAR_HISTORY_OFF": "1"}) as srv, \
            HeadlessChromium(profile_dir=profile) as browser:
        os.environ["MOHSEN_BASE_DIR"] = str(srv.tmp_dir)
        import gold_shop as g
        import ayar_support as SP
        import ayar_history as H
        assert g._db_path().startswith(str(srv.tmp_dir))
        assert SP.db_path().startswith(str(srv.tmp_dir)) and H.db_path().startswith(str(srv.tmp_dir))
        srv.login()
        tab = browser.new_tab()
        tab.enable_all()
        device(tab, "phone")
        tab.navigate(srv.base_url + "/apps/gold/login")
        js(tab, "fetch('/api/gold/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},"
                "body:JSON.stringify({email:%s,phone:%s,password:%s})}).then(r=>r.json())"
           % (json.dumps(EMAIL), json.dumps(PHONE), json.dumps(PASSWORD)), True)
        users = srv.get("/api/gold/state")["state"]["admin"]["users"]
        uid = [u for u in users if u["email"] == EMAIL][0]["id"]
        # A second, invented shop whose books must never move.
        other = g.admin_create_user({"username": "othershop", "email": "other@example.com",
                                     "phone": "09129998877", "password": "OtherPass2026!x",
                                     "plan": "pro", "days": 60})
        oc = g.save_customer(other, {"name": "مشتری دیگر"})
        ob = g.save_bank(other, {"name": "بانک دیگر", "kind": "bank"})
        g.add_txn(other, {"kind": "money_in", "customer_id": oc, "bank_id": ob, "total": 7_000_000})
        tab.navigate(srv.base_url + "/apps/gold/")
        until(tab, "!!(window.S&&S.data)")
        pause(tab, 1.2)
        js(tab, "window.confirm=()=>true;1")
        check("all four updates are on for this test site",
              js(tab, "F('ledger_rewind')&&F('delete_guard')&&F('account_security')"))

        # ═══ 1. «پشتیبانی عیار» ═══════════════════════════════════════════
        act(tab, "ticket-sheet")
        until(tab, "!!document.querySelector('.sp-mine')", 6)
        pause(tab, .6)
        shot(tab, "01-ticket-sheet-phone")
        check("the ticket card opens with «تیکت‌های من» at the top",
              "تیکت‌های من" in text(tab, ".sp-mine"))
        click(tab, ".sp-mine")
        until(tab, "!!document.querySelector('#sp-list .sp-top')", 6)
        pause(tab, .5)
        shot(tab, "02-my-tickets-empty")
        check("an empty list says so and offers a new ticket",
              "هنوز تیکتی نفرستادی" in text(tab, "#sp-list"))
        check("the removed email/push promise is absent from the ticket list",
              "پاسخ پشتیبانی همین‌جا" not in text(tab, "#sp-list"))
        act(tab, "ticket-new")
        until(tab, "!!document.getElementById('tk_msg')", 6)
        js(tab, "document.getElementById('tk_msg').value='سلام، بانک ملت را اشتباهی پاک کردم. می‌شود برگردد؟';1")
        click(tab, "#tk_submit")
        opened = until(tab, "!!document.querySelector('#sp-msgs .sp-msg.me')", 10)
        pause(tab, .8)
        shot(tab, "03-thread-after-send")
        check("sending a ticket lands in its conversation", opened)
        tid = js(tab, "SUP.id")
        check("the conversation is ticket #1", tid == 1, tid)
        geo = js(tab, """(()=>{const p=document.getElementById('sheetpanel').getBoundingClientRect(),
            c=document.getElementById('sp-compose').getBoundingClientRect(),
            m=document.querySelector('#sp-msgs .sp-msg.me').getBoundingClientRect();
            return {panelBottom:p.bottom,composeBottom:c.bottom,msgLeft:m.left,msgRight:m.right,mid:(p.left+p.right)/2}})()""")
        check("the box to write in sits at the bottom of the card",
              abs(geo["panelBottom"] - geo["composeBottom"]) < 40, geo)
        check("the shop's own message is on the left (RTL chat mirror)",
              geo["msgLeft"] < geo["mid"], geo)
        check("no sideways scroll in the thread", no_overflow(tab))

        # Mohsen answers from the bot (the worker's own functions), with a photo.
        SP.support_reply(tid, "سلام، وقت‌تان بخیر 🌷\nاز «تنظیمات ← بازگردانی دفتر» گزینهٔ «دیروز» را بزنید.",
                         blob=PNG, actor="telegram:test")
        row = SP.claim_delivery()
        SP.finish_delivery(row["id"], SP.deliver(row))
        api(tab, "state")
        js(tab, "syncNotifBadge();1")
        pause(tab, .5)
        check("the ticket button shows the unread dot", js(tab, "!!document.querySelector('#ticketBtn .sp-dot')"))
        act(tab, "support-list")
        until(tab, "!!document.querySelector('.sp-row.unread')", 6)
        pause(tab, .5)
        shot(tab, "04-list-unread")
        check("the list marks the answered ticket unread", "پاسخ تازه" in text(tab, ".sp-row.unread"))
        click(tab, ".sp-row.unread")
        until(tab, "!!document.querySelector('#sp-msgs .sp-msg.them')", 8)
        until(tab, "(()=>{const i=document.querySelector('.sp-msg.them img.sp-img');return i&&i.complete&&i.naturalWidth>0})()", 8)
        pause(tab, .6)
        shot(tab, "05-thread-with-answer")
        them = js(tab, """(()=>{const p=document.getElementById('sheetpanel').getBoundingClientRect(),
            m=document.querySelector('#sp-msgs .sp-msg.them').getBoundingClientRect();return {right:m.right,mid:(p.left+p.right)/2}})()""")
        check("support's answer is on the right under «پشتیبانی عیار»",
              them["right"] > them["mid"] and "پشتیبانی عیار" in text(tab, ".sp-msg.them .sp-who"), them)
        check("the removed email/push promise is absent from the conversation",
              "پاسخ‌ها با ایمیل" not in text(tab, "#sp-wrap"))
        check("support's photo is shown in the bubble",
              js(tab, "(()=>{const i=document.querySelector('.sp-msg.them img.sp-img');return !!i&&i.naturalWidth>0})()"))
        api(tab, "state")
        js(tab, "syncNotifBadge();1")
        check("opening it cleared the unread dot", not js(tab, "!!document.querySelector('#ticketBtn .sp-dot')"))
        js(tab, "document.getElementById('sp-text').value='خیلی ممنون، الان امتحان می‌کنم';1")
        click(tab, "#sp-compose .sp-send")
        check("the shop's reply appears at once",
              until(tab, "[...document.querySelectorAll('.sp-msg.me .sp-txt')].some(e=>/الان امتحان/.test(e.innerText))", 8))
        png_path = os.path.join(profile, "shot.png")
        pathlib.Path(png_path).write_bytes(PNG)
        pause(tab, 3.2)  # the three-second wall between two messages
        node = tab.send("DOM.getDocument", {"depth": -1})
        got = tab.send("DOM.querySelector", {"nodeId": node["root"]["nodeId"], "selector": "input.sp-file"})
        tab.send("DOM.setFileInputFiles", {"nodeId": got["nodeId"], "files": [png_path]})
        check("a screenshot from the shop arrives in the thread",
              until(tab, "document.querySelectorAll('.sp-msg.me img.sp-img').length===1", 10))
        pause(tab, .8)
        shot(tab, "06-thread-shop-photo")
        check("…and the bot owes Mohsen a card for the reply and the photo",
              len([m for m in SP.pending_for_bot(20) if m["ticket_id"] == tid]) >= 2)
        act(tab, "support-close", tid)
        check("the shop can close the ticket",
              until(tab, "!!document.querySelector('#sp-closed.sp-closed')", 6))
        pause(tab, .4)
        shot(tab, "07-thread-closed")
        check("…and it says how to open it again", "دوباره باز شود" in text(tab, "#sp-closed"))
        js(tab, "closeSheet()")
        pause(tab, .8)
        js(tab, "notifSheet('all')")
        until(tab, "!!document.querySelector('[data-act=\"notif-support\"]')", 8)
        pause(tab, .6)
        shot(tab, "08-notification-card")
        check("the bell's card has «مشاهدهٔ گفتگو»", "مشاهدهٔ گفتگو" in text(tab, "[data-act=\"notif-support\"]"))
        click(tab, "[data-act=\"notif-support\"]")
        check("…which opens the conversation", until(tab, "SUP.id===%d&&!!document.getElementById('sp-msgs')" % tid, 8))
        js(tab, "closeSheet()")
        pause(tab, .6)
        tab.navigate(srv.base_url + "/apps/gold/?app=1&ticket=%d" % tid)
        check("an email's link opens that ticket straight away",
              until(tab, "!!window.SUP&&SUP.id===%d&&!!document.getElementById('sp-msgs')" % tid, 12))
        check("…and wipes the pointer from the address bar", "ticket=" not in js(tab, "location.search"))
        js(tab, "window.confirm=()=>true;1")
        device(tab, "desktop")
        pause(tab, .8)
        shot(tab, "09-thread-desktop")
        check("desktop: no sideways scroll in the thread", no_overflow(tab))
        device(tab, "phone")
        js(tab, "closeSheet()")
        pause(tab, .6)

        # ═══ 2. «هشدار حذف» + «بازگردانی دفتر» ════════════════════════════
        REAL = time.time()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(REAL - 40 * 86400))
        with g._DB_LOCK:
            g.db().execute("UPDATE gs_user SET created_at=? WHERE id=?", (stamp, uid))
            g.db().commit()
        cid = api(tab, "customer", {"name": "علی"})["id"]
        bid = api(tab, "bank", {"name": "ملت", "kind": "bank"})["id"]
        for n in range(3):
            api(tab, "txn", {"kind": "money_in", "customer_id": cid, "bank_id": bid, "total": 1_000_000 * (n + 1)})
        seed_path = os.path.join(profile, "seed.sqlite")
        src, dst = sqlite3.connect(g._db_path()), sqlite3.connect(seed_path)
        src.backup(dst)
        dst.close()
        src.close()
        seed_rows = {k: d for k, (_o, d) in H._scan(sqlite3.connect(seed_path), uid).items()}
        H.add_seed(seed_path, REAL - 8 * 86400, "test seed")
        H.capture(now=REAL - 30 * 3600, force=True)
        state_before = {k: d for k, (_o, d) in H._scan(g.db(), uid).items()}
        others_before = H._others_digest(g.db(), uid)

        act(tab, "del-bank", bid)
        until(tab, "!!document.querySelector('.dg-list')", 8)
        pause(tab, .6)
        shot(tab, "10-delete-guard-bank")
        guard = text(tab, "#sheetbody")
        check("deleting a bank with documents shows what goes with it",
              "۳ سند" in guard and "ملت" in guard, guard[:300])
        check("…and points at «بازگردانی دفتر»", "بازگردانی دفتر" in guard)
        click(tab, "[data-act=\"dg-go\"]")
        check("«حذف کن» deletes it", until(tab, "!(S.data.banks||[]).some(b=>b.name==='ملت')", 8))
        added = api(tab, "customer", {"name": "رضای تازه"})
        check("something new is written after the mistake", added.get("ok"), added)
        H.capture(now=REAL - 2 * 3600, force=True)
        pause(tab, .6)

        act(tab, "settings-sheet")
        until(tab, "!!document.querySelector('[data-act=\"rewind-sheet\"]')", 10)
        pause(tab, .6)
        click(tab, "[data-act=\"rewind-sheet\"]")
        until(tab, "document.querySelectorAll('.rw-opt').length===3", 10)
        pause(tab, .6)
        shot(tab, "11-rewind-options")
        opts = text(tab, "#rw-body")
        check("three choices: دیروز, هفتهٔ قبل, ماه قبل",
              "دیروز" in opts and "هفتهٔ قبل" in opts and "ماه قبل" in opts, opts[:200])
        check("«دیروز» has an exact point", "نسخهٔ دقیق همین لحظه" in text(tab, ".rw-opt[data-k=\"day\"]"))
        check("«هفتهٔ قبل» points at the nearest versions", "نزدیک‌ترین" in text(tab, ".rw-opt[data-k=\"week\"]"))
        check("no sideways scroll in the rewind card", no_overflow(tab))
        click(tab, ".rw-opt[data-k=\"day\"]")
        until(tab, "!!document.getElementById('rw-go')", 12)
        pause(tab, .6)
        shot(tab, "12-rewind-preview-day")
        pv = text(tab, "#rw-body")
        check("the preview says the bank comes back, by name", "برمی‌گردند" in pv and "ملت" in pv, pv[:400])
        check("…and that what was added since goes away, by name",
              "برداشته می‌شوند" in pv and "رضای تازه" in pv, pv[:400])
        click(tab, "#rw-go")
        check("the rewind finishes", until(tab, "!!document.querySelector('.rw-done')", 15))
        pause(tab, .8)
        shot(tab, "13-rewind-done")
        after = {k: d for k, (_o, d) in H._scan(g.db(), uid).items()}
        check("the shop's books are exactly as they were 24h ago (in the history)", after == state_before)
        check("the bank is back in the app", js(tab, "(S.data.banks||[]).some(b=>b.name==='ملت')"))
        check("the other shop did not move", H._others_digest(g.db(), uid) == others_before)
        check("Mohsen is owed a notice", any(r["owner"] == uid for r in H.pending_notices()))
        js(tab, "closeSheet()")
        pause(tab, .6)

        act(tab, "rewind-sheet")
        until(tab, "document.querySelectorAll('.rw-opt').length===3", 10)
        click(tab, ".rw-opt[data-k=\"week\"]")
        until(tab, "!!document.querySelector('[data-act=\"rewind-point\"]')", 8)
        pause(tab, .6)
        shot(tab, "14-rewind-week-choose")
        wk = text(tab, "#rw-body")
        check("older than the history: the nearest version before AND after, with exact times",
              "قبل از آن" in wk and "بعد از آن" in wk and "ساعت" in wk, wk[:300])
        click(tab, "[data-act=\"rewind-point\"][data-w=\"before\"]")
        until(tab, "!!document.getElementById('rw-go')||/تغییری/.test(document.getElementById('rw-body').innerText)", 12)
        pause(tab, .5)
        shot(tab, "15-rewind-preview-seed")
        if js(tab, "!!document.getElementById('rw-go')"):
            click(tab, "#rw-go")
            until(tab, "!!document.querySelector('.rw-done')", 15)
        seed_after = {k: d for k, (_o, d) in H._scan(g.db(), uid).items()}
        check("rewinding to the backup gives the backup's books", seed_after == seed_rows)
        check("the other shop still did not move", H._others_digest(g.db(), uid) == others_before)
        device(tab, "desktop")
        act(tab, "rewind-sheet")
        until(tab, "document.querySelectorAll('.rw-opt').length===3", 10)
        pause(tab, .8)
        shot(tab, "16-rewind-options-desktop")
        check("desktop: no sideways scroll in the rewind card", no_overflow(tab))
        device(tab, "phone")
        js(tab, "closeSheet()")
        pause(tab, .6)

        # ═══ 3. «تغییر رمز با کد ایمیل»، «فراموشی»، «تغییر ایمیل» ═══════════
        before_resets = len(srv.get("/api/gold/state")["state"]["admin"]["resets"])
        legacy = api(tab, "auth/password", {"current": PASSWORD, "password": "NoCodePass2026!"})
        check("the old change-password call (no code) is refused", not legacy.get("ok"), legacy)
        act(tab, "pass-sheet")
        until(tab, "!!document.getElementById('ap_cur')", 8)
        pause(tab, .6)
        shot(tab, "17-password-change")
        check("the change pane names where the code goes", "ex" in text(tab, "#acc-pane") or "@" in text(tab, "#acc-pane"))
        js(tab, "document.getElementById('ap_cur').value='wrong-password';document.getElementById('ap_new').value='BrandNew2026!x';"
                "document.getElementById('ap_new2').value='BrandNew2026!x';1")
        click(tab, "#acc-go")
        pause(tab, 1.2)
        check("a wrong current password sends no code",
              len(srv.get("/api/gold/state")["state"]["admin"]["resets"]) == before_resets
              and not js(tab, "!!document.getElementById('acc-code-in')"))
        js(tab, "document.getElementById('ap_cur').value=%s;1" % json.dumps(PASSWORD))
        click(tab, "#acc-go")
        until(tab, "!!document.getElementById('acc-code-in')", 8)
        pause(tab, 1.2)
        shot(tab, "18-password-code-sent")
        timers = text(tab, "#acc-timers")
        check("the code box shows the code's life and the resend wait", "اعتبار کد" in timers and "کد تازه" in timers, timers)
        code = live_code(srv, js(tab, "ACC.ticket"))
        check("a six-digit code was issued for this account", len(code) == 6, code)
        js(tab, "document.getElementById('acc-code-in').value='000000';1")
        click(tab, "#acc-go")
        pause(tab, 1.2)
        check("a wrong code changes nothing", fresh_login(srv, EMAIL, PASSWORD).get("ok"))
        js(tab, "document.getElementById('acc-code-in').value=%s;1" % json.dumps(code))
        click(tab, "#acc-go")
        check("the right code changes the password", until(tab, "!document.getElementById('acc-code-in')", 8))
        pause(tab, .8)
        check("the old password no longer works", not fresh_login(srv, EMAIL, PASSWORD).get("ok"))
        check("the new one does", fresh_login(srv, EMAIL, "BrandNew2026!x").get("ok"))
        check("the login page cannot spend a settings code",
              not post_as(urllib.request.build_opener(), srv.base_url, "/api/gold/auth/reset",
                          {"ticket": js(tab, "ACC.ticket") or "x", "code": code, "password": "Other2026!x"}).get("ok"))
        tab.navigate(srv.base_url + "/apps/gold/")
        until(tab, "!!(window.S&&S.data)")
        pause(tab, 1)
        js(tab, "window.confirm=()=>true;1")
        check("this device stays signed in after its own change", js(tab, "!!S.data.session&&!S.data.session.admin"))

        act(tab, "pass-sheet")
        until(tab, "!!document.querySelector('[data-act=\"acc-mode\"][data-k=\"forgot\"]')", 8)
        click(tab, "[data-act=\"acc-mode\"][data-k=\"forgot\"]")
        until(tab, "!!document.getElementById('acc-newpw')", 6)
        pause(tab, .5)
        shot(tab, "19-password-forgot")
        # The two-minute wall is shared with the code just used: step past it.
        with g._DB_LOCK:
            g.db().execute("UPDATE gs_reset_gate SET resend_at=0, hits=0")
            g.db().commit()
        click(tab, "#acc-go")
        until(tab, "!!document.getElementById('acc-code-in')", 8)
        code2 = live_code(srv, js(tab, "ACC.ticket"))
        js(tab, "document.getElementById('acc-code-in').value=%s;document.getElementById('ap_new').value='Forgot2026!xyz';"
                "document.getElementById('ap_new2').value='Forgot2026!xyz';1" % json.dumps(code2))
        pause(tab, .4)
        shot(tab, "20-password-forgot-filled")
        click(tab, "#acc-go")
        check("«فراموشی» sets a new password without the old one",
              until(tab, "!document.getElementById('acc-code-in')", 8))
        pause(tab, .6)
        check("…and it works", fresh_login(srv, EMAIL, "Forgot2026!xyz").get("ok"))
        tab.navigate(srv.base_url + "/apps/gold/")
        until(tab, "!!(window.S&&S.data)")
        pause(tab, 1)

        with g._DB_LOCK:
            g.db().execute("UPDATE gs_reset_gate SET resend_at=0, hits=0")
            g.db().commit()
        act(tab, "email-sheet")
        until(tab, "!!document.getElementById('ae_email')", 8)
        check("the removed old-email notice copy is absent",
              "به ایمیل فعلی هم خبر داده می‌شود" not in text(tab, "#sheetpanel"))
        check("email and password fields in email-sheet are right-aligned",
              js(tab, "getComputedStyle(document.getElementById('ae_email')).textAlign === 'right' && "
                      "getComputedStyle(document.getElementById('ae_cur')).textAlign === 'right'"))
        js(tab, "document.getElementById('ae_email').value='new.address@example.com';"
                "document.getElementById('ae_cur').value='Forgot2026!xyz';1")
        pause(tab, .4)
        shot(tab, "21-email-change")
        click(tab, "#acc-go")
        until(tab, "!!document.getElementById('acc-code-in')", 8)
        code3 = live_code(srv, js(tab, "ACC.ticket"))
        check("the email code went to the NEW address",
              any(r["ticket"] == js(tab, "ACC.ticket") and r["dest"] == "new.address@example.com"
                  for r in srv.get("/api/gold/state")["state"]["admin"]["resets"]))
        js(tab, "document.getElementById('acc-code-in').value=%s;1" % json.dumps(code3))
        click(tab, "#acc-go")
        check("the email changes with the code",
              until(tab, "(S.data.session.plan||{}).email==='new.address@example.com'", 10))
        pause(tab, .6)

        act(tab, "settings-sheet")
        until(tab, "!!document.querySelector('[data-act=\"email-sheet\"]')", 10)
        pause(tab, .8)
        js(tab, "document.querySelector('[data-act=\"email-sheet\"]').scrollIntoView({block:'center'})")
        pause(tab, .4)
        shot(tab, "22-settings-account-card")
        check("the removed account-isolation copy is absent",
              "اطلاعات هر کاربر کاملاً جدا است" not in text(tab, "#sheetpanel"))
        js(tab, "closeSheet()")
        pause(tab, .4)

        errors = [e for e in tab.exceptions if "ResizeObserver" not in e]
        check("no script errors on any of these screens", not errors, errors[:5])

    print()
    if FAILS:
        print("FAILED %d:" % len(FAILS))
        for f in FAILS:
            print("  -", f)
        return 1
    print("SUPPORT_REWIND_BROWSER_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
