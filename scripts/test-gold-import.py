#!/usr/bin/env python3
"""«ورود اطلاعات از برنامهٔ قبلی» — reading a rival program's backup.

Two halves.

The first reads the sample `Gold_1404-10-17_13-22.BAK` — a real SQL Server
native backup written by the Windows program a Mashhad shop kept its books in
— straight out of the parser, and checks the things that can only be checked
against a file whose answers are known: that the coin weights come out at
2.030 / 4.066 / 8.133 grams, that «طلا و سکه طلاساز» is the shop's name, and
above all that every one of the 561 account balances equals the sum of its own
10,545 document lines. That last one is the whole parser proving itself: page
layout, record format, null bitmap, float and money decoding and the
torn-page repair all have to be right at once for it to land.

The second half drives the real HTTP flow on an isolated server — begin,
chunked upload, analyze, preview, commit — as a browser would, and then reads
the ledger back to see that the balances arrived intact.

Run: python3 scripts/test-gold-import.py
"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _test_server_harness import IsolatedServer, gold_csrf   # noqa: E402

PASS, FAIL = [], []
# The sample is a real shop's book — 517 people, their phone numbers and what
# they owe — so it lives under data/ (git-ignored) and never in the repo. Put
# it at the path below, or name another one in GOLD_IMPORT_SAMPLE.
SAMPLE = os.environ.get("GOLD_IMPORT_SAMPLE") or str(
    pathlib.Path(__file__).resolve().parent.parent / "data" / "test-fixtures"
    / "gold-sample.bak")


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(("  ✓ " if ok else "  ✗ ") + name
          + ("" if ok else "  → %s" % (detail,)))
    return ok


# ══ half one: the parser against a file whose answers are known ═══════════

def parser_half():
    import gold_import as gi

    print("\n── خواندن فایل پشتیبان SQL Server ───────────────────────────")
    t0 = time.time()
    # Every sentence the parser says on its way through, recorded at the
    # source. The HTTP half below can only see whatever its poll happens to
    # CATCH — on a fast box the parse is over before three of them land — so
    # «the server narrates rather than spinning» is asserted here, where it is
    # a fact about the code and not about how quickly a loop ran.
    said = []
    plan = gi.analyze(SAMPLE, lambda m, pct: said.append(m))
    took = time.time() - t0
    pub = gi.public_plan(plan)

    check("پارسر در هر مرحله می‌گوید چه کار می‌کند", len(set(said)) >= 3,
          sorted(set(said))[:6])

    check("فایل به‌عنوان پشتیبان SQL Server شناخته شد",
          pub["container"] == "پشتیبان SQL Server", pub["container"])
    check("ساختار برنامهٔ طلافروشی شناخته شد",
          pub["profile"] == "gold_family", pub["profile"])
    check("اسم پایگاه داده بدون آشغالِ پدینگ خوانده شد",
          pub["database"] == "Gold", repr(pub["database"]))
    check("خواندن کل فایل زیر ۱۰ ثانیه طول کشید", took < 10, "%.1fs" % took)

    st = pub["stats"]
    check("هر ۵۶۱ حساب پیدا شد", st["accounts"] == 561, st)
    check("هر ۱۰۵۴۵ سند شمرده شد", st["documents"] == 10545, st)
    # The parser proving itself: balance == sum of its own lines, for all of
    # them. One wrong byte anywhere upstream and this stops being true.
    check("مانده‌ی هر ۵۶۱ حساب با جمع اسناد خودش خواند",
          st["checked"] == 561 and st["mismatched"] == 0, st)

    shop = pub["shop"]
    check("اسم مغازه از فایل در آمد", shop.get("name") == "طلا و سکه طلاساز",
          shop)
    check("تلفن و نشانی مغازه هم در آمد",
          bool(shop.get("phone")) and bool(shop.get("address")), shop)

    groups = {g["key"]: g for g in pub["groups"]}
    check("۵۱۷ مشتری جدا شد", groups["customers"]["count"] == 517,
          groups.get("customers", {}).get("count"))
    check("۲۳ حساب بانکی جدا شد", groups["banks"]["count"] == 23,
          groups.get("banks", {}).get("count"))
    check("۱۵ ستون خرج جدا شد", groups["expense"]["count"] == 15,
          groups.get("expense", {}).get("count"))
    check("۳ ستون درآمد جدا شد", groups["income"]["count"] == 3,
          groups.get("income", {}).get("count"))
    check("حساب‌های داخلی جدا نگه داشته شدند و پیش‌فرض خاموش‌اند",
          groups["internal"]["count"] == 3
          and groups["internal"]["default"] is False, groups.get("internal"))
    check("مشتری‌ها پیش‌فرض روشن‌اند",
          groups["customers"]["default"] is True, groups["customers"])

    # Coin weights are the one thing in this file with a right answer that
    # does not come from the file: a quarter is 2.030 g and a full is 8.133 g.
    coins = {c["name"]: c for c in plan["groups"]["coins"]}
    check("وزن سکهٔ ربع دقیقاً ۲٫۰۳ گرم خوانده شد",
          abs(coins["ربع زير"]["weight"] - 2.030) < 0.0005, coins.get("ربع زير"))
    check("وزن سکهٔ نیم دقیقاً ۴٫۰۶۶ گرم خوانده شد",
          abs(coins["نيم زير"]["weight"] - 4.066) < 0.0005, coins.get("نيم زير"))
    check("وزن سکهٔ تمام دقیقاً ۸٫۱۳۳ گرم خوانده شد",
          abs(coins["تمام زير"]["weight"] - 8.133) < 0.0005,
          coins.get("تمام زير"))
    # This table is not only coins: the shop keeps its bars (شمش، پارسیان) in
    # it too, each with its own عیار. All of them are counted goods with a
    # fixed weight per piece, which is exactly what عیار's coin row models —
    # so they all come over, and each keeps the purity it was defined with.
    check("عیار سکه‌های کلاسیک ۹۰۰ است",
          all(abs(coins[n]["purity"] - 900) < 1
              for n in ("ربع زير", "نيم زير", "تمام زير")), coins.get("ربع زير"))
    check("شمش‌ها عیار خودشان را نگه داشتند",
          any(abs(c["purity"] - 995) < 1 for c in coins.values())
          and any(abs(c["purity"] - 999.9) < 1 for c in coins.values()),
          sorted({c["purity"] for c in coins.values()}))
    check("عیار همه در بازهٔ ممکن است",
          all(700 <= c["purity"] <= 1000 for c in coins.values()),
          sorted({c["purity"] for c in coins.values()}))

    # The rate stamp is not imported; it is the evidence for the unit.
    check("واحد پول فایل «ریال» تشخیص داده شد",
          pub["unit"]["unit"] == "ریال" and pub["unit"]["confident"],
          pub["unit"])
    check("دلیل تشخیص واحد به کاربر گفته می‌شود",
          "نرخ" in pub["unit"]["why"], pub["unit"])

    # Persian text: nvarchar is UTF-16 and must survive the torn-page repair.
    names = [e["name"] for e in plan["groups"]["customers"]]
    check("اسم‌های فارسی سالم خوانده شدند",
          all(n and "�" not in n for n in names)
          and any("زاهدي" in n for n in names), names[:3])

    # A name repeated inside the source file is a real second account.
    dups = [n for n in names if names.count(n) > 1]
    check("حساب‌های هم‌نامِ داخل فایل حذف نشده‌اند",
          len(dups) >= 8, len(dups))

    check("هشدار «اسناد وارد نمی‌شوند» به کاربر داده می‌شود",
          any("سند" in w["text"] and "افتتاحیه" in w["text"]
              for w in pub["warnings"]), pub["warnings"])
    check("فایلِ سالم هیچ هشدار قرمزی ندارد",
          not any(w["bad"] for w in pub["warnings"])
          and pub["stats"]["complete"] is True, pub["stats"])
    check("پیش‌نمایش نمونهٔ ردیف‌ها را نشان می‌دهد",
          len(groups["customers"]["sample"]) == 6,
          len(groups["customers"]["sample"]))
    # The preview must never travel with five hundred names in it.
    check("فهرست کامل ردیف‌ها به مرورگر فرستاده نمی‌شود",
          len(json.dumps(pub, ensure_ascii=False)) < 40000,
          len(json.dumps(pub, ensure_ascii=False)))
    return plan


# ══ half one and a half: files that are not the happy one ════════════════

def robustness_half(tmp):
    """What a shop actually hands you: a zip, a wrong file, a damaged one.

    The damaged cases are the ones that matter. A backup that was cut short in
    transit still parses — a half-read table is a perfectly well-formed
    shorter table — so «it worked» is exactly what a naive importer would say
    while writing a third of somebody's book into their ledger. Both guards
    against that are checked here: the row count the file itself declares, and
    every balance re-added from its own document lines.
    """
    import gold_import as gi
    import random
    import sqlite3
    import zipfile

    print("\n── فایل‌هایی که همان فایلِ سالم نیستند ──────────────────────")
    whole = open(SAMPLE, "rb").read()

    def refuses(label, path):
        try:
            gi.analyze(path)
        except gi.ImportError_ as exc:
            return check(label, True) and str(exc)
        except Exception as exc:                        # noqa: BLE001
            check(label, False, "%s: %s" % (type(exc).__name__, exc))
            return ""
        check(label, False, "پذیرفته شد، در حالی که نباید")
        return ""

    z = os.path.join(tmp, "wrapped.zip")
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as f:
        f.write(SAMPLE, "Gold.BAK")
    pub = gi.public_plan(gi.analyze(z))
    check("پشتیبانِ زیپ‌شده هم خوانده می‌شود",
          pub["profile"] == "gold_family"
          and [g for g in pub["groups"] if g["key"] == "customers"][0]["count"] == 517,
          pub["profile"])

    with open(os.path.join(tmp, "notes.txt"), "w") as f:
        f.write("این یک فایل متنی است\n" * 400)
    refuses("فایل متنی رد می‌شود", os.path.join(tmp, "notes.txt"))

    open(os.path.join(tmp, "empty.bin"), "wb").close()
    refuses("فایل خالی رد می‌شود", os.path.join(tmp, "empty.bin"))

    with open(os.path.join(tmp, "noise.bin"), "wb") as f:
        f.write(os.urandom(2 * 1024 * 1024))
    refuses("دو مگابایت آشغال رد می‌شود", os.path.join(tmp, "noise.bin"))

    with open(os.path.join(tmp, "head.bak"), "wb") as f:
        f.write(whole[:6000])
    refuses("فقط سرصفحهٔ MTF رد می‌شود", os.path.join(tmp, "head.bak"))

    with zipfile.ZipFile(os.path.join(tmp, "junk.zip"), "w") as f:
        f.writestr("readme.txt", "hello")
    refuses("زیپِ بی‌ربط رد می‌شود", os.path.join(tmp, "junk.zip"))

    # …and the two that parse but must not pass silently.
    cut = os.path.join(tmp, "trunc.bak")
    with open(cut, "wb") as f:
        f.write(whole[:len(whole) // 3])
    pub = gi.public_plan(gi.analyze(cut))
    bad = [w for w in pub["warnings"] if w.get("bad")]
    check("پشتیبانِ بریده خوانده می‌شود ولی «ناقص» علامت می‌خورد",
          pub["stats"]["complete"] is False and len(bad) >= 1,
          (pub["stats"], len(bad)))
    check("به کاربر گفته می‌شود چند حساب از چند حساب خوانده شد",
          any("۵۶۱" in w["text"] and "۶۳" in w["text"] for w in bad),
          [w["text"][:60] for w in bad])

    broken = os.path.join(tmp, "corrupt.bak")
    b = bytearray(whole)
    random.seed(1)
    for _ in range(4000):
        b[random.randrange(20000, len(b))] ^= 0xFF
    with open(broken, "wb") as f:
        f.write(bytes(b))
    pub = gi.public_plan(gi.analyze(broken))
    check("فایلِ خط‌خورده از روی مقابلهٔ مانده‌ها لو می‌رود",
          pub["stats"]["mismatched"] > 0
          and any(w.get("bad") for w in pub["warnings"]),
          pub["stats"])

    # A ledger from a program nobody taught this importer about.
    other = os.path.join(tmp, "other.db")
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE moshtari(id INTEGER, name TEXT, r_bed REAL,"
                 " r_bes REAL, v_bed REAL, v_bes REAL)")
    for i in range(40):
        conn.execute("INSERT INTO moshtari VALUES(?,?,?,?,?,?)",
                     (i, "مشتری %d" % i, i * 1_000_000, 0, i * 1.5, 0))
    conn.commit()
    conn.close()
    pub = gi.public_plan(gi.analyze(other))
    rows = [g for g in pub["groups"] if g["key"] == "customers"]
    check("ساختار ناشناخته حدس زده می‌شود، نه رد",
          pub["profile"] == "generic" and rows and rows[0]["count"] == 40,
          pub["profile"])
    check("و صریحاً «حدس» نامیده می‌شود",
          any(w.get("bad") and "حدس" in w["text"] for w in pub["warnings"]),
          pub["warnings"])


# ══ half two: the real HTTP flow, as a browser walks it ═══════════════════

def http_half(plan):
    print("\n── همان کار از راه HTTP، مثل مرورگر ─────────────────────────")
    os.environ.pop("MOHSEN_BASE_DIR", None)
    with IsolatedServer() as srv:
        base = srv.base_url
        r = srv.post("/api/gold/auth/signup", {
            "username": "importer", "password": "hunter22222",
            "email": "importer@test.example", "phone": "09120000111",
            "display": "importer"})
        if not check("حساب تازه ساخته شد", r.get("ok") is True, r):
            return

        state = srv.get("/api/gold/state").get("state") or {}
        check("دفتر تازه خالی است و دکمهٔ ورود اطلاعات را می‌گیرد",
              state.get("record_count") == 0, state.get("record_count"))

        size = os.path.getsize(SAMPLE)
        r = srv.post("/api/gold/import/begin",
                     {"name": os.path.basename(SAMPLE), "size": size})
        if not check("بارگذاری شروع شد", r.get("ok") and r.get("id"), r):
            return
        iid, chunk = r["id"], r["chunk_size"]

        token = gold_csrf(srv.opener, base)
        sent, pieces = 0, 0
        t0 = time.time()
        with open(SAMPLE, "rb") as fh:
            while sent < size:
                blob = fh.read(chunk)
                if not blob:
                    break
                req = urllib.request.Request(
                    "%s/api/gold/import/chunk?id=%s&offset=%d" % (base, iid, sent),
                    data=blob, method="POST",
                    headers={"Content-Type": "application/octet-stream",
                             "X-CSRF-Token": token})
                with srv.opener.open(req) as resp:
                    j = json.loads(resp.read())
                if not j.get("ok"):
                    check("تکه‌های فایل پذیرفته شدند", False, j)
                    return
                sent = j["received"]
                pieces += 1
        check("فایل تکه‌تکه و کامل بالا رفت (%d تکه، %.1fs)" % (pieces, time.time()-t0),
              sent == size and pieces > 1, (sent, size, pieces))

        # A chunk that lands past the end of the file is a bug, not a retry.
        req = urllib.request.Request(
            "%s/api/gold/import/chunk?id=%s&offset=%d" % (base, iid, size),
            data=b"x" * 16, method="POST",
            headers={"Content-Type": "application/octet-stream",
                     "X-CSRF-Token": token})
        try:
            with srv.opener.open(req) as resp:
                over = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            over = json.loads(e.read())
        check("تکهٔ اضافه رد می‌شود", over.get("ok") is False, over)

        r = srv.post("/api/gold/import/analyze", {"id": iid})
        check("مرحلهٔ خواندن شروع شد", r.get("ok") is True, r)

        pub, seen = None, []
        for _ in range(200):
            st = srv.post("/api/gold/import/status", {"id": iid})
            if st.get("message"):
                seen.append(st["message"])
            if st.get("error"):
                check("خواندن فایل بدون خطا تمام شد", False, st["error"])
                return
            if st.get("stage") == "analyzed":
                pub = st.get("plan")
                break
            time.sleep(0.1)
        if not check("پیش‌نمایش از سرور رسید", bool(pub), seen[-3:]):
            return
        # What a 100ms poll can honestly promise: the server ANSWERED with a
        # sentence rather than a bare spinner, and the last thing it said was
        # that the file had been read. How MANY distinct sentences a poller
        # catches is a race — a fast parse is over in two of them — so the
        # count lives in `parser_half`, against the callback itself.
        check("سرور در حال خواندن هم حرف می‌زند", bool(seen), seen)
        check("و آخرین حرفش این است که فایل خوانده شد",
              seen and seen[-1] == "فایل خوانده شد.", seen[-2:])

        r = srv.post("/api/gold/import/commit", {
            "id": iid, "options": {
                "groups": ["customers", "banks", "expense", "income"],
                "to_toman": False, "shop": True}})
        check("مرحلهٔ ثبت شروع شد", r.get("ok") is True, r)

        report, state = None, None
        for _ in range(300):
            st = srv.post("/api/gold/import/status", {"id": iid})
            if st.get("error"):
                check("ثبت بدون خطا تمام شد", False, st["error"])
                return
            if st.get("stage") == "done":
                report, state = st.get("report"), st.get("state")
                break
            time.sleep(0.1)
        if not check("ثبت تمام شد", bool(report), "timeout"):
            return

        made = report.get("created") or {}
        check("۵۱۷ مشتری ثبت شد", made.get("مشتری") == 517, made)
        check("۲۳ حساب بانکی ثبت شد", made.get("حساب بانکی") == 23, made)
        check("۱۵ ستون خرج و ۳ ستون درآمد ثبت شد",
              made.get("ستون خرج") == 15 and made.get("ستون درآمد") == 3, made)
        check("هیچ ردیفی گم نشد", report.get("skipped") == 0
              and not report.get("errors"), report)
        check("هم‌نام‌ها با کد قدیمی از هم جدا شدند",
              report.get("renamed") == 9, report.get("renamed"))
        check("پاسخِ پایانی، دفتر تازه را هم با خودش می‌آورد",
              bool(state) and state.get("record_count", 0) > 1000,
              (state or {}).get("record_count"))

        # …and the numbers actually landed — every one of them, matched on the
        # code the row carried in the other program rather than on its name.
        # Names are not unique in that file (eight people share one), and a
        # name-keyed comparison would quietly compare two different accounts
        # and call it a pass.
        import re as _re
        cust = {}
        for c in state["customers"]:
            m = _re.search(r"کد در برنامهٔ قبلی: (\S+)", c.get("note") or "")
            if m:
                cust[m.group(1)] = c
        checked = wrong = 0
        misses = []
        for e in plan["groups"]["customers"]:
            got = cust.get(e["code"])
            if not got:
                misses.append(e["code"])
                continue
            checked += 1
            if abs((got["open_money"] or 0) - e["money"]) > 1 \
                    or abs((got["open_gold"] or 0) - e["gold"]) > 0.005:
                wrong += 1
                if len(misses) < 4:
                    misses.append((e["code"], e["money"], got["open_money"]))
        check("مانده‌ی هر ۵۱۷ مشتری، تک‌تک، همان چیزی است که در فایل بود",
              checked == 517 and wrong == 0, (checked, wrong, misses[:4]))

        opens = [t for t in (state.get("txns") or []) if t.get("kind") == "open"]
        check("برای هر مشتری یک «افتتاحیه» ساخته شد", len(opens) > 0,
              len(opens))
        check("اسم مغازه از فایل روی دفتر نشست",
              state["settings"]["shop_name"] == "طلا و سکه طلاساز",
              state["settings"].get("shop_name"))
        check("دفتر پر شده، پس دکمهٔ خانه دیگر نباید بیاید",
              state.get("record_count", 0) >= 10, state.get("record_count"))

        # A second import of the same file must not silently double the book.
        r = srv.post("/api/gold/import/begin",
                     {"name": "again.bak", "size": size})
        iid2 = r.get("id")
        with open(SAMPLE, "rb") as fh:
            off = 0
            while off < size:
                blob = fh.read(chunk)
                req = urllib.request.Request(
                    "%s/api/gold/import/chunk?id=%s&offset=%d" % (base, iid2, off),
                    data=blob, method="POST",
                    headers={"Content-Type": "application/octet-stream",
                             "X-CSRF-Token": token})
                with srv.opener.open(req) as resp:
                    off = json.loads(resp.read())["received"]
        srv.post("/api/gold/import/analyze", {"id": iid2})
        for _ in range(200):
            st = srv.post("/api/gold/import/status", {"id": iid2})
            if st.get("stage") in ("analyzed", "error"):
                break
            time.sleep(0.1)
        srv.post("/api/gold/import/commit", {
            "id": iid2, "options": {"groups": ["customers"], "to_toman": False}})
        rep2 = None
        for _ in range(300):
            st = srv.post("/api/gold/import/status", {"id": iid2})
            if st.get("stage") == "done":
                rep2 = st.get("report")
                break
            if st.get("error"):
                break
            time.sleep(0.1)
        check("همان فایل دوباره وارد نمی‌شود؛ همه‌شان «از قبل بود» می‌خورند",
              bool(rep2) and rep2.get("skipped", 0) > 500
              and not (rep2.get("created") or {}).get("مشتری"), rep2)

        # ── giving up half-way, and the ceilings ──────────────────────
        r = srv.post("/api/gold/import/begin", {"name": "half.bak",
                                                "size": size})
        iid3 = r.get("id")
        with open(SAMPLE, "rb") as fh:
            blob = fh.read(chunk)
        req = urllib.request.Request(
            "%s/api/gold/import/chunk?id=%s&offset=0" % (base, iid3),
            data=blob, method="POST",
            headers={"Content-Type": "application/octet-stream",
                     "X-CSRF-Token": token})
        with srv.opener.open(req) as resp:
            json.loads(resp.read())
        # …reading a file that has not finished arriving is refused outright.
        r = srv.post("/api/gold/import/analyze", {"id": iid3})
        check("فایل نیمه‌کاره خوانده نمی‌شود", r.get("ok") is False, r)
        held = pathlib.Path(srv.tmp_dir) / "data" / "gold-imports"
        before = sum(1 for _ in held.rglob("blob.bin"))
        r = srv.post("/api/gold/import/cancel", {"id": iid3})
        after = sum(1 for _ in held.rglob("blob.bin"))
        check("انصراف، بایت‌های نیمه‌فرستاده را از دیسک پاک می‌کند",
              r.get("ok") is True and after == before - 1, (before, after))
        r = srv.post("/api/gold/import/status", {"id": iid3})
        check("بعد از انصراف، آن بارگذاری دیگر وجود ندارد",
              r.get("stage") == "idle", r)

        r = srv.post("/api/gold/import/begin",
                     {"name": "huge.bak", "size": 900 * 1024 * 1024})
        check("فایل بزرگ‌تر از سقف رد می‌شود", r.get("ok") is False, r)
        r = srv.post("/api/gold/import/begin", {"name": "x", "size": 0})
        check("فایل با اندازهٔ صفر رد می‌شود", r.get("ok") is False, r)
        r = srv.post("/api/gold/import/chunk?id=../../etc&offset=0", {})
        check("شناسهٔ دستکاری‌شده رد می‌شود", r.get("ok") is False, r)
        r = srv.post("/api/gold/import/analyze", {"id": "0" * 32})
        check("شناسهٔ بی‌ربط رد می‌شود", r.get("ok") is False, r)

        # Somebody else's upload id must be worth nothing.
        r = srv.post("/api/gold/auth/signup", {
            "username": "stranger", "password": "hunter22222",
            "email": "s@test.example", "phone": "09120000222",
            "display": "s"})
        other = srv.post("/api/gold/import/status", {"id": iid})
        check("شناسهٔ بارگذاری یکی دیگر به کار غریبه نمی‌آید",
              other.get("stage") == "idle" and not other.get("plan"), other)


def main():
    if not os.path.exists(SAMPLE):
        print("نمونهٔ پشتیبان پیدا نشد: %s" % SAMPLE)
        print("مسیرش را در GOLD_IMPORT_SAMPLE بگذار.")
        return 2
    plan = parser_half()
    import tempfile
    with tempfile.TemporaryDirectory(prefix="gold-import-test-") as tmp:
        robustness_half(tmp)
    http_half(plan)
    print("\n" + "═" * 62)
    print("  قبول: %d    رد: %d" % (len(PASS), len(FAIL)))
    print("═" * 62)
    if FAIL:
        for f in FAIL:
            print("  ✗ " + f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
