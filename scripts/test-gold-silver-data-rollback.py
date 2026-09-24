#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A code rollback after the silver migration needs a DATA rollback first.

Real gold_shop migration, real release store, real restore tool, one
temporary ledger. Proves the whole loop:

  A. clean      — migrate → rollback refused → tool restores from the
                  snapshot the migration recorded → refusal lifts → rollback
  B. new writes — a row written on a book AFTER the migration has no legacy
                  original: the tool refuses and writes nothing, and the
                  release centre keeps refusing
  C. edited     — a migrated row edited since the snapshot: same refusal
"""
import importlib.util
import io
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
from contextlib import redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ayar_releases as r  # noqa: E402

spec = importlib.util.spec_from_file_location("restore", ROOT / "scripts/restore-live-silver-legacy.py")
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)

PASS = []
A, B = "sha256:" + "a" * 64, "sha256:" + "b" * 64
ADMIN = {"actor_id": 9, "owner": 0, "admin": True, "viewing": None}


def check(label, cond, detail=None):
    if not cond:
        raise AssertionError("%s: %r" % (label, detail))
    PASS.append(label)
    print("  ✓ " + label)


def ledger(dirpath):
    path = os.path.join(dirpath, "gold-shop.sqlite")
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE gs_meta(owner INTEGER NOT NULL DEFAULT 0, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(owner,key));
        CREATE TABLE gs_item(id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, name TEXT NOT NULL, cls TEXT NOT NULL,
            unit TEXT DEFAULT '', purity REAL DEFAULT 0, weight REAL DEFAULT 0, count REAL DEFAULT 0,
            unit_price REAL DEFAULT 0, created_at TEXT DEFAULT '');
        CREATE TABLE gs_txn(id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, ts TEXT DEFAULT '', kind TEXT DEFAULT 'sell',
            trade TEXT DEFAULT '', item_id INTEGER, unit TEXT DEFAULT '', purity REAL DEFAULT 0, weight REAL DEFAULT 0,
            pend REAL DEFAULT 0, money REAL DEFAULT 0, rate REAL DEFAULT 0, total REAL DEFAULT 0);
    """)
    c.executemany("INSERT INTO gs_item(id,owner,name,cls,unit,purity,weight,created_at) VALUES(?,?,?,?,?,?,?,?)", [
        (52, 1, "ساچمه ۹۹۵", "silver", "silver", 995.0, 806.0, "2026-09-01"),
        (53, 1, "نقره متفرقه", "silver", "silver", 925.0, 100.0, "2026-09-01"),
        (269, 15, "نقره ۹۹۹", "silver", "silver", 999.0, 19.0, "2026-09-01")])
    c.executemany("INSERT INTO gs_txn(id,owner,ts,trade,item_id,unit,purity,weight,pend,money,rate,total) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", [
        (2638, 1, "2026-09-05", "silver", 52, "silver", 995.0, 20.0, -19.9, 9600000, 480000, 9600000)])
    c.commit()
    c.close()
    return path


def rows(path):
    c = sqlite3.connect(path)
    out = (c.execute("SELECT id,unit,purity,weight FROM gs_item ORDER BY id").fetchall(),
           c.execute("SELECT id,unit,purity,pend FROM gs_txn ORDER BY id").fetchall(),
           c.execute("SELECT key FROM gs_meta WHERE owner=-1 ORDER BY key").fetchall())
    c.close()
    return out


def published_store(dirpath, ledger_path):
    store = r.Store(os.path.join(dirpath, "control.sqlite"), ledger=ledger_path)
    store.initialize()
    full = r.registry()
    store.register(A, 3101, "قدیمی", {k: v for k, v in full.items() if k != "silver_types"},
                   {"passed": True}, True)
    store.register(B, 3102, "تازه", full, {"passed": True})
    store.change(ADMIN, "publish", B, store.snapshot()["revision"])
    return store


def migrate(ledger_path):
    import gold_shop
    conn = sqlite3.connect(ledger_path)
    conn.row_factory = sqlite3.Row
    out = gold_shop._apply_data_migrations(conn)["silver_books_v3"]
    conn.close()
    return out


def tool(*argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = restore.main(list(argv))
    return code, buf.getvalue()


def refused(store):
    try:
        store.change(ADMIN, "stop", B, store.snapshot()["revision"])
    except r.ReleaseError:
        return True
    return False


def scenario_clean(tmp):
    print("── A. پاک: میگریشن → بازگشت مسدود → برگرداندن داده → بازگشت ──")
    lg = ledger(tmp)
    before = rows(lg)
    store = published_store(tmp, lg)
    res = migrate(lg)
    check("A. میگریشن اجرا شد و عکس فوری ثبت کرد", res["state"] == "applied" and os.path.exists(res["backup"]), res)
    check("A. بازگشت کد مسدود است", refused(store))
    code, out = tool("--ledger", lg, "--backup-dir", tmp)
    check("A. اجرای آزمایشی بدون --reference عکس ثبت‌شده را پیدا کرد و چیزی ننوشت",
          code == 0 and res["backup"] in out and rows(lg) != before, out[-300:])
    code, out = tool("--ledger", lg, "--backup-dir", tmp, "--apply")
    check("A. برگرداندن داده موفق بود", code == 0, out[-400:])
    check("A. داده دقیقاً همان قبل از میگریشن است — نشان‌ها هم رفتند", rows(lg) == before, (rows(lg), before))
    check("A. حالا بازگشت کد مجاز است", not refused(store))
    check("A. مشتری روی نسخهٔ قدیمی است", store.snapshot()["stable"] == A)


def scenario_new_writes(tmp):
    print("── B. نوشتهٔ تازه بعد از میگریشن ──")
    lg = ledger(tmp)
    store = published_store(tmp, lg)
    migrate(lg)
    c = sqlite3.connect(lg)
    c.execute("INSERT INTO gs_txn(id,owner,ts,trade,item_id,unit,purity,weight,pend) "
              "VALUES(9001,1,'2026-09-14','silver',53,'silver:925',925,5,-5)")
    c.commit()
    c.close()
    frozen = rows(lg)
    code, out = tool("--ledger", lg, "--backup-dir", tmp, "--apply")
    check("B. ابزار نپذیرفت", code == 3 and "9001" in out and "REFUSED" in out, out[-400:])
    check("B. هیچ چیزی ننوشت", rows(lg) == frozen)
    check("B. مرکز انتشار همچنان بازگشت را رد می‌کند", refused(store))


def scenario_edited(tmp):
    print("── C. ردیف ویرایش‌شده بعد از عکس فوری ──")
    lg = ledger(tmp)
    store = published_store(tmp, lg)
    migrate(lg)
    c = sqlite3.connect(lg)
    c.execute("UPDATE gs_item SET weight=810 WHERE id=52")
    c.commit()
    c.close()
    frozen = rows(lg)
    code, out = tool("--ledger", lg, "--backup-dir", tmp, "--apply")
    check("C. ابزار نپذیرفت", code == 3 and "edited since the snapshot (weight)" in out, out[-400:])
    check("C. هیچ چیزی ننوشت", rows(lg) == frozen)
    check("C. بازگشت همچنان مسدود است", refused(store))


def main():
    os.environ["AYAR_MIGRATION_GATE"] = "open"
    for fn in (scenario_clean, scenario_new_writes, scenario_edited):
        with tempfile.TemporaryDirectory(prefix="ayar-data-rollback-") as tmp:
            os.environ["AYAR_MIGRATION_BACKUP_DIR"] = tmp
            fn(tmp)
    print("\nهر %d بررسی برگرداندن داده پاس شد." % len(PASS))


if __name__ == "__main__":
    main()
