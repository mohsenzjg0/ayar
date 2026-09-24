#!/usr/bin/env python3
"""The console must be reachable ON the shop's own domain — and only by Mohsen.

Mohsen: «تمام سیستم عیار با همه‌ی ویژگی‌ها باید روی همین دامنه‌ای که تازه
خریدم بالا بیاد و ربطی به بقیه‌ی سیستم و دامنه‌ها نداشته باشه».

Everything else already was. The console was the exception: it recognised the
admin by the SYSTEM's session cookie, which is bound to the main domain and
cannot exist on `ayardevelop.com` — and must not, because the whole point of
that domain is that nothing of the main system is reachable there. So the
module now recognises an admin of its own: an ordinary gold account whose
username is named in `GOLD_ADMINS`, in the environment.

Naming an admin in the environment opens one hole if you are not careful, and
it is the reason for the second half of this file: signup is open to the
internet, so an admin name that does NOT yet have an account is an invitation
to whoever registers it first.

  • an admin account gets the console, with the same identity the system
    session grants — same owner, same «احاطهٔ کامل», no more and no less;
  • an ordinary account gets none of it, and the admin routes answer 404
    rather than 403, because a 403 confirms the route exists;
  • an admin username cannot be claimed by public signup;
  • and none of this changes what the system session does on the main domain.

Run: python3 scripts/test-gold-admin-door.py
"""
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _test_server_harness import IsolatedServer   # noqa: E402

SHOP_HOST = "ayardevelop.com"
ADMIN_USER = "goldboss"
BAD = []


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def call(base, path, body=None, cookie=None, host=SHOP_HOST):
    """One request as the shop's own domain sees it, cookie jar by hand.

    A POST under /api/gold/ has to echo the `gold_csrf` cookie back in a
    header. Doing that here matters for what this file tests: without it the
    module answers 403 to everything, and a 403 would let a route that leaks
    its own existence pass the «۴۰۴, not ۴۰۳» check for the wrong reason.
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method="POST"
                                 if body is not None else "GET")
    req.add_header("Host", host)
    req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
        for part in cookie.split(";"):
            name, _, val = part.strip().partition("=")
            if name == "gold_csrf" and val:
                req.add_header("X-CSRF-Token", val)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def session_cookie(headers):
    """Both cookies the door hands out: the session AND its CSRF partner."""
    jar = []
    for key, val in headers.items():
        if key.lower() != "set-cookie":
            continue
        if val.startswith("gold_session=") or val.startswith("gold_csrf="):
            jar.append(val.split(";")[0])
    return "; ".join(jar) or None


def provision(srv, username):
    """Create the admin account the way the operator does — not over HTTP.

    The guard under test makes this impossible any other way, so the test has
    to use the same back door.

    It runs as a SUBPROCESS carrying the harness's own `MOHSEN_BASE_DIR`, and
    that is not fussiness. Calling `gold_shop.provision_admin()` inline looks
    identical and is not: this process never had that variable set, so the
    module opened `data/gold-shop.sqlite` under the repo — the LIVE ledger,
    with six real shopkeepers in it — and wrote the test's admin account
    straight into it. The harness's own production guard could not help,
    because it guards the server it spawns, not its caller. Anything that
    touches the module directly has to inherit the same environment the server
    got, or it is not talking to the same database.
    """
    env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir))
    out = subprocess.run(
        [sys.executable, "-c",
         "import gold_shop,sys; gold_shop.provision_admin(sys.argv[1],"
         "'hunter22222')", username],
        cwd="/opt/mohsen-app", env=env, capture_output=True, text=True)
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[-400:])
    return True


def enrol(base, username):
    st, hdr, body = call(base, "/api/gold/auth/signup", {
        "username": username, "password": "hunter22222",
        "email": "%s@test.example" % username, "phone": "0912000%04d"
        % (abs(hash(username)) % 10000), "display": username})
    return json.loads(body.decode()), session_cookie(hdr)


def main():
    os.environ.pop("MOHSEN_BASE_DIR", None)
    with IsolatedServer(extra_env={"GOLD_ADMINS": ADMIN_USER}) as srv:
        base = srv.base_url

        print("\n── کنسول مدیریت روی دامنهٔ خودِ عیار ────────────────────")

        # The admin's account cannot come through the front door — signup
        # refuses the name, which is what stops a stranger taking it. It is
        # provisioned on the server, then logs in like anybody else.
        made = provision(srv, ADMIN_USER)
        check("حساب مدیر از سمت سرور ساخته می‌شود", made, made)
        st, hdr, body = call(base, "/api/gold/auth/login",
                             {"username": ADMIN_USER, "password": "hunter22222"})
        admin_cookie = session_cookie(hdr)
        check("مدیر از همین دامنه وارد می‌شود",
              json.loads(body.decode()).get("ok") is True and admin_cookie,
              body[:120])

        st, _, body = call(base, "/api/gold/state", cookie=admin_cookie)
        state = json.loads(body.decode()).get("state", {})
        sess = state.get("session", {})
        check("همان نشستِ مدیر را می‌گیرد",
              sess.get("admin") is True and sess.get("owner") == 0, sess)
        check("فهرست کاربران برایش می‌آید",
              isinstance(state.get("admin", {}).get("users"), list),
              list(state.get("admin", {}).keys()))

        got2, user_cookie = enrol(base, "shopkeeper")
        check("یک طلافروش عادی هم ساخته می‌شود", got2.get("ok") is True, got2)

        st, _, body = call(base, "/api/gold/state", cookie=user_cookie)
        sess2 = json.loads(body.decode()).get("state", {}).get("session", {})
        check("طلافروش عادی مدیر نیست", sess2.get("admin") is False, sess2)

        # 404, not 403: a 403 is a confirmation that the route is there.
        st, _, _ = call(base, "/api/gold/admin/user/active",
                        {"id": 1, "active": True}, cookie=user_cookie)
        check("مسیرهای مدیریتی برای او اصلاً وجود ندارند (۴۰۴)", st == 404, st)

        print("\n── نام مدیر را نمی‌شود از بیرون برداشت ──────────────────")

        # The real trap: an admin named in the environment who has no account
        # yet. Whoever registers the name first would inherit the console.
        with IsolatedServer(extra_env={"GOLD_ADMINS": "unclaimed"}) as srv2:
            got3, _ = enrol(srv2.base_url, "unclaimed")
            check("ثبت‌نام با نام مدیرِ هنوز‌ساخته‌نشده رد می‌شود",
                  got3.get("ok") is False, got3)
            # Asserted against the answer an ORDINARY collision gets, not
            # against a sentence copied into this file. The property is that
            # the two are indistinguishable; pinning the wording made the test
            # fail the day the module made every collision say one thing.
            enrol(srv2.base_url, "hamsayeh")
            dup, _ = enrol(srv2.base_url, "hamsayeh")
            check("و دلیلش لو نمی‌دهد که این نام خاص است",
                  got3.get("error") and got3.get("error") == dup.get("error"),
                  (got3.get("error"), dup.get("error")))

        print("\n── بدون GOLD_ADMINS هیچ‌کس مدیر نیست ───────────────────")

        with IsolatedServer() as srv3:
            got4, c4 = enrol(srv3.base_url, ADMIN_USER)
            st, _, body = call(srv3.base_url, "/api/gold/state", cookie=c4)
            sess4 = json.loads(body.decode()).get("state", {}).get("session", {})
            check("همان نام کاربری، بدون متغیر محیطی، مدیر نیست",
                  sess4.get("admin") is False, sess4)

    print()
    if BAD:
        print("  %d شکست: %s\n" % (len(BAD), " • ".join(BAD)))
        return 1
    print("  همه درست\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
