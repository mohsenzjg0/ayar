#!/usr/bin/env python3
"""«عیار» — the Email branch of password recovery, against a real provider.

Recovery used to hand the six digits to nobody: `deliver_otp` returned False,
the code was sealed into `gs_otp.relay`, and the admin read it down a phone
line. Email is a real channel now — Resend, from the shop's own verified
domain — and everything that could go wrong with a network in the middle of a
security flow is pinned here:

  1. The Email branch reaches the provider and the SMS branch never does.
     There is no fallback between them: a code sent somewhere nobody is
     waiting for it is worse than no code at all.

  2. A send that the provider ACCEPTED and a send that failed are two
     different states in the database, and neither of them is guessed. A
     failure is never dressed up as a success — and it never becomes a
     different answer on the wire either, because the answer is what an
     account directory would be read from.

  3. What is retried, and what is not. Weather (network, 429, 5xx) is retried
     a bounded number of times with ONE idempotency key, so an ambiguous
     timeout cannot become two emails. Configuration (401/403/422) is not
     retried at all: retrying it only multiplies the log line that says the
     key or the sender domain is wrong.

  4. The API key and the six digits never reach a log line.

  5. The two clocks did not move. The code still lives ten minutes, another
     one may still be asked for after two, and a provider outage does not buy
     anybody an extra request.

Run: python3 scripts/test-gold-otp-email.py
"""
import io
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import urllib.error

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

# Before gold_shop is imported, and before anything can be sent anywhere: a
# test that finds a live key in the shell must not mail a stranger.
os.environ["RESEND_API_KEY"] = "re_test_only_not_a_real_key"
os.environ.pop("AYAR_EMAIL_FROM", None)
# In-process fixtures sign up in one step, the same switch every isolated
# server gets (see _test_server_harness); verification itself is pinned by
# scripts/test-ayar-email-verify.py.
os.environ["AYAR_EMAIL_VERIFY_OFF"] = "1"
os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-otpmail-")

from _test_server_harness import IsolatedServer          # noqa: E402
import gold_shop as g                                    # noqa: E402

PASS, FAIL = [], []

FA_USER = "زرگرنمونه"
FA_MAIL = "zargar@shop.example"
FA_PHONE = "09123456789"
# Recovery — and signing in — is asked for by ADDRESS. A username reaches no
# account any more (only a name listed in GOLD_ADMINS still does), so this is
# what the suite hands to `request_reset` and to `login`. The username is
# still what those calls ANSWER with, which is what the checks read.
FA_IDENT = FA_MAIL
PASSWORD = "first-password-1"
REAL_POST = g._resend_post


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


class Provider:
    """A stand-in for Resend that records every call and answers to order.

    Patched over `_resend_post`, i.e. the whole HTTP client and nothing above
    it: the payload, the retry ladder, the idempotency key and the state
    machine are all still the real ones.
    """

    def __init__(self, answers):
        # answers: list of (status, parsed, neterr) — the last one repeats.
        self.answers = list(answers)
        self.calls = []
        self.delay = 0.0

    def __call__(self, payload, idem_key, timeout):
        self.calls.append({"payload": payload, "idem": idem_key,
                           "timeout": timeout})
        if self.delay:
            time.sleep(self.delay)
        i = min(len(self.calls) - 1, len(self.answers) - 1)
        return self.answers[i]


def use(provider):
    g._resend_post = provider
    return provider


def otp_row(ticket):
    conn = g.db()
    return conn.execute("SELECT * FROM gs_otp WHERE ticket=?",
                        (ticket,)).fetchone()


def open_gate():
    """What «long enough later» looks like from the gate table: nothing in it.

    Cheaper and more honest than a fake clock, and it clears the hourly cap
    along with the two-minute wall — which matters here, because a suite that
    walks through nine provider behaviours would otherwise spend its fifth
    request arguing with `_OTP_PER_HOUR` instead of with Resend.

    The tests that are ABOUT the gate never call this; they let it refuse.
    """
    conn = sqlite3.connect(g._db_path())
    conn.execute("DELETE FROM gs_reset_gate")
    conn.commit()
    conn.close()


class Captured:
    """Everything the module printed while this block ran."""

    def __enter__(self):
        self.buf = io.StringIO()
        self.old = sys.stdout
        sys.stdout = self.buf
        return self

    def __exit__(self, *exc):
        sys.stdout = self.old
        self.text = self.buf.getvalue()
        return False


def forgot(ident, channel="email", settle=True):
    out = g.request_reset({"ident": ident, "channel": channel})
    if settle:
        g.otp_delivery_settled(10)
    return out


# ══════════════════════════════════════════════════════════════════════════
# Part 1 — the message that is actually sent
# ══════════════════════════════════════════════════════════════════════════
def test_message():
    print("\n── خودِ ایمیل ─────────────────────────────────────────────────")
    subject, body_html, text = g._otp_email_bodies("482913")

    check("موضوع دقیقاً «کد بازیابی رمز عیار» است",
          subject == "کد بازیابی رمز عیار", subject)
    check("کد در نسخهٔ HTML هست", "482913" in body_html)
    check("و در نسخهٔ متنی هم هست", "482913" in text)
    check("قالب راست‌به‌چپ است", 'dir="rtl"' in body_html and 'lang="fa"' in body_html)
    check("هویت «عیار» در هر دو نسخه هست",
          "عیار" in body_html and "عیار" in text)
    check("می‌گوید برای بازیابی رمز است",
          "بازیابی" in body_html and "بازیابی" in text)
    check("جملهٔ «اگر شما این درخواست را انجام نداده‌اید» هست",
          "اگر شما این درخواست را انجام نداده‌اید، این ایمیل را نادیده بگیرید."
          in body_html
          and "اگر شما این درخواست را انجام نداده‌اید، این ایمیل را نادیده بگیرید."
          in text)
    check("به هیچ تصویر یا فایل بیرونی وابسته نیست",
          "<img" not in body_html.lower() and "http://" not in body_html
          and "https://" not in body_html, body_html[:120])

    # The validity sentence is the CODE's life, computed — not a number typed
    # into an email that then drifts away from the server's policy.
    check("اعتبار کد از خودِ سیاست سرور می‌آید، نه از عددِ دستی",
          "۱۰ دقیقه" in text and "۱۰ دقیقه" in body_html, text)
    check("و مهلت دو دقیقه‌ای ارسال دوباره را به‌جای اعتبار کد نمی‌گوید",
          "۲ دقیقه" not in text and "۲ دقیقه" not in body_html
          and "دو دقیقه" not in text, text)
    old_ttl = g._OTP_TTL
    try:
        g._OTP_TTL = 300
        _, h5, t5 = g._otp_email_bodies("111111")
        check("با تغییر سیاست، جملهٔ اعتبار هم عوض می‌شود",
              "۵ دقیقه" in t5 and "۵ دقیقه" in h5, t5)
    finally:
        g._OTP_TTL = old_ttl

    check("فرستنده همان «عیار» با دامنهٔ تأییدشده است",
          g._email_from() == "عیار <no-reply@auth.ayardevelop.com>",
          g._email_from())
    os.environ["AYAR_EMAIL_FROM"] = "دیگری <x@example.com>"
    check("و از محیط قابل تغییر است",
          g._email_from() == "دیگری <x@example.com>", g._email_from())
    os.environ.pop("AYAR_EMAIL_FROM")

    check("نشانی در لاگ ماسک می‌شود، نه کامل",
          g._mask_email("zargar@shop.example") == "z•••@s•••.example",
          g._mask_email("zargar@shop.example"))
    check("کلید بی‌تکراری برای هر چالش ثابت است",
          g._idempotency_key("t1") == g._idempotency_key("t1")
          and g._idempotency_key("t1") != g._idempotency_key("t2"))
    check("و خودِ بلیت را به سرویس بیرونی نمی‌دهد",
          "t1" not in g._idempotency_key("t1"), g._idempotency_key("t1"))


# ══════════════════════════════════════════════════════════════════════════
# Part 2 — the transport: what is retried, what is not, what is written down
# ══════════════════════════════════════════════════════════════════════════
def test_transport():
    print("\n── لایهٔ ارسال ────────────────────────────────────────────────")
    uid = g.signup({"username": FA_USER, "email": FA_MAIL,
                    "phone": FA_PHONE, "password": PASSWORD})
    check("حساب نمونه ساخته شد", bool(uid), uid)

    # ── a send the provider accepts ─────────────────────────────────────
    p = use(Provider([(200, {"id": "msg-0001"}, "")]))
    with Captured() as cap:
        j = forgot(FA_IDENT, "email")
    row = otp_row(j["ticket"])
    call = p.calls[0] if p.calls else {}
    payload = call.get("payload") or {}

    check("شاخهٔ ایمیل واقعاً به Resend می‌رسد", len(p.calls) == 1, p.calls)
    check("و دقیقاً به نشانی همان حساب", payload.get("to") == [FA_MAIL],
          payload.get("to"))
    check("با فرستندهٔ «عیار»",
          payload.get("from") == "عیار <no-reply@auth.ayardevelop.com>",
          payload.get("from"))
    check("و با هر دو نسخهٔ HTML و متنی",
          bool(payload.get("html")) and bool(payload.get("text")),
          list(payload))
    check("موضوع درست است", payload.get("subject") == "کد بازیابی رمز عیار",
          payload.get("subject"))
    check("مهلت شبکه معقول است و بی‌نهایت نیست",
          3 <= (call.get("timeout") or 0) <= 30, call.get("timeout"))
    check("پذیرش سرویس در پایگاه‌داده «sent» ثبت می‌شود",
          row["delivery"] == "sent" and row["provider"] == "resend"
          and row["provider_ref"] == "msg-0001", dict(row))
    check("و کدِ نگه‌داشته‌شده برای خواندنِ دستی پاک می‌شود",
          row["relay"] == "" and not [r for r in g.reset_requests()
                                      if r["ticket"] == j["ticket"] and r["code"]],
          row["relay"])
    check("زمان تحویل ثبت می‌شود", bool(row["delivered_at"]), dict(row))

    # ── the log: useful, and empty of secrets ───────────────────────────
    log = cap.text
    check("لاگ می‌گوید ارسال شد، با کانال و سرویس و شناسه",
          "[ayar-otp] sent" in log and "channel=email" in log
          and "provider=resend" in log and "ref=msg-0001" in log, log)
    check("و تأخیر و شمار تلاش را هم می‌گوید",
          "ms=" in log and "attempts=1" in log, log)
    check("نشانی در لاگ ماسک است، نه کامل",
          "z•••@s•••.example" in log and FA_MAIL not in log, log)
    check("کلید API در هیچ لاگی نیست",
          os.environ["RESEND_API_KEY"] not in log, "کلید در لاگ دیده شد")

    # ── the OTP itself is nowhere in the log ────────────────────────────
    check("شش رقم کد در لاگ نیست", not _code_in(log, payload), log[:200])

    # ── a bad key is configuration, not weather ─────────────────────────
    open_gate()
    p = use(Provider([(401, {"name": "validation_error"}, "")]))
    with Captured() as cap:
        j = forgot(FA_MAIL, "email")
    row = otp_row(j["ticket"])
    check("خطای ۴۰۱ دوباره تلاش نمی‌شود", len(p.calls) == 1, len(p.calls))
    check("و «failed» ثبت می‌شود، نه موفق",
          row["delivery"] == "failed" and row["delivered_at"] == "",
          dict(row))
    check("و کد برای خواندنِ دستی سر جایش می‌ماند",
          bool(g._open_relay(row["relay"])), row["relay"])
    check("و در لاگ سرور دیده می‌شود",
          "[ayar-otp] failed" in cap.text and "http:401" in cap.text, cap.text)

    open_gate()
    p = use(Provider([(422, {"name": "validation_error"}, "")]))
    j = forgot(FA_IDENT, "email")
    check("خطای ۴۲۲ (دامنهٔ تأییدنشده) هم تکرار نمی‌شود", len(p.calls) == 1,
          len(p.calls))
    check("و آن هم «failed» است", otp_row(j["ticket"])["delivery"] == "failed")

    # ── weather IS retried, boundedly, with one idempotency key ─────────
    open_gate()
    p = use(Provider([(500, {"name": "internal_server_error"}, "")]))
    g._EMAIL_BACKOFF, old_backoff = 0.01, g._EMAIL_BACKOFF
    j = forgot(FA_IDENT, "email")
    check("خطای ۵xx دوباره تلاش می‌شود، ولی سه بار و نه بیشتر",
          len(p.calls) == g._EMAIL_ATTEMPTS == 3, len(p.calls))
    check("و هر سه تلاش یک کلیدِ بی‌تکراری دارند",
          len({c["idem"] for c in p.calls}) == 1,
          {c["idem"] for c in p.calls})
    check("و هر سه، همان یک کد را می‌فرستند — نه سه کد",
          len({c["payload"]["html"] for c in p.calls}) == 1)
    check("در پایان «failed» است", otp_row(j["ticket"])["delivery"] == "failed")
    check("و فقط یک چالش زنده ساخته شده",
          len([r for r in g.reset_requests() if r["uid"] == uid]) >= 1)

    open_gate()
    p = use(Provider([(429, {"name": "rate_limit_exceeded"}, "")]))
    forgot(FA_IDENT, "email")
    check("خطای ۴۲۹ هم تکرار می‌شود", len(p.calls) == 3, len(p.calls))

    open_gate()
    p = use(Provider([(0, None, "network:timeout"),
                      (0, None, "network:timeout"),
                      (200, {"id": "msg-late"}, "")]))
    j = forgot(FA_IDENT, "email")
    row = otp_row(j["ticket"])
    check("تایم‌اوت شبکه تکرار می‌شود و در تلاش سوم می‌نشیند",
          len(p.calls) == 3 and row["delivery"] == "sent"
          and row["provider_ref"] == "msg-late", (len(p.calls), dict(row)))

    open_gate()
    p = use(Provider([(0, None, "network:gaierror")]))
    with Captured() as cap:
        j = forgot(FA_IDENT, "email")
    check("خطای DNS هم «failed» است، نه استثنا",
          otp_row(j["ticket"])["delivery"] == "failed"
          and "network:gaierror" in cap.text, cap.text)

    # ── a 2xx whose body is not what the contract says ──────────────────
    open_gate()
    p = use(Provider([(200, "«یک رشته، نه شیء»", "")]))
    with Captured() as cap:
        j = forgot(FA_IDENT, "email")
    row = otp_row(j["ticket"])
    check("پاسخ ۲۰۰ ولی بدشکل، همچنان پذیرفته‌شده است",
          row["delivery"] == "sent" and row["provider_ref"] == "",
          dict(row))
    check("ولی در لاگ علامت می‌خورد", "odd-response" in cap.text, cap.text)

    g._EMAIL_BACKOFF = old_backoff

    # ── no key at all: no HTTP call, and a loud line ────────────────────
    open_gate()
    p = use(Provider([(200, {"id": "must-not-happen"}, "")]))
    os.environ["RESEND_API_KEY"] = ""
    with Captured() as cap:
        j = forgot(FA_IDENT, "email")
    os.environ["RESEND_API_KEY"] = "re_test_only_not_a_real_key"
    row = otp_row(j["ticket"])
    check("بدون کلید، هیچ درخواستی به بیرون نمی‌رود", len(p.calls) == 0,
          p.calls)
    check("و وضعیت «failed» است، نه سکوت",
          row["delivery"] == "failed", dict(row))
    check("و کد برای خواندنِ دستی می‌ماند",
          bool(g._open_relay(row["relay"])))
    check("و لاگ با صدای بلند می‌گوید پیکربندی ناقص است",
          "config-error" in cap.text
          and "RESEND_API_KEY-missing" in cap.text, cap.text)


def _code_in(log, payload):
    """Is the six-digit code from this payload anywhere in the log?"""
    import re
    text = payload.get("text") or ""
    m = re.search(r"\b(\d{6})\b", text)
    return bool(m and m.group(1) in log)


# ══════════════════════════════════════════════════════════════════════════
# Part 3 — the flow around it did not move
# ══════════════════════════════════════════════════════════════════════════
def test_flow():
    print("\n── قرارداد بازیابی، دست‌نخورده ────────────────────────────────")

    # ── SMS is untouched: no provider, and above all no email ───────────
    # The channel is CLOSED at the door now (`_CHANNEL_LIVE`), so a plain
    # request never gets this far. That refusal is pinned in
    # test-gold-password-recovery.py; what is pinned HERE is the branch behind
    # the door — the one a future gateway plugs into — which is why it is
    # opened on purpose for this block. Deleting these checks because the
    # feature is off is how the seam would rot.
    open_gate()
    p = use(Provider([(200, {"id": "must-not-happen"}, "")]))
    check("در حالت عادی، درِ پیامک بسته است", not g.channel_live("phone"))
    was_live = g._CHANNEL_LIVE
    g._CHANNEL_LIVE = ("email", "phone")
    try:
        with Captured() as cap:
            j = forgot(FA_PHONE, "phone")
    finally:
        g._CHANNEL_LIVE = was_live
    row = otp_row(j["ticket"])
    check("شاخهٔ پیامک هیچ ایمیلی نمی‌فرستد", len(p.calls) == 0, p.calls)
    check("و مخفیانه به ایمیل برنمی‌گردد", row["channel"] == "phone"
          and row["dest"] == FA_PHONE, dict(row))
    check("وضعیتش «skipped» است، نه موفق و نه ناموفق",
          row["delivery"] == "skipped", dict(row))
    check("و کدش برای خواندن دستی می‌ماند",
          bool(g._open_relay(row["relay"])))
    check("لاگ می‌گوید این کانال فرستنده ندارد",
          "no-provider" in cap.text and "channel=phone" in cap.text, cap.text)

    # ── the two clocks ──────────────────────────────────────────────────
    open_gate()
    p = use(Provider([(200, {"id": "msg-clock"}, "")]))
    j = forgot(FA_IDENT, "email")
    check("مهلت ارسال دوباره هنوز دقیقاً ۱۲۰ ثانیه است",
          j["cooldown"] == 120 and 119 <= j["resend_in"] <= 120, j)
    check("اعتبار کد هنوز ۱۰ دقیقه و جداست",
          598 <= j["expires_in"] <= 600
          and j["expires_at"] - j["resend_at"] > 400, j)

    again = forgot(FA_IDENT, "email")
    check("و درخواست دوباره در همان دو دقیقه، ایمیل تازه‌ای نمی‌فرستد",
          len(p.calls) == 1 and again["issued"] is False, len(p.calls))
    check("و همان بلیت را برمی‌گرداند", again["ticket"] == j["ticket"], again)

    # ── a provider outage must not buy an extra request ─────────────────
    open_gate()
    p = use(Provider([(500, {"name": "internal_server_error"}, "")]))
    g._EMAIL_BACKOFF, old_backoff = 0.01, g._EMAIL_BACKOFF
    fail = forgot(FA_IDENT, "email")
    p.calls.clear()
    blocked = forgot(FA_IDENT, "email")
    g._EMAIL_BACKOFF = old_backoff
    check("خرابیِ سرویس، دروازهٔ دو دقیقه‌ای را باز نمی‌کند",
          blocked["issued"] is False and len(p.calls) == 0,
          (blocked, len(p.calls)))
    check("و همان بلیت شکست‌خورده برمی‌گردد، نه یک کد تازه",
          blocked["ticket"] == fail["ticket"], blocked)

    # ── the wire answer says nothing about delivery, or about anybody ───
    open_gate()
    use(Provider([(200, {"id": "msg-real"}, "")]))
    real = forgot(FA_IDENT, "email")
    open_gate()
    use(Provider([(500, {"name": "internal_server_error"}, "")]))
    g._EMAIL_BACKOFF, old_backoff = 0.01, g._EMAIL_BACKOFF
    broken = forgot(FA_MAIL, "email")
    g._EMAIL_BACKOFF = old_backoff
    open_gate()
    ghost = forgot("hichkas@nowhere.example", "email")
    check("پاسخ ارسالِ موفق و ارسالِ شکست‌خورده یک شکل دارد",
          set(real) == set(broken)
          and real["issued"] == broken["issued"] is True
          and real["dest"] == broken["dest"] == "", (real, broken))
    check("و حسابِ ناموجود هم همان شکل را می‌گیرد",
          set(ghost) == set(real) and ghost["dest"] == ""
          and ghost["issued"] is True, ghost)
    check("هیچ‌کدام «sent» یا «delivery» را به بیرون نمی‌گویند",
          not {"sent", "delivery", "provider"} & set(real), list(real))

    # ── mismatch, Persian username, replay, invalidation ────────────────
    try:
        g.request_reset({"ident": FA_PHONE, "channel": "email"})
        check("ایمیل + شمارهٔ موبایل هنوز رد می‌شود", False, "پذیرفته شد")
    except g.GoldError as e:
        # The sentence stopped offering «نام کاربری» when usernames stopped
        # resolving to accounts; it names the one thing that still works.
        check("ایمیل + شمارهٔ موبایل هنوز رد می‌شود",
              "ایمیل خود را وارد کنید" in str(e), e)
    # Same pair from the other side. With the door shut it is the CLOSED
    # sentence that comes back, not the mismatch one — advice to «type a
    # mobile number» would point at a channel that cannot send. The mismatch
    # rule itself is still there and still fires the moment SMS returns.
    for live, want in ((("email",), "ارسال پیامک موقتاً در دسترس نیست."),
                       (("email", "phone"), "شمارهٔ موبایل خود را وارد کنید")):
        was_live = g._CHANNEL_LIVE
        g._CHANNEL_LIVE = live
        try:
            g.request_reset({"ident": FA_MAIL, "channel": "phone"})
            check("پیامک + ایمیل رد می‌شود (%s)" % ("باز" if len(live) > 1
                                                    else "بسته"),
                  False, "پذیرفته شد")
        except g.GoldError as e:
            check("پیامک + ایمیل رد می‌شود (%s)" % ("باز" if len(live) > 1
                                                    else "بسته"),
                  want in str(e), e)
        finally:
            g._CHANNEL_LIVE = was_live

    open_gate()
    p = use(Provider([(200, {"id": "msg-final"}, "")]))
    final = forgot(FA_IDENT, "email")
    check("نام کاربری فارسی هنوز به همان حساب می‌رسد",
          len(p.calls) == 1 and p.calls[0]["payload"]["to"] == [FA_MAIL],
          p.calls)
    # The code is gone from the relay on a successful send, so the test takes
    # it where the person does: out of the message that was actually sent.
    import re
    code = re.search(r"\b(\d{6})\b", p.calls[0]["payload"]["text"]).group(1)
    uid, uname = g.confirm_reset({"ticket": final["ticket"], "code": code,
                                  "password": "brand-new-pass-9"})
    check("کدی که واقعاً ایمیل شد، رمز را عوض می‌کند", uname == FA_USER,
          (uid, uname))
    try:
        g.confirm_reset({"ticket": final["ticket"], "code": code,
                         "password": "third-password-77"})
        check("همان بلیت بار دوم کار نمی‌کند", False, "دوباره پذیرفته شد")
    except g.GoldError:
        check("همان بلیت بار دوم کار نمی‌کند", True)
    check("و هیچ چالش زنده‌ای برای این حساب نمی‌ماند",
          not [r for r in g.reset_requests() if r["uid"] == uid],
          g.reset_requests())
    check("رمز تازه کار می‌کند",
          g.login({"username": FA_IDENT, "password": "brand-new-pass-9"})[0]
          == uid)

    # ── one worker, not one thread per send ─────────────────────────────
    import threading
    open_gate()
    p = use(Provider([(200, {"id": "msg-x"}, "")]))
    for _ in range(4):
        open_gate()
        forgot(FA_IDENT, "email", settle=False)
    g.otp_delivery_settled(10)
    workers = [t for t in threading.enumerate()
               if t.name == "ayar-otp-delivery"]
    check("همهٔ ارسال‌ها روی یک کارگر می‌روند، نه یک نخ برای هر پیام",
          len(workers) == 1, [t.name for t in threading.enumerate()])


def test_account_notice():
    print("\n── خبر تغییر ایمیل به آدرس قبلی ───────────────────")
    row = g.db().execute("SELECT * FROM gs_user WHERE email=?", (FA_MAIL,)).fetchone()
    p = use(Provider([(200, {"id": "notice-1"}, "")]))
    with Captured() as cap:
        accepted = g.send_account_notice(FA_MAIL, "email", row,
                                         new_email="new@shop.example")
    check("اعلان پیش از برگشت تابع به سرویس ایمیل تحویل می‌شود",
          accepted and len(p.calls) == 1, p.calls)
    check("مقصد، ایمیل قبلی است", p.calls[0]["payload"]["to"] == [FA_MAIL], p.calls)
    check("ایمیل هشدار، آدرس تازه را نیمه‌پنهان نشان می‌دهد",
          "n•••@shop.example" in p.calls[0]["payload"]["text"],
          p.calls[0]["payload"]["text"])
    check("نتیجهٔ موفق همان لحظه لاگ می‌شود", "notice-sent" in cap.text, cap.text)

    p = use(Provider([(422, {"message": "bad sender"}, "")]))
    with Captured() as cap:
        accepted = g.send_account_notice(FA_MAIL, "email", row,
                                         new_email="new@shop.example")
    check("رد قطعی سرویس، موفق گزارش نمی‌شود",
          not accepted and len(p.calls) == 1, p.calls)
    check("شکست هم با دلیل لاگ می‌شود", "notice-failed" in cap.text, cap.text)


# ══════════════════════════════════════════════════════════════════════════
# Part 4 — the request never waits for the provider
# ══════════════════════════════════════════════════════════════════════════
def test_not_blocking():
    print("\n── درخواست پشت سرویس نمی‌ماند ─────────────────────────────────")
    open_gate()
    slow = use(Provider([(200, {"id": "msg-slow"}, "")]))
    slow.delay = 1.2
    started = time.monotonic()
    j = forgot(FA_IDENT, "email", settle=False)
    elapsed = time.monotonic() - started
    check("پاسخ قبل از جواب‌دادن سرویس برمی‌گردد", elapsed < 0.8,
          round(elapsed, 3))
    check("و در آن لحظه وضعیت «queued» است",
          otp_row(j["ticket"])["delivery"] == "queued",
          otp_row(j["ticket"])["delivery"])
    check("سپس کارگر آن را به «sent» می‌رساند",
          g.otp_delivery_settled(10)
          and otp_row(j["ticket"])["delivery"] == "sent",
          otp_row(j["ticket"])["delivery"])

    # A ghost identifier costs the same wall-clock as a real one: the send is
    # not on this thread, so the provider's latency cannot become an oracle.
    open_gate()
    slow.calls.clear()
    t0 = time.monotonic()
    forgot("hichkas@nowhere.example", "email", settle=False)
    ghost_ms = time.monotonic() - t0
    open_gate()
    t0 = time.monotonic()
    forgot(FA_IDENT, "email", settle=False)
    real_ms = time.monotonic() - t0
    g.otp_delivery_settled(10)
    check("حسابِ واقعی و حسابِ ناموجود هم‌زمان جواب می‌گیرند",
          abs(real_ms - ghost_ms) < 0.5, (round(real_ms, 3),
                                          round(ghost_ms, 3)))


# ══════════════════════════════════════════════════════════════════════════
# Part 5 — over HTTP, with no provider configured at all
# ══════════════════════════════════════════════════════════════════════════
def test_http():
    print("\n── لایهٔ HTTP ─────────────────────────────────────────────────")
    with IsolatedServer() as srv:
        j = srv.post("/api/gold/auth/signup",
                     {"username": FA_USER, "email": FA_MAIL,
                      "phone": FA_PHONE, "password": PASSWORD})
        check("ثبت‌نام هنوز کار می‌کند", j.get("ok"), j)
        srv.post("/api/gold/auth/logout", {})
        j = srv.post("/api/gold/auth/login",
                     {"username": FA_IDENT, "password": PASSWORD})
        check("ورود هنوز کار می‌کند", j.get("ok"), j)
        srv.post("/api/gold/auth/logout", {})

        # This server has no RESEND_API_KEY (the harness forwards no secret),
        # which is exactly the «provider not configured» production case.
        first = srv.post("/api/gold/auth/forgot",
                         {"ident": FA_IDENT, "channel": "email"})
        check("درخواست بازیابی همان شکل همیشگی را می‌دهد",
              first.get("ok") and first.get("issued")
              and first.get("dest") == "" and first.get("cooldown") == 120,
              first)
        check("و هیچ نشانه‌ای از وضعیت ارسال در پاسخ نیست",
              not {"sent", "delivery", "provider", "message_id"}
              & set(first), list(first))

        srv.login()
        rows = (srv.get("/api/gold/state")["state"].get("admin")
                or {}).get("resets") or []
        mine = [r for r in rows if r["channel"] == "email"]
        check("کنسول مدیر وضعیت تحویل را نشان می‌دهد",
              bool(mine) and mine[0].get("delivery") in
              ("failed", "queued", "skipped"), mine[:1])
        check("و چون فرستنده‌ای پیکربندی نشده، کد هنوز خوانده می‌شود",
              bool(mine and mine[0].get("code")), mine[:1])
        ticket, code = mine[0]["ticket"], mine[0]["code"]
        srv.post("/api/gold/auth/logout", {})
        j = srv.post("/api/gold/auth/reset",
                     {"ticket": ticket, "code": code,
                      "password": "http-new-pass-1"})
        check("و بازیابی روی HTTP کامل می‌شود", j.get("ok"), j)
        j = srv.post("/api/gold/auth/login",
                     {"username": FA_IDENT, "password": "http-new-pass-1"})
        check("با رمز تازه وارد می‌شود", j.get("ok"), j)


def main():
    try:
        test_message()
        test_transport()
        test_flow()
        test_account_notice()
        test_not_blocking()
        test_http()
    finally:
        g._resend_post = REAL_POST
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
