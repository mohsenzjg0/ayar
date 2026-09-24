#!/usr/bin/env python3
"""Manager role: narrow account controls, isolated HTTP and browser checks.

Run: python3 scripts/test-gold-manager-door.py
"""
import http.cookiejar
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import (                # noqa: E402
    IsolatedServer, gold_csrf, post_as)

MANAGER = "testmanager"
ADMIN = "testadmin"
USER = "shopkeeper"
# Only a name listed in GOLD_ADMINS may sign in by USERNAME; everybody else
# signs in with the address on their account. `seed_reset` puts one on each of
# these rows, and this is the spelling it uses.
MANAGER_LOGIN = MANAGER + "@test.example"
USER_LOGIN = USER + "@test.example"
# «اطلاعات تماس» below rewrites the manager's address, so every sign-in AFTER
# that point has to use the new one — the old address stops resolving the
# moment it is replaced.
MANAGER_CONTACT_EMAIL = "manager@test.example"
PASSWORD = "hunter22222"
NEW_PASSWORD = "newpass9988"
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def provision(srv, username):
    """Use only the harness temp directory; never import the live DB inline."""
    env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir))
    subprocess.run(
        [sys.executable, "-c",
         "import gold_shop,sys; gold_shop.provision_admin(sys.argv[1],"
         "sys.argv[2])", username, PASSWORD],
        cwd="/opt/mohsen-app", env=env, check=True,
        capture_output=True, text=True)


def seed_reset(srv, username, suffix):
    """Create a live OTP in the isolated gold DB for payload-filter checks.

    Recovery is asked for by ADDRESS, never by username — `request_reset`
    refuses anything that is not an email or a mobile number, and has since
    long before this test noticed. Seeding it with the username raised
    «فقط شمارهٔ موبایل یا ایمیل …» inside the subprocess and took the whole
    suite down before its first assertion.
    """
    env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir))
    code = (
        "import gold_shop,sys; c=gold_shop.db(); "
        "c.execute('UPDATE gs_user SET email=?,phone=? WHERE username=?',"
        "(sys.argv[2],sys.argv[3],sys.argv[1])); c.commit(); "
        "gold_shop.request_reset({'ident':sys.argv[2]})")
    subprocess.run(
        [sys.executable, "-c", code, username,
         "%s@test.example" % username, "0912%07d" % suffix],
        cwd="/opt/mohsen-app", env=env, check=True,
        capture_output=True, text=True)


def opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def login(op, base, username, password=PASSWORD):
    return post_as(op, base, "/api/gold/auth/login",
                   {"username": username, "password": password})


def get(op, base, path):
    with op.open(base + path) as r:
        return json.loads(r.read())


def post_status(op, base, path, body):
    token = gold_csrf(op, base)
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "X-CSRF-Token": token})
    try:
        with op.open(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def main():
    os.environ.pop("MOHSEN_BASE_DIR", None)
    # «اطلاعات تماس» below REPLACES the manager's address straight through the
    # contact door. With `account_security` on that needs a code from the new
    # address — pinned in test-gold-shop.py and the support/rewind browser
    # suite; this suite is about what a manager may do, so it holds that one
    # update off.
    env = {"GOLD_ADMINS": ADMIN, "GOLD_MANAGERS": MANAGER,
           "AYAR_PREVIEW_HOLD": "account_security"}
    with IsolatedServer(extra_env=env) as srv, HeadlessChromium() as browser:
        for username in (ADMIN, MANAGER, USER):
            provision(srv, username)
        for username, suffix in ((ADMIN, 101), (MANAGER, 102), (USER, 103)):
            seed_reset(srv, username, suffix)

        print("\n── اختیارهای سمت سرور ─────────────────────────────────────")
        mgr = opener()
        check("مدیر محدود وارد می‌شود",
              login(mgr, srv.base_url, MANAGER_LOGIN).get("ok"),
              login(opener(), srv.base_url, MANAGER_LOGIN))
        status, answer = post_status(
            mgr, srv.base_url, "/api/gold/auth/contact",
            {"email": MANAGER_CONTACT_EMAIL, "phone": "09120000001"})
        check("اطلاعات تماس manager برای ورود کامل ثبت می‌شود",
              status == 200 and answer.get("ok"), (status, answer))
        state = get(mgr, srv.base_url, "/api/gold/state")["state"]
        session = state["session"]
        check("نشست manager دارد و admin نیست",
              session.get("manage") is True and session.get("admin") is False,
              session)
        rows = state["manage"]["users"]
        names = [row["username"] for row in rows]
        check("کاربر عادی دیده می‌شود", USER in names, names)
        check("مدیر اصلی و خودِ manager دیده نمی‌شوند",
              ADMIN not in names and MANAGER not in names, names)
        check("یادداشت خصوصی در payload نیست",
              all("note" not in row for row in rows))
        reset_names = [row["username"] for row in state["manage"]["resets"]]
        check("کد بازیابی مدیر اصلی و manager افشا نمی‌شود",
              reset_names == [USER], reset_names)
        uid = next(row["id"] for row in rows if row["username"] == USER)

        status, answer = post_status(
            mgr, srv.base_url, "/api/gold/manage/user/active",
            {"id": uid, "active": False})
        check("می‌تواند دسترسی را ببندد", status == 200 and answer.get("ok"),
              (status, answer))
        refreshed = get(mgr, srv.base_url, "/api/gold/state")["state"]
        row = next(x for x in refreshed["manage"]["users"] if x["id"] == uid)
        check("بسته‌شدن در state ثبت شده", not row["active"], row)

        status, answer = post_status(
            mgr, srv.base_url, "/api/gold/manage/user/password",
            {"id": uid, "password": NEW_PASSWORD})
        check("می‌تواند رمز تازه بگذارد", status == 200 and answer.get("ok"),
              (status, answer))
        post_status(mgr, srv.base_url, "/api/gold/manage/user/active",
                    {"id": uid, "active": True})
        ordinary = opener()
        check("رمز تازه واقعاً کار می‌کند",
              login(ordinary, srv.base_url, USER_LOGIN, NEW_PASSWORD).get("ok"))

        forbidden = (
            "admin/view", "admin/user/delete", "admin/user/create",
            "admin/user/plan", "admin/user/wipe", "admin/signup-days",
            "manage/user/delete", "manage/user/create", "manage/user/plan",
            "manage/user/wipe", "manage/signup-days")
        for path in forbidden:
            status, _ = post_status(mgr, srv.base_url, "/api/gold/" + path,
                                    {"id": uid})
            check("مسیر ممنوع %s وجود ندارد" % path, status == 404, status)

        status, _ = post_status(ordinary, srv.base_url,
                                "/api/gold/manage/user/active",
                                {"id": uid, "active": False})
        check("کاربر عادی مسیر manager را نمی‌بیند", status == 404, status)

        print("\n── رابط manager در مرورگر واقعی ───────────────────────────")
        tab = browser.new_tab()
        tab.set_viewport(393, 852)
        tab.navigate(srv.base_url + "/apps/gold/login")
        result = tab.eval_js(
            "fetch('/api/gold/auth/login',{method:'POST',credentials:'same-origin',"
            "headers:{'Content-Type':'application/json'},body:JSON.stringify("
            "{username:%s,password:%s})}).then(function(r){return r.json()})"
            % (json.dumps(MANAGER_CONTACT_EMAIL), json.dumps(PASSWORD)), await_promise=True)
        check("ورود مرورگر موفق است", result.get("ok") is True, result)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.4)

        check("تب عیار AI در ناوبری هست",
              tab.eval_js("!!document.querySelector('[data-v=ai]')"))
        tab.eval_js("S.view='ai';render()")
        tab.drain_events(2.2)
        # «عیار AI» is no longer a placeholder for anyone with a live account:
        # a manager holds their own ordinary ledger, so they get the real
        # screen — the same one every other active shopkeeper gets.
        check("صفحهٔ عیار AI برای مدیرِ میانی هم واقعی است",
              tab.eval_js("document.querySelectorAll('.ai-find').length > 0"
                          " || !!document.querySelector('.ai-ask')"))
        check("و کارت «در حال ساخت» دیگر نیست",
              "در حال ساخت" not in tab.eval_js(
                  "document.getElementById('app').textContent"))

        tab.eval_js("settingsSheet()")
        tab.drain_events(0.8)
        sheet = tab.eval_js("document.getElementById('sheetbody').textContent")
        check("کارت مدیریت کاربران در تنظیمات هست", "مدیریت کاربران" in sheet)
        check("ابزارهای مدیر اصلی در کارت manager نیست",
              all(word not in sheet for word in
                  ("ساختن حساب تازه", "مدت نسخهٔ دمو", "پاک کردن دفتر")), sheet)
        tab.eval_js("document.querySelector('[data-act=manage-open]').click()")
        tab.drain_events(0.5)
        check("ردیف کاربر با action محدود ساخته می‌شود",
              tab.eval_js("!!document.querySelector('[data-act=manage-user]')"))
        tab.eval_js("document.querySelector('[data-act=manage-user]').click()")
        tab.drain_events(0.5)
        actions = tab.eval_js(
            "JSON.stringify([].map.call(document.querySelectorAll("
            "'#sheetbody [data-act]'),function(x){return x.getAttribute('data-act')}))")
        check("فقط تغییر رمز و دسترسی ارائه می‌شود",
              "save-manage-pass" in actions and "toggle-manage-user" in actions
              and "save-plan" not in actions and "del-user" not in actions
              and "view-user" not in actions, actions)

    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
