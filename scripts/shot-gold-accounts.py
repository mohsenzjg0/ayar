#!/usr/bin/env python3
"""Photograph «عیار»'s account screens, so a change can be LOOKED at.

The ledger has its own photo run (shot-gold-shop.py). This one covers the
things a person meets BEFORE they ever see a ledger, and the things only the
admin ever sees: the front door, the thirty-day demo, the wall it ends at, the
form that will not let an account exist without a way to recover it, and the
console Mohsen runs everyone from.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/shot-gold-accounts.py [outdir]
"""
import base64
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402

USER = {"username": "zargar", "email": "karimi@shop.ir",
        "phone": "09123456789", "password": "mohsen-gold-1404"}


def main():
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1
                       else "/tmp/gold-account-shots")
    out.mkdir(parents=True, exist_ok=True)
    shots = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        # The python side holds the ADMIN session throughout, so the run can
        # flip a plan or blank a contact detail between two photographs
        # without ever logging the browser out of the shop's account.
        srv.login()
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 1000)

        def shot(name, js="", wait=0.8, tall=None):
            if tall:
                tab.set_viewport(390, tall)
            if js:
                tab.eval_js(js)
            tab.drain_events(wait)
            path = out / (name + ".png")
            path.write_bytes(base64.b64decode(tab.screenshot_png_b64()))
            shots.append(str(path))
            print("  ▸", path)
            if tall:
                tab.set_viewport(390, 1000)

        # ── the front door ──────────────────────────────────────────────
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(1.4)
        shot("01-login")
        shot("02-signup", "tab('up')", 1.0, tall=1250)
        shot("03-forgot", "tab('fg')", 1.0)
        # A real reset, so the code screen is photographed with a live ticket
        # rather than a hand-made one.
        tab.eval_js("$('g_ident').value=%s;$('form-fg').requestSubmit()"
                    % json.dumps(USER["email"]))
        tab.drain_events(1.6)
        shot("04-otp", "(function(){var b=document.getElementById('otp')"
                       ".children;'3262'.split('').forEach(function(c,i){"
                       "b[i].value=c;b[i].classList.add('has');});})()", 1.0)
        shot("05-login-error",
             "tab('in');$('i_user').value='nobody';$('i_pass').value='wrong-one';"
             "$('form-in').requestSubmit()", 1.6)

        # ── a real signup, and the demo that comes with it ──────────────
        tab.eval_js("tab('up')")
        tab.drain_events(0.6)
        tab.eval_js(
            "$('u_user').value=%s;$('u_email').value=%s;$('u_phone').value=%s;"
            "$('u_pass').value=%s;$('u_pass2').value=%s;"
            "$('form-up').requestSubmit()"
            % tuple(json.dumps(USER[k]) for k in
                    ("username", "email", "phone", "password", "password")))
        tab.drain_events(2.2)
        seed_tab(srv, tab)
        tab.drain_events(2.4)
        shot("06-demo-home", "S.view='home';render()", 1.2, tall=1500)
        shot("07-demo-tools", "S.view='tools';render()", 1.2, tall=2100)
        # The bottom of تنظیمات is where صدا and حساب کاربری live, and a
        # 2100px frame stops just above both of them.
        shot("07b-demo-account",
             "document.getElementById('stage').scrollTop = 99999", 1.0,
             tall=1400)
        shot("08-pro-sheet", "S.view='home';render();proSheet()", 1.4, tall=1400)
        # The card is taller than any phone, and the two things it is FOR —
        # «هیچ ارتقایی را از دست نمی‌دهی» and the one sentence asking for a
        # phone call — are both at the bottom of it.
        shot("08b-pro-sheet-bottom",
             "document.getElementById('sheetbody').scrollTop = 99999", 1.0,
             tall=1400)

        # ── the trial running out ───────────────────────────────────────
        uid = [u for u in srv.get("/api/gold/state")["state"]["admin"]["users"]
               if u["username"] == USER["username"]][0]["id"]
        srv.post("/api/gold/admin/user/plan",
                 {"id": uid, "plan": "demo", "until": "2020-01-01"})
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        tab.eval_js("document.getElementById('stage').scrollTop=0;"
                    "api('state').then(render)")
        tab.drain_events(1.6)
        shot("09-expired-home", "", 1.0, tall=1500)
        # A write that will be refused, so the wall is photographed the way it
        # actually arrives — as the answer to something the shop tried to do.
        tab.eval_js("push('customer',{name:'مشتری تازه'},'ثبت شد')")
        tab.drain_events(2.0)
        shot("10-expired-wall", "", 1.0, tall=1400)

        # ── the contact gate ────────────────────────────────────────────
        srv.post("/api/gold/admin/user/plan", {"id": uid, "plan": "pro",
                                               "days": 0})
        srv.post("/api/gold/admin/user/update", {"id": uid, "email": "",
                                                 "phone": ""})
        tab.eval_js("closeSheet()")
        tab.drain_events(0.6)
        tab.eval_js("api('state').then(render).catch(function(){})")
        tab.drain_events(1.6)
        shot("11-contact-gate", "", 1.0)
        srv.post("/api/gold/admin/user/update",
                 {"id": uid, "email": USER["email"], "phone": USER["phone"]})

        # ── the admin's own copy ────────────────────────────────────────
        tab.eval_js("fetch('/api/gold/auth/logout',{method:'POST',"
                    "headers:{'Content-Type':'application/json'},body:'{}'})",
                    await_promise=True)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        srv.post("/api/gold/admin/user/create",
                 {"username": "shagerd", "password": "another-one-99",
                  "email": "sh@shop.ir", "plan": "demo", "days": 7})
        srv.post("/api/gold/admin/user/create",
                 {"username": "hamkar", "password": "another-one-98",
                  "email": "hk@shop.ir", "phone": "09121110022",
                  "plan": "pro", "days": 0})
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.8)
        shot("12-admin-tools", "S.view='tools';render()", 1.4, tall=2200)
        shot("12b-admin-card",
             "document.getElementById('stage').scrollTop = 99999", 1.0,
             tall=1500)
        shot("13-admin-console", "adminSheet()", 1.4, tall=1500)
        shot("14-admin-user",
             "closeSheet();setTimeout(function(){userSheet(%d);},560)" % uid,
             2.0, tall=2600)
        shot("15-admin-new", "closeSheet();setTimeout(newUserSheet,560)",
             2.0, tall=1500)

        # ── the admin inside somebody else's books ──────────────────────
        tab.eval_js("closeSheet();api('admin/view',{id:%d}).then(function(){"
                    "S.view='home';render();})" % uid)
        tab.drain_events(2.0)
        shot("16-impersonating", "", 1.2, tall=1500)

        errs = tab.eval_js("JSON.stringify(window.__consoleErrors||[])")
        print("\n  %d shots → %s" % (len(shots), out))
        if errs and errs not in ("[]", "null"):
            print("  ⚠ console errors:", errs[:600])
            return 1
        return 0


if __name__ == "__main__":
    sys.exit(main())
