#!/usr/bin/env python3
"""«ارسال تیکت» — what it stores, what it refuses, and what it costs.

A ticket is the one thing in عیار an ordinary account can create that lives
OUTSIDE its own ledger: a row in a shared table and a message through a paid
email provider. It shipped with no ceiling on either, so this suite is mostly
about the ceiling — and about the account's own address, which the form
offered to use and could never actually see.

Run: python3 scripts/test-gold-support-ticket.py
"""
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _test_server_harness import IsolatedServer, post_as   # noqa: E402

PASS, FAIL = [], []
PASSWORD = "Ticket-test-only-2026"


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)[:300]) if (detail and not cond) else ""))
    return bool(cond)


def seed(srv):
    env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir), GOLD_RATE_ONLINE="0")
    script = """
import gold_shop as g, json
uid = g.admin_create_user({'username':'keeper','password':%r,
    'email':'keeper@example.test','phone':'09120000001','plan':'pro',
    'display':'زرگری نمونه'})
print(json.dumps({'uid': uid}))
""" % PASSWORD
    out = subprocess.run([sys.executable, "-c", script], cwd="/opt/mohsen-app",
                         env=env, text=True, capture_output=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])["uid"]


def find_db(srv):
    """«عیار» keeps its own file — `data/gold-shop.sqlite`, never the system
    database (see `gold_shop.db`). Located by its TABLES rather than by name,
    so a rename does not silently point this suite at the wrong ledger."""
    for path in sorted((srv.tmp_dir / "data").rglob("*")):
        if not path.is_file() or path.suffix in (".sqlite-wal", ".sqlite-shm"):
            continue
        try:
            with sqlite3.connect("file:%s?mode=ro" % path, uri=True) as conn:
                names = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.DatabaseError:
            continue
        if "gs_ticket" in names:
            return path
    raise AssertionError("no database with gs_ticket under " + str(srv.tmp_dir))


def main():
    with IsolatedServer() as srv:
        uid = seed(srv)
        base = srv.base_url
        opener = srv.opener
        r = post_as(opener, base, "/api/gold/auth/login",
                    {"username": "keeper@example.test", "password": PASSWORD})
        check("ورود شاگرد مغازه", r.get("ok"), r)

        # ── the account's own address is in its own session ────────────────
        # «استفاده از ایمیل حساب» used to be offered and always disabled: the
        # session carried no address at all, so every shopkeeper was told
        # «(در حساب ثبت نشده)» whether they had given one or not.
        me = post_as(opener, base, "/api/gold/auth/me")
        check("نشست، ایمیل و موبایلِ خودِ حساب را دارد",
              (me.get("session") or {}).get("email") == "keeper@example.test"
              and (me.get("session") or {}).get("phone") == "09120000001",
              me.get("session"))

        # ── a ticket without a usable address goes nowhere ─────────────────
        for bad in ("", "   ", "keeper", "keeper@", "keeper@example", "a@b.c"[:5]):
            res = post_as(opener, base, "/api/gold/ticket",
                          {"message": "سوال تستی", "email": bad})
            if not check("ایمیل نامعتبر «%s» رد می‌شود" % (bad or "<خالی>"),
                         not res.get("ok"), res):
                break
        res = post_as(opener, base, "/api/gold/ticket",
                      {"message": "   ", "email": "keeper@example.test"})
        check("پیام خالی رد می‌شود", not res.get("ok"), res)

        # ── one good ticket ───────────────────────────────────────────────
        first = post_as(opener, base, "/api/gold/ticket",
                        {"category": "ارسال خطا", "message": "دکمهٔ ذخیره کار نمی‌کند",
                         "email": "someone.else@example.test"})
        check("تیکت درست ثبت می‌شود", first.get("ok"), first)
        # No RESEND_API_KEY in the harness, so nothing may leave this process.
        check("بدون کلید ایمیل، هیچ پیامی فرستاده نمی‌شود",
              (first.get("ticket") or {}).get("email_status") == "skipped:no-key",
              first.get("ticket"))

        db_path = find_db(srv)
        with sqlite3.connect(str(db_path)) as conn:
            rows = conn.execute(
                "SELECT owner,username,category,message,contact FROM gs_ticket"
            ).fetchall()
        check("و یک سطر برای همان حساب می‌نویسد",
              len(rows) == 1 and rows[0][0] == uid and rows[0][2] == "ارسال خطا"
              and rows[0][4] == "someone.else@example.test", rows)

        # ── the three ceilings ────────────────────────────────────────────
        again = post_as(opener, base, "/api/gold/ticket",
                        {"message": "یک چیز دیگر", "email": "keeper@example.test"})
        check("تیکت دوم در همان لحظه رد می‌شود", not again.get("ok"), again)

        def backdate(seconds):
            """Age every stored ticket by `seconds`, the way waiting would."""
            when = datetime.now(timezone.utc).astimezone()
            with sqlite3.connect(str(db_path)) as conn:
                for tid, stamp in conn.execute(
                        "SELECT id, created_at FROM gs_ticket").fetchall():
                    try:
                        was = datetime.fromisoformat(str(stamp))
                    except ValueError:
                        was = when
                    conn.execute("UPDATE gs_ticket SET created_at=? WHERE id=?",
                                 ((was - timedelta(seconds=seconds))
                                  .isoformat(timespec="seconds"), tid))
                conn.commit()

        backdate(120)
        same = post_as(opener, base, "/api/gold/ticket",
                       {"message": "دکمهٔ ذخیره کار نمی‌کند",
                        "email": "keeper@example.test"})
        check("همان متن، دوباره، رد می‌شود", not same.get("ok"), same)
        other = post_as(opener, base, "/api/gold/ticket",
                        {"message": "یک ایراد دیگر", "email": "keeper@example.test"})
        check("ولی متن تازه بعد از فاصله قبول می‌شود", other.get("ok"), other)

        # Fill the day. Each one is a different sentence and each one is aged
        # past the gap, so ONLY the daily ceiling can be what stops it.
        stopped_at = None
        for i in range(30):
            backdate(120)
            res = post_as(opener, base, "/api/gold/ticket",
                          {"message": "ایراد شمارهٔ %d" % i,
                           "email": "keeper@example.test"})
            if not res.get("ok"):
                stopped_at = i
                break
        with sqlite3.connect(str(db_path)) as conn:
            stored = conn.execute("SELECT COUNT(*) FROM gs_ticket").fetchone()[0]
        check("سقف روزانه جلوی پر شدن جدول را می‌گیرد",
              stopped_at is not None and stored == 20, (stopped_at, stored))

        # ── and it is per ACCOUNT, not global ─────────────────────────────
        env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir), GOLD_RATE_ONLINE="0")
        subprocess.run([sys.executable, "-c",
                        "import gold_shop as g;g.admin_create_user({'username':'second',"
                        "'password':%r,'email':'second@example.test',"
                        "'phone':'09120000002','plan':'pro'})" % PASSWORD],
                       cwd="/opt/mohsen-app", env=env, check=True,
                       capture_output=True)
        import http.cookiejar, urllib.request
        jar = http.cookiejar.CookieJar()
        second = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))
        post_as(second, base, "/api/gold/auth/login",
                {"username": "second@example.test", "password": PASSWORD})
        res = post_as(second, base, "/api/gold/ticket",
                      {"message": "مغازهٔ دیگری هستم", "email": "second@example.test"})
        check("سقف مالِ یک حساب است، نه همهٔ مغازه‌ها", res.get("ok"), res)

    print("\n" + "═" * 62)
    print("  قبول: %-6d رد: %d" % (len(PASS), len(FAIL)))
    for name in FAIL:
        print("   ✗ " + name)
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
