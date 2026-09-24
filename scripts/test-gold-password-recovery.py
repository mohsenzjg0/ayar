#!/usr/bin/env python3
"""«رمزم را فراموش کردم» — the whole recovery machine, end to end.

Four things were wrong with it and every one of them is pinned here:

  1. The ایمیل/پیامک control opened looking untouched. `CHAN` said «email»
     from the first line and the markup said `class="on"`, but the blue thumb
     is what the eye reads and it was only ever positioned by a click or a
     resize — so the screen said «nothing chosen» while the code had already
     chosen. State, paint and `aria-pressed` come from `setChannel()` now.

  2. Nothing checked the channel against what was TYPED. «ایمیل» plus a mobile
     number walked on to the six boxes and waited for a code that could never
     arrive. Now it is refused inline, and refused AGAIN on the server —
     because the client half is only ever UX.

  3. The countdown was the code's ten-minute life labelled «اعتبار کد», and
     the resend button quietly unlocked a minute in. Resend is exactly 120
     seconds now, it is its own piece of state, and the server owns it.

  4. The countdown was `left--` on a `setInterval`. A backgrounded PWA does
     not get those ticks, so the number froze in the user's pocket and
     resumed where it left off. Everything is absolute deadlines now, and
     seventy seconds asleep costs seventy seconds.

  5. SMS was offered by a screen that could not send one. The pill minted a
     code, claimed the two-minute wall and sent the person to wait for six
     digits that would never arrive — and burned the email path they could
     have used, because the wall is one per ACCOUNT, not one per channel. The
     channel is closed at the door now (`channel_live`), on the server as
     well as on the screen, and the machinery behind it is kept under test by
     opening the door on purpose — see `sms_open()`.

Delivery itself is pinned separately, in test-gold-otp-email.py: this suite
is about the state machine and runs with NO provider configured, which is
also the production case for SMS and for a misconfigured mail key.

Run: python3 scripts/test-gold-password-recovery.py
"""
import http.cookiejar
import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

# The Email branch has a REAL provider now (Resend). Part 1 runs the module
# in-process, so it would inherit a live key from the shell and mail a
# stranger at `zargar@shop.example`. Cleared before gold_shop is imported;
# the HTTP and browser parts are already safe, because IsolatedServer builds
# the child's environment from scratch and forwards no credential.
os.environ["RESEND_API_KEY"] = ""
# In-process fixtures sign up in one step, the same switch every isolated
# server gets (see _test_server_harness); verification itself is pinned by
# scripts/test-ayar-email-verify.py.
os.environ["AYAR_EMAIL_VERIFY_OFF"] = "1"

from _test_server_harness import IsolatedServer, post_as   # noqa: E402

PASS, FAIL = [], []

# A Persian username, because production has them and a Latin-only rule would
# lock those accounts out of their own recovery.
FA_USER = "زرگرنمونه"
FA_MAIL = "zargar@shop.example"
FA_PHONE = "09123456789"
PASSWORD = "first-password-1"


class sms_open(object):
    """Open the SMS door for one block, so the plumbing behind it stays tested.

    Disabling a feature by deleting its tests is how a seam rots: the day
    somebody writes `send_otp_sms` they need to know the channel resolution,
    the «no silent fallback» rule and the shared cooldown wall still work.
    Those live under this manager. What must hold with the door SHUT is
    tested outside it, and both halves are needed — one of them is the
    feature, the other is the promise that it comes back.
    """

    def __init__(self, g):
        self.g = g

    def __enter__(self):
        self.was = self.g._CHANNEL_LIVE
        self.g._CHANNEL_LIVE = ("email", "phone")
        return self.g

    def __exit__(self, *exc):
        self.g._CHANNEL_LIVE = self.was
        return False


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def rewind(db_path, seconds, otp=True):
    """Move every recovery deadline back, i.e. let `seconds` really pass.

    Cheaper and far more honest than a fake clock: the code under test keeps
    reading the real `time.time()`, and what changes is the stored state — the
    same thing that would have changed if the test had slept.

    `otp=False` ages only the COOLDOWN. The two clocks are separate in the
    product and they have to be separate here too, or a test that means «two
    minutes went by» silently expires a code that is supposed to have eight
    minutes left.
    """
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE gs_reset_gate SET resend_at=resend_at-?, "
                 "window_start=window_start-?, issued_at=issued_at-?",
                 (seconds, seconds, seconds))
    if otp:
        conn.execute("UPDATE gs_otp SET expires=expires-?, "
                     "resend_at=resend_at-?", (seconds, seconds))
    conn.commit()
    conn.close()


# ══════════════════════════════════════════════════════════════════════════
# Part 1 — the state machine, straight against the module
# ══════════════════════════════════════════════════════════════════════════
def test_module():
    print("\n── ماشین حالتِ بازیابی ────────────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-recover-")
    import gold_shop as g
    db_path = g._db_path()

    uid = g.signup({"username": FA_USER, "email": FA_MAIL,
                    "phone": FA_PHONE, "password": PASSWORD})
    check("حساب با نام کاربری فارسی ساخته می‌شود", bool(uid), uid)

    # ── what KIND of string is this ─────────────────────────────────────
    kinds = {
        FA_MAIL: "email", "a@b.co": "email",
        FA_PHONE: "phone", "۰۹۱۲۳۴۵۶۷۸۹": "phone",
        "+98 912 345 6789": "phone", "0912-345-6789": "phone",
        FA_USER: "", "karimi": "", "1.2.3": "",
        "user2026": "",
    }
    for value, want in kinds.items():
        check("«%s» = %s" % (value, want), g.ident_kind(value) == want,
              g.ident_kind(value))

    # ── the SMS door is shut, and shut at the door ──────────────────────
    check("«ایمیل» فرستنده دارد", g.channel_live("email"))
    check("«پیامک» فعلاً ندارد", not g.channel_live("phone"))
    before = len(g.reset_requests())
    for ident in (FA_PHONE, "09000000000", ""):
        try:
            g.request_reset({"ident": ident, "channel": "phone"})
            check("پیامک رد می‌شود («%s»)" % ident, False, "پذیرفته شد")
        except g.GoldError as e:
            check("پیامک رد می‌شود («%s»)" % ident,
                  str(e) == "ارسال پیامک موقتاً در دسترس نیست.", e)
    try:
        g.request_reset({"ident": FA_USER, "channel": "email"})
        check("نام کاربری در بازیابی رمز رد می‌شود", False, "پذیرفته شد")
    except g.GoldError as e:
        check("نام کاربری در بازیابی رمز رد می‌شود",
              str(e) == "فقط شمارهٔ موبایل یا ایمیل برای بازیابی رمز پذیرفته می‌شود.", e)
    check("و هیچ کدی ساخته نشد", len(g.reset_requests()) == before,
          g.reset_requests())
    # The refusal is decided from the channel string alone — it never reaches
    # the database, so it cannot be an oracle and cannot spend anybody's wall.
    check("و هیچ دروازه‌ای هم مصرف نشد",
          g.db().execute("SELECT COUNT(*) c FROM gs_reset_gate")
          .fetchone()["c"] == 0)
    # A closed channel is a fact about the SERVER; a mismatch is a fact about
    # the typed string. When both apply the closed door wins, because
    # «شمارهٔ موبایل خود را وارد کنید» is advice that leads nowhere.
    try:
        g.request_reset({"ident": FA_MAIL, "channel": "phone"})
        check("پیامک + ایمیل هم همان جواب را می‌گیرد، نه راهنمایی بیهوده",
              False, "پذیرفته شد")
    except g.GoldError as e:
        check("پیامک + ایمیل هم همان جواب را می‌گیرد، نه راهنمایی بیهوده",
              str(e) == "ارسال پیامک موقتاً در دسترس نیست.", e)

    # ── the channel has to agree with what was typed ────────────────────
    try:
        g.request_reset({"ident": FA_PHONE, "channel": "email"})
        check("ایمیل + شمارهٔ موبایل رد می‌شود", False, "پذیرفته شد")
    except g.GoldError as e:
        check("ایمیل + شمارهٔ موبایل رد می‌شود",
              "ایمیل خود را وارد کنید" in str(e), e)
    with sms_open(g):
        try:
            g.request_reset({"ident": FA_MAIL, "channel": "phone"})
            check("پیامک + ایمیل رد می‌شود", False, "پذیرفته شد")
        except g.GoldError as e:
            check("پیامک + ایمیل رد می‌شود",
                  "شمارهٔ موبایل خود را وارد کنید" in str(e), e)
    # …and a channel/identifier refusal must never be an account oracle: the
    # same sentence for a name nobody has.
    try:
        g.request_reset({"ident": "09000000000", "channel": "email"})
        check("همان رد، برای شماره‌ای که مال هیچ‌کس نیست", False)
    except g.GoldError as e:
        check("همان رد، برای شماره‌ای که مال هیچ‌کس نیست",
              "ایمیل خود را وارد کنید" in str(e), e)

    # ── email resolves, and the CHOSEN channel is used ──────────────────
    j = g.request_reset({"ident": FA_MAIL, "channel": "email"})
    check("ایمیل: درخواست ساخته می‌شود", j["issued"], j)
    live = g.reset_requests()
    check("چالش روی ایمیلِ همان حساب نشست",
          len(live) == 1 and live[0]["channel"] == "email"
          and live[0]["dest"] == FA_MAIL, live)
    email_ticket, email_code = j["ticket"], live[0]["code"]
    check("کد شش‌رقمی است", len(email_code) == 6 and email_code.isdigit(),
          email_code)

    # ── the deadline is absolute, ~120s ahead, and separate from the TTL ─
    check("مهلت ارسال دوباره دقیقاً ۱۲۰ ثانیه است",
          119 <= j["resend_in"] <= 120 and j["cooldown"] == 120, j)
    check("و به‌صورت لحظهٔ مطلق برمی‌گردد",
          abs((j["resend_at"] - j["server_now"]) - 120) < 1.5, j)
    check("اعتبار کد جداست و ۱۰ دقیقه است",
          598 <= j["expires_in"] <= 600, j)
    check("اعتبار کد و مهلت ارسال دوباره دو عدد جدا هستند",
          j["expires_at"] - j["resend_at"] > 400, j)

    # ── resend before the deadline: refused, and it resynchronises ───────
    again = g.request_reset({"ident": FA_MAIL, "channel": "email"})
    check("درخواست دوباره قبل از ۱۲۰ ثانیه، کد تازه نمی‌سازد",
          again["issued"] is False, again)
    check("و همان بلیت را برمی‌گرداند",
          again["ticket"] == email_ticket, again)
    check("و همان مهلت را می‌گوید تا صفحه هماهنگ شود",
          abs(again["resend_at"] - j["resend_at"]) < 0.01, again)
    check("و کد دومی ساخته نشده", len(g.reset_requests()) == 1)

    # ── another device, another identifier, same wall ───────────────────
    other = g.request_reset({"ident": FA_MAIL, "channel": "email"})
    check("دستگاه دوم با ایمیل هم پشت همان دیوار می‌ماند",
          other["issued"] is False
          and abs(other["resend_at"] - j["resend_at"]) < 0.01, other)
    with sms_open(g):
        other2 = g.request_reset({"ident": FA_PHONE, "channel": "phone"})
    check("و با شماره هم همین‌طور (دیوار مشترکِ حساب است، نه کانال)",
          other2["issued"] is False, other2)
    check("هنوز فقط یک کد زنده است", len(g.reset_requests()) == 1)

    # ── the cooldown runs out ───────────────────────────────────────────
    rewind(db_path, 121)
    with sms_open(g):
        ok = g.request_reset({"ident": FA_PHONE, "channel": "phone"})
    check("بعد از سپری‌شدن مهلت، کد تازه ساخته می‌شود", ok["issued"], ok)
    live = g.reset_requests()
    check("و این‌بار روی شمارهٔ همان حساب نشست",
          any(r["channel"] == "phone" and r["dest"] == FA_PHONE
              for r in live), live)
    # …and the code it minted is still readable by the admin, because SMS has
    # no provider to accept it and wipe the relay. That is the fallback the
    # shop actually runs on, and it is what makes «open the door» a one-line
    # change rather than a project.
    g.otp_delivery_settled(10.0)
    settled = g.reset_requests()
    check("و کدِ پیامکی در کنسول مدیر خوانده می‌شود",
          any(r["channel"] == "phone" and len(r["code"] or "") == 6
              and r["delivery"] == "skipped" for r in settled), settled)
    check("کد قبلی هنوز زنده است (ارسال دوباره، ابطال نیست)",
          any(r["ticket"] == email_ticket for r in live), live)

    # ── no silent channel fallback ──────────────────────────────────────
    noaddr = g.signup({"username": "nomail", "email": "n@shop.example",
                       "phone": "09120000009", "password": PASSWORD})
    conn = g.db()
    with g._DB_LOCK:
        conn.execute("UPDATE gs_user SET phone='' WHERE id=?", (noaddr,))
        conn.commit()
    before = len(g.reset_requests())
    with sms_open(g):
        silent = g.request_reset({"ident": "09120000009", "channel": "phone"})
    check("حسابِ بی‌شماره با «پیامک»، مخفیانه ایمیل نمی‌گیرد",
          len(g.reset_requests()) == before, g.reset_requests())
    check("ولی جوابش از یک درخواست موفق قابل تشخیص نیست",
          silent["issued"] is True and silent["dest"] == ""
          and 119 <= silent["resend_in"] <= 120, silent)

    # ── a name nobody has answers identically ───────────────────────────
    ghost = g.request_reset({"ident": "hichkas@nowhere.example",
                             "channel": "email"})
    check("حساب ناموجود همان شکل جواب را می‌گیرد",
          set(ghost) == set(j) and ghost["dest"] == ""
          and 119 <= ghost["resend_in"] <= 120, ghost)
    ghost2 = g.request_reset({"ident": "hichkas@nowhere.example",
                              "channel": "email"})
    check("و تکرارش هم مثل حساب واقعی رد می‌شود، با همان بلیت",
          ghost2["issued"] is False and ghost2["ticket"] == ghost["ticket"],
          ghost2)

    # ── the hourly cap behaves the same for both ────────────────────────
    for _ in range(4):
        rewind(db_path, 121, otp=False)
        g.request_reset({"ident": "hichkas@nowhere.example",
                         "channel": "email"})
    rewind(db_path, 121, otp=False)
    capped = g.request_reset({"ident": "hichkas@nowhere.example",
                              "channel": "email"})
    check("سقف ساعتی برای حساب ناموجود هم اعمال می‌شود",
          capped["issued"] is False and capped["resend_in"] > 120, capped)

    # ── verify, reset, and everything that must die with it ─────────────
    live = g.reset_requests()
    fresh = [r for r in live if r["channel"] == "phone"][0]
    tries_ticket = fresh["ticket"]
    for _ in range(g._OTP_MAX_TRIES):
        try:
            g.confirm_reset({"ticket": tries_ticket, "code": "000000",
                             "password": "brand-new-pass-9"})
        except g.GoldError:
            pass
    check("کد بعد از ۵ تلاش غلط می‌میرد",
          not any(r["ticket"] == tries_ticket for r in g.reset_requests()),
          g.reset_requests())

    check("و بلیت ایمیلِ قبلی هنوز کار می‌کند",
          any(r["ticket"] == email_ticket for r in g.reset_requests()))
    uid2, uname = g.confirm_reset({"ticket": email_ticket, "code": email_code,
                                   "password": "brand-new-pass-9"})
    check("با کد درست، رمز عوض می‌شود", uid2 == uid and uname == FA_USER,
          (uid2, uname))
    try:
        g.confirm_reset({"ticket": email_ticket, "code": email_code,
                         "password": "third-password-77"})
        check("همان بلیت بار دوم کار نمی‌کند", False, "دوباره پذیرفته شد")
    except g.GoldError as e:
        check("همان بلیت بار دوم کار نمی‌کند", True, e)
    check("هیچ چالش زنده‌ای برای این حساب نمی‌ماند",
          not [r for r in g.reset_requests() if r["uid"] == uid],
          g.reset_requests())
    try:
        g.login({"username": FA_MAIL, "password": PASSWORD})
        check("رمز قدیمی بعد از بازیابی نمی‌خورد", False, "هنوز کار می‌کند")
    except g.GoldError:
        check("رمز قدیمی بعد از بازیابی نمی‌خورد", True)
    check("رمز تازه کار می‌کند",
          g.login({"username": FA_MAIL, "password": "brand-new-pass-9"})[0]
          == uid)
    check("نشست‌های قدیمی با تغییر رمز باطل می‌شوند",
          g.user_row(uid)["token_ver"] > 0, g.user_row(uid)["token_ver"])

    # The person who just proved they hold the account is not made to wait.
    after = g.request_reset({"ident": FA_MAIL, "channel": "email"})
    check("بعد از بازیابی موفق، مهلت پاک می‌شود", after["issued"], after)

    # ── the password policy did not get weaker ──────────────────────────
    live = g.reset_requests()
    tkt, code = live[0]["ticket"], live[0]["code"]
    try:
        g.confirm_reset({"ticket": tkt, "code": code, "password": "short"})
        check("رمز کوتاه در بازیابی هم رد می‌شود", False, "پذیرفته شد")
    except g.GoldError as e:
        check("رمز کوتاه در بازیابی هم رد می‌شود", "۸ نویسه" in str(e), e)
    check("و چالش بعد از رمز نامعتبر هنوز زنده است",
          any(r["ticket"] == tkt for r in g.reset_requests()))


# ══════════════════════════════════════════════════════════════════════════
# Part 2 — the HTTP surface, and a second device
# ══════════════════════════════════════════════════════════════════════════
def test_http():
    print("\n── لایهٔ HTTP و دستگاه دوم ─────────────────────────────────────")
    with IsolatedServer() as srv:
        gold_db = str(srv.tmp_dir / "data" / "gold-shop.sqlite")

        j = srv.post("/api/gold/auth/signup",
                     {"username": FA_USER, "email": FA_MAIL,
                      "phone": FA_PHONE, "password": PASSWORD})
        check("ثبت‌نام هنوز کار می‌کند", j.get("ok"), j)
        srv.post("/api/gold/auth/logout", {})
        j = srv.post("/api/gold/auth/login",
                     {"username": FA_MAIL, "password": PASSWORD})
        check("ورود هنوز کار می‌کند", j.get("ok"), j)
        srv.post("/api/gold/auth/logout", {})

        # The server refuses the mismatch on its own — a client that never ran
        # the check, or ran it and was edited, gets the same answer.
        j = srv.post("/api/gold/auth/forgot",
                     {"ident": FA_PHONE, "channel": "email"})
        check("سرور مستقل از مرورگر، ایمیل+شماره را رد می‌کند",
              not j.get("ok") and "ایمیل خود را وارد کنید" in (j.get("error") or ""),
              j)
        check("و هیچ بلیتی نمی‌دهد", not j.get("ticket"), j)
        j = srv.post("/api/gold/auth/forgot",
                     {"ident": FA_USER, "channel": "email"})
        check("درخواست نام کاربری در بازیابی رد می‌شود",
              not j.get("ok") and "موبایل یا ایمیل" in (j.get("error") or ""), j)
        # A hand-written request is the whole point of this check: the pill is
        # disabled in the page, so the ONLY way to ask for an SMS code is to
        # post one yourself. It has to be refused by the server, and refused
        # without minting anything.
        for ident in (FA_MAIL, FA_PHONE):
            j = srv.post("/api/gold/auth/forgot",
                         {"ident": ident, "channel": "phone"})
            check("درخواست دستیِ پیامک رد می‌شود («%s»)" % ident,
                  not j.get("ok")
                  and j.get("error") == "ارسال پیامک موقتاً در دسترس نیست.", j)
            check("و بلیتی برنمی‌گرداند («%s»)" % ident,
                  not j.get("ticket") and not j.get("issued"), j)
        # Note what the NEXT check is now also proving: refused SMS
        # requests for this very account, and the email path still mints on
        # the first try. The wall is one per account — had the closed channel
        # reached the gate, this would come back `issued: false`.
        first = srv.post("/api/gold/auth/forgot",
                         {"ident": FA_MAIL, "channel": "email"})
        check("درخواست معتبر پذیرفته می‌شود و مهلت مطلق می‌دهد",
              first.get("ok") and first.get("issued")
              and 119 <= first["resend_in"] <= 120, first)

        # A SECOND device: its own cookie jar, its own CSRF, no shared state
        # of any kind with the first — exactly what «باز کردنش روی گوشی دیگر»
        # means.
        jar = http.cookiejar.CookieJar()
        phone = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))
        second = post_as(phone, srv.base_url, "/api/gold/auth/forgot",
                         {"ident": FA_MAIL, "channel": "email"})
        check("دستگاه دوم نمی‌تواند مهلت را دور بزند",
              second.get("ok") and second.get("issued") is False, second)
        check("و همان مهلت سرور را تحویل می‌گیرد",
              abs(second["resend_at"] - first["resend_at"]) < 0.01, second)

        # A reload is just another request with no memory. Same answer.
        reload_ = srv.post("/api/gold/auth/forgot",
                           {"ident": FA_MAIL, "channel": "email"})
        check("بارگذاری دوباره، شمارش سرور را از نو شروع نمی‌کند",
              reload_.get("issued") is False
              and abs(reload_["resend_at"] - first["resend_at"]) < 0.01,
              reload_)

        rewind(gold_db, 121)
        third = srv.post("/api/gold/auth/forgot",
                         {"ident": FA_MAIL, "channel": "email"})
        check("و بعد از مهلت، درخواست تازه پذیرفته می‌شود",
              third.get("issued") is True, third)

        # Finish the flow over HTTP: the admin console is where the code is
        # read from while there is no sender.
        srv.login()
        admin = srv.get("/api/gold/state")["state"].get("admin") or {}
        rows = admin.get("resets") or []
        check("کنسول مدیر کد زنده را نشان می‌دهد", len(rows) >= 1, rows)
        code = rows[0]["code"]
        ticket = rows[0]["ticket"]
        srv.post("/api/gold/auth/logout", {})
        j = srv.post("/api/gold/auth/reset",
                     {"ticket": ticket, "code": code,
                      "password": "http-new-pass-1"})
        check("بازیابی روی HTTP کامل می‌شود", j.get("ok"), j)
        j = srv.post("/api/gold/auth/reset",
                     {"ticket": ticket, "code": code,
                      "password": "http-new-pass-2"})
        check("و همان بلیت دوباره مصرف نمی‌شود", not j.get("ok"), j)
        srv.post("/api/gold/auth/logout", {})
        j = srv.post("/api/gold/auth/login",
                     {"username": FA_MAIL, "password": "http-new-pass-1"})
        check("با رمز تازه وارد می‌شود", j.get("ok"), j)


# ══════════════════════════════════════════════════════════════════════════
# Part 3 — the screen itself
# ══════════════════════════════════════════════════════════════════════════
def test_browser():
    print("\n── صفحهٔ بازیابی در مرورگر ─────────────────────────────────────")
    from _cdp_driver import HeadlessChromium

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        gold_db = str(srv.tmp_dir / "data" / "gold-shop.sqlite")
        srv.post("/api/gold/auth/signup",
                 {"username": FA_USER, "email": FA_MAIL,
                  "phone": FA_PHONE, "password": PASSWORD})
        srv.post("/api/gold/auth/logout", {})

        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(0.75)

        initial_pos = tab.eval_js("""(function(){
          var w = document.querySelector('.wrap').getBoundingClientRect();
          var c = document.getElementById('card').getBoundingClientRect();
          return {wrapTop:w.top, cardTop:c.top};
        })()""")

        # A bad password used to replace the card's entrance animation with a
        # shake. Removing the shake class then restarted `cardIn` from opacity
        # zero: the whole form vanished for a frame and looked like a reload.
        wrong = tab.eval_js("""(async function(){
          var c = document.getElementById('card'), xs=[], ys=[], os=[];
          var href = location.href, started = performance.now(), saw = 0;
          document.getElementById('i_user').value = 'nobody@nowhere.com';
          document.getElementById('i_pass').value = 'wrong-password';
          document.getElementById('form-in').dispatchEvent(
            new Event('submit', {bubbles:true, cancelable:true}));
          while(performance.now() - started < 6000){
            var r = c.getBoundingClientRect();
            xs.push(r.left); ys.push(r.top);
            os.push(parseFloat(getComputedStyle(c).opacity));
            if(document.getElementById('msg').textContent && !saw)
              saw = performance.now();
            if(saw && performance.now() - saw > 800) break;
            await new Promise(function(done){ requestAnimationFrame(done); });
          }
          return {msg:document.getElementById('msg').textContent,
                  dx:Math.max.apply(Math,xs)-Math.min.apply(Math,xs),
                  dy:Math.max.apply(Math,ys)-Math.min.apply(Math,ys),
                  opacity:Math.min.apply(Math,os), href:location.href,
                  samePage:href===location.href, tab:TAB};
        })()""", await_promise=True, timeout=10)
        check("رمز اشتباه پیام روشن می‌دهد",
              "رمز درست نیست" in wrong["msg"], wrong)
        check("و پنجره نمی‌لرزد، نمی‌پرد و از نو ظاهر نمی‌شود",
              wrong["dx"] < 0.5 and wrong["dy"] < 0.5
              and wrong["opacity"] > 0.98, wrong)
        check("و صفحه واقعاً دوباره بارگذاری نمی‌شود",
              wrong["samePage"] and wrong["tab"] == "in", wrong)

        # ── 1. the channel is chosen before anything is clicked ──────────
        state = tab.eval_js("""(function(){
          var seg = document.getElementById('chan');
          var btns = seg.querySelectorAll('button');
          return {chan: CHAN, sel: seg.getAttribute('data-sel'),
                  onIndex: btns[0].classList.contains('on') ? 0 : 1,
                  aria: [btns[0].getAttribute('aria-pressed'),
                         btns[1].getAttribute('aria-pressed')]};
        })()""")
        check("حالت پیش‌فرض «ایمیل» است، بدون هیچ کلیکی",
              state["chan"] == "email" and state["onIndex"] == 0
              and state["sel"] == "0", state)
        check("و حالت دسترس‌پذیری هم همان را می‌گوید",
              state["aria"] == ["true", "false"], state["aria"])

        # Open the recovery pane — a click on the LINK, never on the channel
        # control — and measure what the eye actually sees.
        geo = tab.eval_js("""(function(){
          document.querySelector('[data-go="fg"]').click();
          var seg = document.getElementById('chan');
          var th = document.getElementById('chanthumb');
          var btns = seg.querySelectorAll('button');
          var t = th.getBoundingClientRect();
          var e = btns[0].getBoundingClientRect();
          var s = btns[1].getBoundingClientRect();
          var mid = t.left + t.width/2;
          var w = document.querySelector('.wrap').getBoundingClientRect();
          var c = document.getElementById('card').getBoundingClientRect();
          return {w: t.width, overEmail: mid > e.left && mid < e.right,
                  overSms: mid > s.left && mid < s.right,
                  cover: t.width / e.width,
                  wrapTop:w.top, cardTop:c.top,
                  paneOn: document.getElementById('pane-fg').classList.contains('on')};
        })()""")
        check("پنل بازیابی باز می‌شود", geo["paneOn"], geo)
        check("و بازشدنش کل پنجره را بالا و پایین نمی‌پراند",
              abs(geo["wrapTop"] - initial_pos["wrapTop"]) < 0.5
              and abs(geo["cardTop"] - initial_pos["cardTop"]) < 0.5,
              (initial_pos, geo))
        check("قرص آبی از همان اولین نمایش روی «ایمیل» است",
              geo["w"] > 20 and geo["overEmail"] and not geo["overSms"], geo)
        check("و اندازه‌اش هم‌قد همان دکمه است",
              0.9 <= geo["cover"] <= 1.1, geo["cover"])

        # ── 2. «پیامک» is closed, says so, and moves nothing ─────────────
        # The pill is `aria-disabled`, never `disabled`: a disabled button
        # fires no click, and a control that silently swallows the tap teaches
        # nobody why. So it is still pressable and pressing it explains itself.
        closed = tab.eval_js("""(function(){
          var seg = document.getElementById('chan');
          var sms = seg.querySelector('[data-chan="phone"]');
          var note = document.getElementById('chan_note');
          return {aria: sms.getAttribute('aria-disabled'),
                  dim: parseFloat(getComputedStyle(sms).opacity),
                  title: sms.getAttribute('title'),
                  describedby: sms.getAttribute('aria-describedby'),
                  noteId: note.id, noteHidden: note.hidden,
                  note: note.textContent,
                  down: JSON.stringify(window.GOLD_CHANNELS_DOWN)};
        })()""")
        WHY = "ارسال پیامک موقتاً در دسترس نیست."
        check("سرور می‌گوید کدام کانال بسته است",
              closed["down"] == '{"phone":1}', closed["down"])
        check("«پیامک» در درخت دسترس‌پذیری غیرفعال است",
              closed["aria"] == "true", closed)
        # The visual state is painted FROM the aria attribute, so the eye and
        # the screen reader cannot end up disagreeing.
        check("و چشم هم همان را می‌بیند (کم‌رنگ، نه فعال)",
              closed["dim"] < 0.6, closed["dim"])
        check("و دلیلش همان‌جا نوشته شده",
              not closed["noteHidden"] and closed["note"] == WHY, closed)
        check("و دکمه به همان توضیح وصل است",
              closed["describedby"] == closed["noteId"]
              and closed["title"] == WHY, closed)

        # Pressing it: the sentence, and NOTHING else moves — not the
        # selection, not the thumb, not the pane.
        press = tab.eval_js("""(async function(){
          var seg = document.getElementById('chan');
          var sms = seg.querySelector('[data-chan="phone"]');
          var card = document.getElementById('card'), xs=[], ys=[], os=[];
          sms.click();
          var start = performance.now();
          while(performance.now() - start < 850){
            var r = card.getBoundingClientRect();
            xs.push(r.left); ys.push(r.top);
            os.push(parseFloat(getComputedStyle(card).opacity));
            await new Promise(function(done){ requestAnimationFrame(done); });
          }
          var th = document.getElementById('chanthumb').getBoundingClientRect();
          var e = seg.querySelector('[data-chan="email"]').getBoundingClientRect();
          var mid = th.left + th.width/2;
          return {msg: document.getElementById('msg').textContent,
               cls: document.getElementById('msg').className,
               chan: CHAN, sel: seg.getAttribute('data-sel'),
               smsOn: sms.classList.contains('on'),
               smsAria: sms.getAttribute('aria-pressed'),
               stillEmail: mid > e.left && mid < e.right,
               dx:Math.max.apply(Math,xs)-Math.min.apply(Math,xs),
               dy:Math.max.apply(Math,ys)-Math.min.apply(Math,ys),
               opacity:Math.min.apply(Math,os),
               onCd: document.getElementById('pane-cd')
                       .classList.contains('on')};
        })()""", await_promise=True)
        check("زدنِ «پیامک» همان جمله را می‌گوید", press["msg"] == WHY, press)
        check("و به‌شکل یک پیام واضح، نه یک زمزمه",
              "bad" in (press["cls"] or ""), press["cls"])
        check("ولی انتخاب را عوض نمی‌کند",
              press["chan"] == "email" and press["sel"] == "0"
              and not press["smsOn"] and press["smsAria"] == "false", press)
        check("و قرص آبی سر جای «ایمیل» می‌ماند", press["stillEmail"], press)
        check("و به صفحهٔ کد نمی‌رود", not press["onCd"], press)
        check("و خود پنجره یک پیکسل هم نمی‌پرد یا محو نمی‌شود",
              press["dx"] < 0.5 and press["dy"] < 0.5
              and press["opacity"] > 0.98, press)

        # And the open channel is still a working control — pressing «ایمیل»
        # answers on the first click, which is the fault this suite was
        # written for and is not allowed to come back.
        again = tab.eval_js("""(function(){
          var seg = document.getElementById('chan');
          var em = seg.querySelector('[data-chan="email"]');
          return new Promise(function(res){
            em.click();
            setTimeout(function(){
              var th = document.getElementById('chanthumb').getBoundingClientRect();
              var b = em.getBoundingClientRect();
              var mid = th.left + th.width/2;
              res({chan: CHAN, on: em.classList.contains('on'),
                   aria: em.getAttribute('aria-pressed'),
                   over: mid > b.left && mid < b.right});
            }, 480);
          });
        })()""", await_promise=True)
        check("«ایمیل» هنوز با یک کلیک جواب می‌دهد",
              again["chan"] == "email" and again["on"]
              and again["aria"] == "true" and again["over"], again)

        # ── 3. channel/identifier mismatch never reaches the OTP screen ──
        mism = tab.eval_js("""(function(){
          document.getElementById('g_ident').value = '09123456789';
          document.getElementById('g_ident')
            .dispatchEvent(new Event('input', {bubbles:true}));
          document.getElementById('form-fg')
            .dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
          return {err: document.getElementById('fg_err').textContent,
                  invalid: document.getElementById('g_ident')
                             .getAttribute('aria-invalid'),
                  onFg: document.getElementById('pane-fg').classList.contains('on'),
                  onCd: document.getElementById('pane-cd').classList.contains('on')};
        })()""")
        check("ایمیل + شمارهٔ موبایل: خطای درون‌خطی می‌آید",
              "ایمیل خود را وارد کنید" in mism["err"], mism)
        check("و روی همان صفحه می‌ماند",
              mism["onFg"] and not mism["onCd"], mism)
        check("و فیلد به‌شکل نامعتبر علامت می‌خورد",
              mism["invalid"] == "true", mism)

        # The symmetric sentence can no longer be reached by clicking, because
        # the channel it belongs to is shut. It is still the right sentence
        # for the day SMS returns, so it is pinned where it now lives — in the
        # lookup, keyed by what `identKind` decides — rather than deleted.
        pair = tab.eval_js(
            "MISMATCH['phone|' + identKind('zargar@shop.example')] || ''")
        check("جملهٔ قرینه برای روزی که پیامک برگردد، سر جایش است",
              "شمارهٔ موبایل خود را وارد کنید" in pair, pair)

        # And the interesting half: a client that IGNORES the disabled pill.
        # `CHAN` is forced past the control and a perfectly valid mobile
        # number submitted, so nothing on this page objects and the request
        # really goes out. The server is what stops it.
        forced = tab.eval_js("""(function(){
          CHAN = 'phone';
          document.getElementById('g_ident').value = '09123456789';
          document.getElementById('g_ident')
            .dispatchEvent(new Event('input', {bubbles:true}));
          document.getElementById('form-fg')
            .dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
          return new Promise(function(res){
            var until = performance.now() + 6000;
            (function poll(){
              var err = document.getElementById('fg_err').textContent;
              if(err || performance.now() > until)
                return res({err: err,
                            msg: document.getElementById('msg').textContent,
                            onFg: document.getElementById('pane-fg')
                                    .classList.contains('on'),
                            onCd: document.getElementById('pane-cd')
                                    .classList.contains('on'),
                            saved: localStorage.getItem('ayar.reset.v1')});
              setTimeout(poll, 40);
            })();
          });
        })()""", await_promise=True)
        check("کلاینتِ دست‌کاری‌شده هم از سرور همان جواب را می‌گیرد",
              forced["err"] == WHY and forced["msg"] == WHY, forced)
        check("و به صفحهٔ کد نمی‌رسد",
              forced["onFg"] and not forced["onCd"], forced)
        check("و هیچ چالشی روی دستگاه ذخیره نمی‌شود",
              not forced["saved"], forced["saved"])

        # Correcting the pair clears the error without a second keystroke:
        # `setChannel` re-runs the check, so the sentence goes when the
        # channel and the typed string agree again. (The box is holding a
        # mobile number from the forced request above — put the address back
        # first, or «email» is still a genuine mismatch and SHOULD complain.)
        cleared = tab.eval_js("""(function(){
          document.getElementById('g_ident').value = 'zargar@shop.example';
          document.querySelector('[data-chan="email"]').click();
          return {err: document.getElementById('fg_err').textContent,
                  chan: CHAN};
        })()""")
        check("با درست‌شدن روش، خطا خودش پاک می‌شود",
              cleared["err"] == "", cleared)
        check("و انتخاب دوباره روی «ایمیل» است",
              cleared["chan"] == "email", cleared)

        # ── 4. a real request: the two clocks ────────────────────────────
        # Polled rather than slept on: this box has one core and a fixed wait
        # is a flake generator.
        sent = tab.eval_js("""(function(){
          document.getElementById('g_ident').value = %s;
          document.getElementById('g_ident')
            .dispatchEvent(new Event('input', {bubbles:true}));
          document.getElementById('form-fg')
            .dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
          return new Promise(function(res){
            var tries = 0;
            (function look(){
              var onCd = document.getElementById('pane-cd')
                           .classList.contains('on');
              if(onCd || ++tries > 60)
                return res({onCd: onCd,
                  resend: document.getElementById('t_resend').textContent,
                  life: document.getElementById('t_life').textContent,
                  disabled: document.getElementById('resend').disabled,
                  msg: document.getElementById('msg').textContent,
                  err: document.getElementById('fg_err').textContent,
                  deadline: CD && CD.resendAt});
              setTimeout(look, 100);
            })();
          });
        })()""" % json.dumps(FA_MAIL), await_promise=True)
        check("با ایمیل، صفحهٔ کد باز می‌شود", sent["onCd"], sent)
        check("شمارش، «زمان باقی‌مانده برای درخواست کد بعدی» است",
              "زمان باقی‌مانده برای درخواست کد بعدی" in sent["resend"], sent)
        check("و از حدود ۰۲:۰۰ شروع می‌شود",
              re.search("۰[۱۲]:[۰-۹]{2}", sent["resend"]) is not None,
              sent["resend"])
        check("شمارش ارسال دوباره، «اعتبار کد» نامیده نمی‌شود",
              "اعتبار کد" not in sent["resend"], sent["resend"])
        check("اعتبار کد خط جداگانهٔ خودش را دارد",
              "اعتبار کد" in sent["life"]
              and re.search(r"۰[89]:[۰-۹]{2}|۱۰:۰۰", sent["life"]) is not None,
              sent["life"])
        check("دکمهٔ «ارسال دوباره» تا پایان شمارش خاموش است",
              sent["disabled"] is True, sent)

        # ── 5. the PWA goes to sleep for 70 seconds ──────────────────────
        # The interval is stopped outright — which is what a frozen tab does —
        # and the anchors are moved to say that seventy seconds really passed.
        # Nothing but a lifecycle event runs, and the number has to be right.
        sleep = tab.eval_js("""(function(){
          stopTick();
          var before = document.getElementById('t_resend').textContent;
          CD.mono -= 70000; CD.skew += 70;
          var frozen = document.getElementById('t_resend').textContent;
          window.dispatchEvent(new Event('pageshow'));
          return {before: before, frozen: frozen,
                  after: document.getElementById('t_resend').textContent,
                  disabled: document.getElementById('resend').disabled};
        })()""")
        check("در پس‌زمینه هیچ تیکی نمی‌خورد (عدد یخ می‌زند)",
              sleep["before"] == sleep["frozen"], sleep)
        after_secs = None
        m = re.search(r"([۰-۹]{2}):([۰-۹]{2})", sleep["after"])
        if m:
            fa2en = str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
            after_secs = (int(m.group(1).translate(fa2en)) * 60
                          + int(m.group(2).translate(fa2en)))
        check("بعد از برگشت، همان لحظه ~۵۰ ثانیه نشان می‌دهد",
              after_secs is not None and 44 <= after_secs <= 52,
              (sleep["after"], after_secs))
        check("و دکمه هنوز خاموش است چون مهلت تمام نشده",
              sleep["disabled"] is True, sleep)

        # …and when the deadline itself passes, the button opens.
        opened = tab.eval_js("""(function(){
          CD.mono -= 60000; CD.skew += 60;
          document.dispatchEvent(new Event('visibilitychange'));
          return {text: document.getElementById('t_resend').textContent,
                  disabled: document.getElementById('resend').disabled};
        })()""")
        check("با رسیدن به صفر، «ارسال دوبارهٔ کد» فعال می‌شود",
              opened["disabled"] is False
              and "کد تازه" in opened["text"], opened)

        # ── 6. a reload does not restart anything ────────────────────────
        before_reload = tab.eval_js("(CD && CD.resendAt) || 0")
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(0.6)
        back = tab.eval_js("""(function(){
          return {onCd: document.getElementById('pane-cd').classList.contains('on'),
                  deadline: CD && CD.resendAt,
                  ident: document.getElementById('g_ident').value,
                  chan: CHAN,
                  resend: document.getElementById('t_resend').textContent};
        })()""")
        check("بعد از بارگذاری دوباره، همان صفحهٔ کد برمی‌گردد",
              back["onCd"] is True, back)
        check("و مهلت سرور دست‌نخورده است، از نو شروع نمی‌شود",
              back["deadline"] and abs(back["deadline"] - before_reload) < 0.01,
              (back["deadline"], before_reload))
        check("و شناسه و روشِ انتخاب‌شده هم برمی‌گردند",
              back["ident"] == FA_MAIL and back["chan"] == "email", back)

        # ── 7. the code still resets the password from this screen ───────
        conn = sqlite3.connect(gold_db)
        row = conn.execute("SELECT ticket FROM gs_otp WHERE used_at='' "
                           "ORDER BY created_at DESC LIMIT 1").fetchone()
        conn.close()
        check("چالش زنده در پایگاه‌داده هست", bool(row), row)
        srv.login()
        rows = (srv.get("/api/gold/state")["state"].get("admin")
                or {}).get("resets") or []
        srv.post("/api/gold/auth/logout", {})
        code = rows[0]["code"] if rows else ""
        # Fire and forget on purpose: a successful reset signs in and
        # `location.replace`s 220ms later, so a promise that waits for the page
        # to settle is racing a navigation that destroys the context it would
        # resolve into. The proof is taken from the SERVER instead.
        tab.eval_js("""(function(){
          var code = %s;
          var boxes = document.getElementById('otp').children;
          for(var i=0;i<6;i++){
            boxes[i].value = code[i];
            boxes[i].dispatchEvent(new Event('input', {bubbles:true}));
          }
          document.getElementById('c_pass').value = 'browser-new-pass-1';
          document.getElementById('c_pass2').value = 'browser-new-pass-1';
          document.getElementById('form-cd')
            .dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
          return true;
        })()""" % json.dumps(code))
        landed = {}
        for _ in range(40):
            landed = srv.post("/api/gold/auth/login",
                              {"username": FA_MAIL,
                               "password": "browser-new-pass-1"})
            if landed.get("ok"):
                break
            time.sleep(0.25)
        check("با کد درست، رمز از همین صفحه عوض می‌شود و رمز تازه کار می‌کند",
              landed.get("ok"), landed)
        srv.post("/api/gold/auth/logout", {})
        tab.drain_events(1.2)
        stored = tab.eval_js("localStorage.getItem('ayar.reset.v1')")
        check("و چالش ذخیره‌شده روی دستگاه پاک می‌شود", not stored, stored)

        # ── 8. the layout still fits a phone ─────────────────────────────
        # Finishing a recovery signs the browser IN — so the login page would
        # bounce straight to the shop and there would be no panes to measure.
        # Hand this session back first.
        tab.eval_js("""
          fetch('/api/gold/auth/csrf').then(function(r){ return r.json(); })
            .then(function(j){
              return fetch('/api/gold/auth/logout', {method:'POST',
                headers:{'Content-Type':'application/json',
                         'X-CSRF-Token': j.csrfToken}, body:'{}'});
            }).then(function(){ return true; })
        """, await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(0.6)
        check("بعد از خروج، دوباره فرم ورود می‌آید",
              tab.eval_js("typeof tab === 'function'") is True)
        fit = tab.eval_js("""(function(){
          var out = {};
          ['fg','cd'].forEach(function(k){
            tab(k);
            out[k] = {over: document.documentElement.scrollWidth
                            - document.documentElement.clientWidth,
                      card: document.getElementById('card')
                              .getBoundingClientRect().width};
          });
          return out;
        })()""")
        check("پنل بازیابی روی موبایل سرریز افقی ندارد",
              fit["fg"]["over"] <= 1 and fit["fg"]["card"] <= 390,
              fit["fg"])
        check("پنل کد هم همین‌طور",
              fit["cd"]["over"] <= 1 and fit["cd"]["card"] <= 390,
              fit["cd"])

        # ── 9. انصراف really cancels, on this device ─────────────────────
        # Leaving is a decision, and a decision that survives a reload — an
        # abandoned challenge that keeps reopening the code screen instead of
        # the login form is the flow refusing to be left.
        rewind(gold_db, 3600)
        cancel = tab.eval_js("""(function(){
          document.querySelector('[data-go="fg"]').click();
          document.getElementById('g_ident').value = %s;
          document.getElementById('g_ident')
            .dispatchEvent(new Event('input', {bubbles:true}));
          document.getElementById('form-fg')
            .dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
          return new Promise(function(res){
            var n = 0;
            (function look(){
              if(document.getElementById('pane-cd').classList.contains('on')){
                var had = !!localStorage.getItem('ayar.reset.v1');
                document.querySelector('#pane-cd [data-tab="in"]').click();
                return res({had: had,
                  onIn: document.getElementById('pane-in').classList.contains('on'),
                  stored: localStorage.getItem('ayar.reset.v1')});
              }
              if(++n > 60) return res({had: false, onIn: false, stored: 'timeout'});
              setTimeout(look, 100);
            })();
          });
        })()""" % json.dumps(FA_MAIL), await_promise=True)
        check("چالش تازه روی دستگاه ذخیره می‌شود", cancel["had"], cancel)
        check("«انصراف» به فرم ورود برمی‌گردد", cancel["onIn"], cancel)
        check("و چالش ذخیره‌شده را پاک می‌کند", not cancel["stored"], cancel)
        tab.navigate(srv.base_url + "/apps/gold/login")
        tab.drain_events(0.6)
        check("و بعد از انصراف، بارگذاری دوباره صفحهٔ کد را برنمی‌گرداند",
              tab.eval_js("document.getElementById('pane-in')"
                          ".classList.contains('on')") is True)

        tab.drain_events(0.4)
        check("هیچ استثنای جاوااسکریپتی رخ نداده", not tab.exceptions,
              tab.exceptions[:3])
        noisy = [t for (kind, t) in tab.console_messages if kind == "error"]
        check("و کنسول خطایی ثبت نکرده", not noisy, noisy[:3])


def main():
    test_module()
    test_http()
    test_browser()
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    if FAIL:
        for name in FAIL:
            print("  ✗ " + name)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
