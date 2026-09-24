#!/usr/bin/env python3
"""scripts/gold-remove-demo-data.py removes the seed and ONLY the seed.

Six ledgers in a throwaway base, each a case the live database has or could
have:
  0   a real shop that never touched the button
  21  seeded, then used for real — its own customer, bank, sale, quote, name
  22  seeded, then one sale written ON a demo customer (a dependent)
  23  a real shop whose customer and bank merely share the seed's NAMES
  24  a real shop that typed ONE of the seed's masked numbers (ambiguous)
  25  seeded and never touched again

What is asserted is what Mohsen asked for: every invented row gone, every row a
person wrote byte-identical, nobody else's ledger touched — and the manifest
written before the delete is a complete undo.

Run: python3 scripts/test-gold-remove-demo-data.py
"""
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
TOOL = HERE / "gold-remove-demo-data.py"

BASE = pathlib.Path(tempfile.mkdtemp(prefix="gold-demo-purge-test-"))
for live in ("/opt/mohsen-app", "/app"):
    assert not (pathlib.Path(live).exists()
                and BASE.resolve() == pathlib.Path(live).resolve())
(BASE / "data").mkdir()
os.environ["MOHSEN_BASE_DIR"] = str(BASE)
os.environ["GOLD_RATE_ONLINE"] = "0"
os.environ["GOLD_REMINDER_OFF"] = "1"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import gold_shop as g            # noqa: E402
import gold_ai                   # noqa: E402
import _gold_demo_fixture as fx  # noqa: E402

DB = str(BASE / "data" / "gold-shop.sqlite")
assert g._db_path() == DB, g._db_path()

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name
          + ("" if cond else "  → %s" % (detail,)))


def tool(*args):
    p = subprocess.run([sys.executable, str(TOOL), "--db", DB] + list(args),
                       capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout, p.stderr


def plan(*extra):
    rc, out, err = tool("--json", *extra)
    assert rc == 0, err
    return json.loads(out)


def snapshot():
    c = sqlite3.connect(DB)
    out = {}
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                          "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        out[t] = sorted(repr(tuple(r)) for r in c.execute("SELECT * FROM %s" % t))
    c.close()
    return out


def rows_of(owner, table, where="1", args=()):
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    out = [dict(r) for r in c.execute(
        "SELECT * FROM %s WHERE owner=? AND %s ORDER BY rowid" % (table, where),
        (owner,) + tuple(args))]
    c.close()
    return out


def owned_rows(owner):
    """Every row of every owner-scoped table that belongs to `owner`."""
    c = sqlite3.connect(DB)
    out = {}
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                          "AND name LIKE 'gs_%' ORDER BY name"):
        if "owner" in [r[1] for r in c.execute("PRAGMA table_info(%s)" % t)]:
            out[t] = sorted(repr(tuple(r)) for r in c.execute(
                "SELECT * FROM %s WHERE owner=?" % t, (owner,)))
    c.close()
    return out


def tick():
    # created_at has one-second resolution; a person is never faster than this.
    time.sleep(1.2)


try:
    print("── building six ledgers")
    # 0: a real shop
    c0 = g.save_customer(0, {"name": "حسن آقا", "phone": "09120000000"})
    b0 = g.save_bank(0, {"name": "صندوق", "kind": "cash", "opening": 10_000_000})
    g.add_txn(0, {"kind": "money_in", "customer_id": c0, "bank_id": b0,
                  "total": 5_000_000, "title": "واقعی"})
    g.save_settings(0, {"shop_name": "طلافروشی حسن"})
    gold_ai._doc_put(0, "brief", g.today(), "d0", "خلاصهٔ واقعی", "m")

    # 21: seeded, then used for real
    fx.seed(21)
    tick()
    real_c = g.save_customer(21, {"name": "مشتری واقعی", "phone": "09351112233"})
    real_b = g.save_bank(21, {"name": "صادرات", "kind": "bank", "opening": 1_000})
    real_t = g.add_txn(21, {"kind": "money_in", "customer_id": real_c,
                            "bank_id": real_b, "total": 7_000_000,
                            "title": "دریافتی واقعی"})
    real_cat = g.save_cat(21, {"side": "expense", "name": "کرایهٔ واقعی"})
    g.add_txn(21, {"kind": "expense", "cat_id": real_cat, "bank_id": real_b,
                   "total": 300_000, "title": "خرج واقعی"})
    g.save_settings(21, {"shop_name": "زرگری واقعی"})
    coin_ids = [i["id"] for i in g.items(21) if i["cls"] == "coin"]
    # A later REAL quote that carried the demo coins forward, on another day.
    yesterday = "2000-01-02"
    g.save_rate(21, {"day": yesterday, "gram18": 99_000_000,
                     "coins": {"item:%d" % coin_ids[0]: 5, "emami": 7}})
    gold_ai._doc_put(21, "brief", g.today(), "d21", "دربارهٔ مغازهٔ نمونه", "m")
    real_rows_21 = {
        "gs_customer": rows_of(21, "gs_customer", "id=?", (real_c,)),
        "gs_bank": rows_of(21, "gs_bank", "id=?", (real_b,)),
        "gs_cat": rows_of(21, "gs_cat", "id=?", (real_cat,)),
        "gs_txn": rows_of(21, "gs_txn", "created_at>=(SELECT created_at FROM "
                          "gs_customer WHERE id=?)", (real_c,)),
    }

    # 22: seeded, then a sale on a demo customer
    fx.seed(22)
    tick()
    demo_c = [c["id"] for c in g.customer_balances(22) if c["name"] == "خانم موسوی"][0]
    bank22 = g.save_bank(22, {"name": "صندوق خودم", "kind": "cash"})
    cat22 = g.save_cat(22, {"side": "expense", "name": "خرج خودم"})
    dep_t = g.add_txn(22, {"kind": "money_in", "customer_id": demo_c,
                           "bank_id": bank22, "total": 1_000_000,
                           "title": "روی مشتری نمونه"})
    other_t = g.add_txn(22, {"kind": "expense", "cat_id": cat22,
                             "bank_id": bank22, "total": 50_000,
                             "title": "خرج مستقل"})

    # 23: real names that happen to match
    g.save_customer(23, {"name": "حاج رضایی", "phone": "09121234567"})
    g.save_bank(23, {"name": "ملت", "kind": "bank", "card": "6104337712345678"})

    # 24: one masked number typed by hand — ambiguous
    g.save_bank(24, {"name": "ملت", "kind": "bank", "card": "6104-****-4417"})
    g.save_customer(24, {"name": "کسی", "phone": "0912"})

    # 25: seeded, untouched
    tick()
    fx.seed(25)

    before = snapshot()
    untouched = {o: owned_rows(o) for o in (0, 23, 24)}

    print("── dry run")
    p = plan()
    by = {o["owner"]: o for o in p["owners"]}
    check("مغازهٔ واقعی و هم‌نام‌ها اصلاً نامزد نیستند",
          0 not in by and 23 not in by, sorted(by))
    check("یک نشانهٔ تنها مبهم است و دست نمی‌خورد",
          bool(by.get(24, {}).get("blocked")) and not by[24]["delete"], by.get(24))
    check("دفتری که روی نمونه نوشته شده بدون اجازه بسته می‌ماند",
          bool(by[22]["blocked"]) and [d["id"] for d in by[22]["dependents"]] == [dep_t],
          by[22])
    check("۲۱ و ۲۵ آمادهٔ پاک‌سازی‌اند",
          not by[21]["blocked"] and not by[25]["blocked"], (by[21]["blocked"], by[25]["blocked"]))
    check("سهم ۲۱: فقط ردیف‌های نمونه", real_t not in by[21]["delete"].get("gs_txn", [])
          and real_c not in by[21]["delete"]["gs_customer"]
          and real_cat not in by[21]["delete"]["gs_cat"]
          and len(by[21]["delete"]["gs_customer"]) == 5
          and len(by[21]["delete"]["gs_bank"]) == 3
          and len(by[21]["delete"]["gs_cat"]) == 8, by[21]["delete"])
    check("نام مغازه‌ای که عوض شده، مال مغازه است", "shop_name" not in by[21]["meta"],
          by[21]["meta"])
    check("نرخ واقعی می‌ماند و فقط کلید سکهٔ نمونه از آن می‌افتد",
          yesterday not in by[21]["rates_deleted"]
          and by[21]["rates_edited"] == [{"day": yesterday,
                                           "drop_keys": ["item:%d" % coin_ids[0]]}],
          (by[21]["rates_deleted"], by[21]["rates_edited"]))
    check("خلاصهٔ هوش مصنوعی دربارهٔ مغازهٔ نمونه هم می‌رود",
          by[21]["ai_docs"] and not by.get(0), by[21]["ai_docs"])
    check("اجرای آزمایشی چیزی را عوض نمی‌کند", snapshot() == before)

    print("── refusals")
    rc, out, err = tool("--apply", "--plan", "deadbeef", "--manifest",
                        str(BASE / "m.json"))
    check("طرح اشتباه رد می‌شود و هیچ‌چیز پاک نمی‌شود",
          rc != 0 and snapshot() == before and not (BASE / "m.json").exists(),
          (rc, err[-300:]))
    rc, out, err = tool("--apply", "--plan", p["digest"])
    check("بدون مانیفست اجرا نمی‌شود", rc != 0 and snapshot() == before, rc)

    print("── apply")
    pd = plan("--include-dependents")
    manifest = BASE / "manifest.json"
    rc, out, err = tool("--include-dependents", "--apply", "--plan", pd["digest"],
                        "--manifest", str(manifest))
    check("پاک‌سازی انجام شد", rc == 0, err[-2000:])
    after = snapshot()

    for t in ("gs_customer", "gs_bank", "gs_cat", "gs_txn"):
        check("ردیف‌های واقعی ۲۱ دست‌نخورده: " + t,
              all(r in rows_of(21, t) for r in real_rows_21[t]),
              (t, real_rows_21[t], rows_of(21, t)))
    check("۲۱ فقط ردیف‌های واقعی‌اش را دارد",
          [c["name"] for c in g.customer_balances(21)] == ["مشتری واقعی"]
          and [b["name"] for b in g.bank_balances(21)] == ["صادرات"]
          and not g.items(21), ([c["name"] for c in g.customer_balances(21)], g.items(21)))
    rate21 = {r["day"]: r for r in g.rates(21, 100)}
    check("نرخ واقعی ماند، بی کلید سکهٔ نمونه",
          list(rate21) == [yesterday]
          and rate21[yesterday]["coins"] == {"emami": 7}, rate21)
    check("نام واقعی مغازهٔ ۲۱ ماند", g.settings(21)["shop_name"] == "زرگری واقعی")
    check("۲۲: وابسته هم رفت، خرج مستقل ماند",
          [t["id"] for t in rows_of(22, "gs_txn")] == [other_t]
          and [b["id"] for b in rows_of(22, "gs_bank")] == [bank22]
          and [x["id"] for x in rows_of(22, "gs_cat")] == [cat22],
          [t["id"] for t in rows_of(22, "gs_txn")])
    check("۲۵ کاملاً خالی شد", g.is_empty(25) and not g.rates(25)
          and g.settings(25)["shop_name"] == g.DEFAULT_SETTINGS["shop_name"]
          and not rows_of(25, "gs_balance") and not rows_of(25, "gs_meta"),
          (g.record_count(25), rows_of(25, "gs_meta")))
    for o in (0, 23, 24):
        check("دفتر %d بایت‌به‌بایت همان است" % o, owned_rows(o) == untouched[o],
              o)
    c = sqlite3.connect(DB)
    for t in ("gs_user", "gs_otp", "gs_invite"):
        if t in before:
            check("جدول %s دست‌نخورده" % t, before[t] == after[t])
    fk = list(c.execute("PRAGMA foreign_key_check"))
    check("هیچ ردیفی به ردیف پاک‌شده اشاره نمی‌کند", fk == [], fk[:5])
    c.close()
    for o in (0, 21, 22, 23, 24, 25):
        try:
            snap = g.state(o)
            ok = isinstance(snap, dict) and "customers" in snap
        except Exception as e:  # noqa: BLE001
            ok, snap = False, repr(e)
        check("state() دفتر %d بعد از پاک‌سازی باز می‌شود" % o, ok, snap)

    print("── the manifest is a complete undo")
    m = json.loads(manifest.read_text())
    check("مانیفست همهٔ مالک‌ها را دارد",
          sorted(e["owner"] for e in m["owners"]) == [21, 22, 25], m["owners"])
    undo = BASE / "undo.sqlite"
    shutil.copy(DB, undo)
    for ext in ("-wal", "-shm"):
        if os.path.exists(DB + ext):
            shutil.copy(DB + ext, str(undo) + ext)
    u = sqlite3.connect(undo)

    def put(table, row, replace=False):
        cols = list(row)
        u.execute("INSERT %sINTO %s(%s) VALUES(%s)" % (
            "OR REPLACE " if replace else "", table, ",".join(cols),
            ",".join("?" * len(cols))), [row[k] for k in cols])

    for e in m["owners"]:
        for table, rows in e["rows"].items():
            for r in rows:
                put(table, r)
        for r in e["rates"]:
            put("gs_rate", r)
        for r in e["rates_edited_before"]:
            put("gs_rate", r, replace=True)
        for r in e["meta"]:
            put("gs_meta", r)
        for r in e["ai_docs"]:
            put("gs_ai_doc", r)
    u.commit()
    restored = {}
    for (t,) in u.execute("SELECT name FROM sqlite_master WHERE type='table' "
                          "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        restored[t] = sorted(repr(tuple(r)) for r in u.execute("SELECT * FROM %s" % t))
    u.close()
    diff = [t for t in before if before[t] != restored.get(t)]
    check("برگرداندن مانیفست دیتابیس را دقیقاً به قبل برمی‌گرداند", not diff, diff)

    print("── idempotent")
    p2 = plan("--include-dependents")
    check("اجرای دوباره چیزی برای پاک کردن پیدا نمی‌کند",
          all(o["blocked"] for o in p2["owners"]), p2["owners"])
finally:
    shutil.rmtree(BASE, ignore_errors=True)

print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
