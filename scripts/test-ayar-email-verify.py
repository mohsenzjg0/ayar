#!/usr/bin/env python3
"""«تأیید ایمیل» — signup takes a code, and an unproven address gets a card
nobody can close.

Mohsen, 2026-09-19: «ثبت نام هم باید از این به بعد با تایید ایمیل باشه»
and «کاربران فعلی که ایمیلشون تایید نشده … یه پنجره براش باز بشه که قابل
بستن نباشه … اگه ایمیل رو اشتباه ثبت کرده بود مستقیم هدایت بشه به قسمت
تنظیمات و قسمت تغییر ایمیل».

Every isolated server runs with `AYAR_EMAIL_VERIFY_OFF=1` so the suites that
are about something else sign up in one step; this one clears it and runs the
production rule. Codes are read the way a test server allows — the admin
console reads a code whose mail could not go (there is no mail key here).

    python3 scripts/test-ayar-email-verify.py            # HTTP + browser
    python3 scripts/test-ayar-email-verify.py --no-browser
"""
import http.cookiejar
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from _test_server_harness import IsolatedServer, post_as  # noqa: E402

FAILS = []
VERIFY_ON = {"AYAR_EMAIL_VERIFY_OFF": "", "AYAR_HISTORY_OFF": "1"}
PASSWORD = "ShopPass2026!"


def check(name, cond, detail=""):
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:400]) if (detail and not cond) else ""), flush=True)
    if not cond:
        FAILS.append(name)
    return bool(cond)


def jar():
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def get_as(opener, base, path):
    with opener.open(base + path) as r:
        return json.loads(r.read())


def code_for(srv, ticket):
    for row in srv.get("/api/gold/state")["state"]["admin"]["resets"]:
        if row["ticket"] == ticket:
            return row["code"] or ""
    return ""


def other(code):
    return "000000" if code != "000000" else "111111"


def session(opener, base):
    return (post_as(opener, base, "/api/gold/auth/me", {}) or {}).get("session") or {}


def admin_user(srv, username, email, phone):
    j = srv.post("/api/gold/admin/user/create", {
        "username": username, "password": PASSWORD, "email": email, "phone": phone})
    assert j.get("ok"), j
    return j["id"]


def login(base, ident):
    op = jar()
    j = post_as(op, base, "/api/gold/auth/login", {"username": ident, "password": PASSWORD})
    assert j.get("ok"), j
    return op


# ── the HTTP contract ───────────────────────────────────────────────────────


def http_suite():
    print("\n== signup takes a code ==")
    with IsolatedServer(extra_env=VERIFY_ON) as srv:
        srv.login()
        base = srv.base_url
        a = jar()
        form = {"email": "Zargar.New@Example.com", "phone": "09121112233", "password": PASSWORD}

        j = post_as(a, base, "/api/gold/auth/signup", form)
        check("signup without a code is refused", not j.get("ok") and "کد" in (j.get("error") or ""), j)
        users = srv.get("/api/gold/state")["state"]["admin"]["users"]
        check("… and no account exists", not any((u.get("email") or "").lower() == "zargar.new@example.com"
                                                 for u in users))

        j = post_as(a, base, "/api/gold/auth/signup-code", dict(form, password="short"))
        check("a form that could never be an account gets no code", not j.get("ok"), j)
        check("… and nothing was minted", not srv.get("/api/gold/state")["state"]["admin"]["resets"])

        j = post_as(a, base, "/api/gold/auth/signup-code", form)
        c = j.get("code") or {}
        check("the code is on its way", j.get("ok") and c.get("ticket") and c.get("issued"), j)
        check("the screen is told the address IN FULL (that is how a typo is caught)",
              (c.get("dest") or "").lower() == "zargar.new@example.com", c)
        check("with the server's own deadlines", c.get("expires_at", 0) > c.get("resend_at", 0) > c.get("server_now", 0), c)
        again = (post_as(a, base, "/api/gold/auth/signup-code", form) or {}).get("code") or {}
        check("asking again inside two minutes hands back the SAME ticket",
              again.get("ticket") == c.get("ticket") and again.get("issued") is False, again)
        code = code_for(srv, c["ticket"])
        check("the admin console can read it (no mail key on a test server)", len(code) == 6, code)

        j = post_as(a, base, "/api/gold/auth/signup", dict(form, ticket=c["ticket"], code=other(code)))
        check("a wrong code builds nothing", not j.get("ok"), j)
        j = post_as(a, base, "/api/gold/auth/signup",
                    dict(form, email="someone.else@example.com", ticket=c["ticket"], code=code))
        check("the code builds only for the address it went to",
              not j.get("ok") and "ایمیل دیگری" in (j.get("error") or ""), j)
        j = post_as(a, base, "/api/gold/auth/signup", dict(form, ticket=c["ticket"], code=code))
        check("the right code builds the account and signs in", j.get("ok") and j.get("plan") == "demo", j)
        s = session(a, base)
        check("born verified — the card never meets it", s.get("owner") and s.get("verify_email") is False, s)

        b = jar()
        j = post_as(b, base, "/api/gold/auth/signup",
                    {"email": "second@example.com", "phone": "09125556677", "password": PASSWORD,
                     "ticket": c["ticket"], "code": code})
        check("a spent code cannot build a second account", not j.get("ok"), j)
        j = post_as(b, base, "/api/gold/auth/signup-code", form)
        check("the address is taken now: same sentence as always",
              not j.get("ok") and "نمی‌شود با این مشخصات" in (j.get("error") or ""), j)

        print("\n== an account that has never proven its address ==")
        uid = admin_user(srv, "olduser", "old@shop.ir", "09129998877")
        o = login(base, "old@shop.ir")
        s = session(o, base)
        check("is asked to verify", s.get("verify_email") is True, s)
        st = get_as(o, base, "/api/gold/state")["state"]["session"]
        check("the state the app boots from says so too", st.get("verify_email") is True, st)

        j = post_as(o, base, "/api/gold/auth/verify-code", {})
        vt = ((j.get("code") or {}).get("ticket")) or ""
        check("«ارسال کد» sends to the address already on the account", j.get("ok") and vt, j)
        vcode = code_for(srv, vt)
        j = post_as(o, base, "/api/gold/auth/verify-email", {"ticket": vt, "code": other(vcode)})
        check("a wrong code does not verify", not j.get("ok"), j)
        check("… and the card stays", session(o, base).get("verify_email") is True)
        j = post_as(o, base, "/api/gold/auth/verify-email", {"ticket": vt, "code": vcode})
        check("the right code verifies", j.get("ok") and j["session"].get("verify_email") is False
              and j["state"]["session"].get("verify_email") is False, j)
        j = post_as(o, base, "/api/gold/auth/verify-email", {"ticket": vt, "code": vcode})
        check("a spent code is refused", not j.get("ok"), j)

        j = srv.post("/api/gold/admin/user/update", {"id": uid, "email": "old2@shop.ir"})
        check("(the admin changes the address)", j.get("ok"), j)
        check("a proof belongs to an ADDRESS: the new one is unproven",
              session(o, base).get("verify_email") is True)

        j = post_as(o, base, "/api/gold/auth/code",
                    {"purpose": "email", "email": "old3@shop.ir", "current": PASSWORD})
        et = ((j.get("code") or {}).get("ticket")) or ""
        j = post_as(o, base, "/api/gold/auth/email", {"email": "old3@shop.ir", "current": PASSWORD,
                                                     "ticket": et, "code": code_for(srv, et)})
        check("settings' «تغییر ایمیل» proves the new address too",
              j.get("ok") and j["session"].get("verify_email") is False, j)

        print("\n== proof that already existed ==")
        admin_user(srv, "recovered", "rec@shop.ir", "09123334455")
        f = jar()
        check("(before recovery it is unproven)", session(login(base, "rec@shop.ir"), base).get("verify_email") is True)
        j = post_as(f, base, "/api/gold/auth/forgot", {"ident": "rec@shop.ir", "channel": "email"})
        rt = j.get("ticket")
        j = post_as(f, base, "/api/gold/auth/reset",
                    {"ticket": rt, "code": code_for(srv, rt), "password": PASSWORD})
        check("recovery by an emailed code signs in", j.get("ok"), j)
        check("… and counts as proof of the address", session(f, base).get("verify_email") is False)

        print("\n== who the card is never for ==")
        admin_user(srv, "nomail", "", "09127776655")
        n = login(base, "09127776655")
        s = session(n, base)
        check("an account with no email: the contact gate owns it, not this card",
              s.get("verify_email") is False and s["plan"].get("lock_reason") == "contact", s)
        j = srv.post("/api/gold/auth/verify-code", {})
        check("the admin's session has no card and no door", not j.get("ok"), j)
        srv.post("/api/gold/admin/view", {"id": uid})
        j = srv.post("/api/gold/auth/verify-code", {})
        check("nor does the admin standing inside a shop", not j.get("ok"), j)
        st = srv.get("/api/gold/state")["state"]["session"]
        check("… whose session carries no card", not st.get("verify_email"), st)
        srv.post("/api/gold/admin/view", {"id": 0})

    print("\n== every other suite's server ==")
    with IsolatedServer(extra_env={"AYAR_HISTORY_OFF": "1"}) as srv:
        srv.login()
        a = jar()
        j = post_as(a, srv.base_url, "/api/gold/auth/signup",
                    {"email": "plain@example.com", "phone": "09121110000", "password": PASSWORD})
        check("with AYAR_EMAIL_VERIFY_OFF signup is one step", j.get("ok"), j)
        check("and nobody gets the card", session(a, srv.base_url).get("verify_email") is False)


def module_suite():
    """In a subprocess on a throwaway base: importing gold_shop here would open
    the LIVE ledger ([[gold-admin-door]]) and could mail somebody."""
    print("\n== the module ==")
    tmp = tempfile.mkdtemp(prefix="ayar-verify-mod-")
    prog = r'''
import json, os, sys
sys.path.insert(0, "/opt/mohsen-app")
import gold_shop as g
out = {}
os.environ["AYAR_EMAIL_VERIFY_OFF"] = "1"
os.environ.pop("AYAR_LANE", None)
out["off_isolated"] = g.email_verify_off()
os.environ["AYAR_LANE"] = "stable"
out["off_in_lane"] = g.email_verify_off()
out["subj_signup"] = g._otp_email_bodies("123456", "signup")[0]
out["subj_verify"] = g._otp_email_bodies("123456", "verify")[0]
seen = []
g.send_otp_email = lambda dest, code, ticket="", purpose="reset": seen.append(purpose) or True
g.deliver_otp(None, "signup", "a@b.co", "1", "t")
g.deliver_otp(None, "acct:verify", "a@b.co", "1", "t")
out["purposes"] = seen
print(json.dumps(out, ensure_ascii=False))
'''
    try:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "MOHSEN_BASE_DIR": tmp,
               "RESEND_API_KEY": "", "SESSION_SECRET": "x" * 32}
        (pathlib.Path(tmp) / "data").mkdir(parents=True, exist_ok=True)
        r = subprocess.run([sys.executable, "-c", prog], env=env, capture_output=True,
                           text=True, timeout=60, cwd=tmp)
        out = json.loads((r.stdout or "{}").strip().splitlines()[-1] if r.stdout.strip() else "{}")
        check("the test switch works on an isolated server", out.get("off_isolated") is True, r.stderr[-400:])
        check("a release lane can never honour it", out.get("off_in_lane") is False, out)
        check("the signup mail says what it is for", "ثبت‌نام" in (out.get("subj_signup") or ""), out)
        check("the verify mail says what it is for", "تأیید ایمیل" in (out.get("subj_verify") or ""), out)
        check("each code goes out with its own mail", out.get("purposes") == ["signup", "verify"], out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── on a real screen ────────────────────────────────────────────────────────


def wait(tab, expr, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if tab.eval_js(expr):
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def browser_suite():
    from _cdp_driver import HeadlessChromium
    print("\n== on a real screen ==")
    profile = tempfile.mkdtemp(prefix="ayar-verify-br-")
    try:
        with IsolatedServer(extra_env=VERIFY_ON) as srv, \
                HeadlessChromium(profile_dir=profile) as browser:
            srv.login()
            base = srv.base_url
            tab = browser.new_tab()
            tab.enable_all()
            tab.send("Emulation.setDeviceMetricsOverride",
                     {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})

            # ── signup through the real form ────────────────────────────────
            tab.navigate(base + "/apps/gold/login")
            wait(tab, "!!document.getElementById('form-up')")
            tab.eval_js("""(()=>{document.querySelector('#seg [data-tab="up"]').click();
              $('u_phone').value='09121212121'; $('u_email').value='screen.shop@example.com';
              $('u_pass').value=%s; $('u_pass2').value=%s;
              $('form-up').requestSubmit(); return 1;})()""" % (json.dumps(PASSWORD), json.dumps(PASSWORD)))
            ok = wait(tab, "document.getElementById('pane-cd').classList.contains('on') && !!(window.CD&&CD.ticket)")
            check("«ساختن حساب» leads to the six boxes", ok)
            check("the address is written out in full above them",
                  "screen.shop@example.com" in (tab.eval_js("$('sentto').textContent") or ""))
            check("recovery's «رمز تازه» fields are not shown for a signup",
                  tab.eval_js("getComputedStyle($('cd-pw')).display") == "none")
            check("«ساخت حساب» stays lit on the control",
                  tab.eval_js("document.querySelector('#seg [data-tab=\"up\"]').classList.contains('on')") is True)
            ticket = tab.eval_js("CD.ticket")
            tab.eval_js("otpFill(%s, 0)" % json.dumps(code_for(srv, ticket)))
            ok = wait(tab, "location.pathname.indexOf('/apps/gold') === 0 && !!(window.S&&S.data)", 15)
            check("six digits build the account and open the app", ok)
            time.sleep(0.8)
            check("a verified signup never sees the card", not tab.eval_js("!!document.getElementById('vf-card')"))

            # ── an account made before verification existed ─────────────────
            admin_user(srv, "oldshop", "Old.Shop@Example.com", "09120001122")
            admin_user(srv, "typo", "typo@exmaple.com", "09120003344")

            def enter_as(ident):
                tab.eval_js("fetch('/api/gold/auth/logout',{method:'POST',headers:goldHeaders(),body:'{}'})"
                            ".then(()=>1)", await_promise=True)
                tab.navigate(base + "/apps/gold/login")
                wait(tab, "!!document.getElementById('form-in')")
                tab.eval_js("fetch('/api/gold/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},"
                            "body:JSON.stringify({username:%s,password:%s})}).then(r=>r.json())"
                            % (json.dumps(ident), json.dumps(PASSWORD)), await_promise=True)
                tab.navigate(base + "/apps/gold/?app=1")
                return wait(tab, "!!document.getElementById('vf-card') && document.getElementById('sheet').classList.contains('shown')", 15)

            check("an unverified shop gets the card as the app opens", enter_as("old.shop@example.com"))
            check("it shows the whole address",
                  (tab.eval_js("document.querySelector('.vf-mail b').textContent") or "").lower()
                  == "old.shop@example.com")
            check("it is a locked card", tab.eval_js("document.getElementById('sheet').classList.contains('locked')") is True)
            check("with no ✕ to press",
                  tab.eval_js("(()=>{var x=document.querySelector('#sheet .grip .x');"
                              "return !x || getComputedStyle(x).display==='none';})()") is True)
            tab.eval_js("closeSheet()")
            tab.eval_js("document.querySelector('#sheet .bd').click()")
            tab.eval_js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))")
            time.sleep(0.7)
            check("✕, the scrim and Escape all leave it standing",
                  tab.eval_js("!!document.getElementById('vf-card') && sheetIsUp()") is True)
            check("nothing else opened over it (no اعلام, no pro card)",
                  tab.eval_js("document.querySelectorAll('#sheetbody .sh-h').length") == 1)

            tab.eval_js("document.querySelector('[data-act=\"verify-change\"]').click()")
            ok = wait(tab, "!!document.getElementById('ae_email') && !document.getElementById('vf-card')")
            check("«ایمیلم اشتباه است» goes straight to settings' «تغییر ایمیل»", ok)
            check("… which can be closed", tab.eval_js("document.getElementById('sheet').classList.contains('locked')") is False)
            tab.eval_js("closeSheet()")
            ok = wait(tab, "!!document.getElementById('vf-card') && sheetIsUp()", 4)
            check("closing it without a code brings the card straight back", ok)

            tab.eval_js("document.getElementById('acc-go').click()")
            ok = wait(tab, "!!document.getElementById('acc-code-in') && !!ACC.ticket")
            check("«ارسال کد» opens the code box with its clocks",
                  ok and tab.eval_js("!!document.getElementById('acc-timers').textContent"))
            vcode = code_for(srv, tab.eval_js("ACC.ticket"))
            tab.eval_js("document.getElementById('acc-code-in').value=%s" % json.dumps(other(vcode)))
            tab.eval_js("document.getElementById('acc-go').click()")
            time.sleep(1.0)
            check("a wrong code keeps the card", tab.eval_js("!!document.getElementById('vf-card')") is True)
            tab.eval_js("document.getElementById('acc-code-in').value=%s" % json.dumps(vcode))
            tab.eval_js("document.getElementById('acc-go').click()")
            ok = wait(tab, "!sheetIsUp() && S.data.session.verify_email === false", 8)
            check("the right code closes it", ok)
            time.sleep(1.0)
            check("… and it does not come back", not tab.eval_js("!!document.getElementById('vf-card')"))

            # ── a typo fixed from the card ──────────────────────────────────
            check("(a second unverified shop)", enter_as("typo@exmaple.com"))
            tab.eval_js("document.querySelector('[data-act=\"verify-change\"]').click()")
            wait(tab, "!!document.getElementById('ae_email')")
            tab.eval_js("$ae=document.getElementById('ae_email'); $ae.value='typo@example.com';"
                        "document.getElementById('ae_cur').value=%s;"
                        "document.getElementById('acc-go').click()" % json.dumps(PASSWORD))
            ok = wait(tab, "!!document.getElementById('acc-code-in') && !!ACC.ticket")
            check("the code goes to the corrected address", ok)
            tab.eval_js("document.getElementById('acc-code-in').value=%s"
                        % json.dumps(code_for(srv, tab.eval_js("ACC.ticket"))))
            tab.eval_js("document.getElementById('acc-go').click()")
            ok = wait(tab, "!sheetIsUp() && S.data.session.verify_email === false", 8)
            check("a code from «تغییر ایمیل» is enough — the card is done", ok)
            time.sleep(1.0)
            check("… for good", not tab.eval_js("!!document.getElementById('vf-card')"))
            check("with the corrected address on the account",
                  tab.eval_js("planOf(S.data).email") == "typo@example.com")
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def main():
    http_suite()
    module_suite()
    if "--no-browser" not in sys.argv:
        browser_suite()
    print()
    if FAILS:
        print("FAILED %d:" % len(FAILS))
        for f in FAILS:
            print("  -", f)
        sys.exit(1)
    print("AYAR_EMAIL_VERIFY_OK")


if __name__ == "__main__":
    main()
