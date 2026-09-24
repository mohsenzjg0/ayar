#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Preparing a candidate must not change what the PUBLISHED build shows.

The 2026-09-13 incident: every version of عیار opens the same ledger file, so
a breaking data migration that ran at admin startup reached a real shop hours
before anything was published. The published build reads silver by the exact
unit `silver`; a migrated row stopped being silver to it and read as gold.

These tests hold the line that prevents a repeat:

  1. gate closed      — migration defers, not one byte moves
  2. no control plane — unreadable state reads as «not published»
  3. held / pending   — neither is «public»
  4. gate open        — the migration applies
  5. idempotent       — a second run changes nothing, ledger keeps one row
  6. rollback         — drop the ledger row, restore, re-run, no double scale
  7. customer view    — legacy quantities identical while a candidate waits
  8. owner isolation  — one shop's rows never move another shop's
  9. schema           — neither a deferred NOR an applied migration changes
                        the fingerprint a release image boots against
 10. atomic           — a migration that fails half-way leaves no trace
"""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

PASS = []


def check(label, condition, detail=None):
    if not condition:
        raise AssertionError("%s: %r" % (label, detail))
    PASS.append(label)
    print("  ✓ " + label)


def near(a, b, eps=1e-3):
    return abs(float(a) - float(b)) <= eps


def legacy_db():
    """A ledger as the published build wrote it: one `silver` book, pure grams."""
    f = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
    conn = sqlite3.connect(f.name)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE gs_meta (owner INTEGER NOT NULL DEFAULT 0, key TEXT NOT NULL,
            value TEXT NOT NULL, PRIMARY KEY(owner, key));
        CREATE TABLE gs_item (id INTEGER PRIMARY KEY, owner INTEGER NOT NULL DEFAULT 0,
            name TEXT NOT NULL, cls TEXT NOT NULL, unit TEXT DEFAULT '',
            purity REAL NOT NULL DEFAULT 0, weight REAL NOT NULL DEFAULT 0);
        CREATE TABLE gs_txn (id INTEGER PRIMARY KEY, owner INTEGER NOT NULL DEFAULT 0,
            item_id INTEGER DEFAULT NULL, kind TEXT NOT NULL DEFAULT 'sell',
            trade TEXT DEFAULT '', unit TEXT DEFAULT '',
            purity REAL NOT NULL DEFAULT 0, weight REAL NOT NULL DEFAULT 0,
            pend REAL NOT NULL DEFAULT 0);
    """)
    rows = [
        (1, 1, "ساچمه ۹۹۵", "silver", "silver", 995.0, 806.0),
        (2, 1, "نقره متفرقه", "silver", "silver", 925.0, 100.0),
        (3, 7, "نقره ۹۹۹", "silver", "silver", 999.0, 19.0),
        (4, 7, "قلم نقره", "silver", "silver", 0.0, 40.0),      # no assay anywhere
    ]
    conn.executemany("INSERT INTO gs_item(id,owner,name,cls,unit,purity,weight) "
                     "VALUES(?,?,?,?,?,?,?)", rows)
    conn.executemany("INSERT INTO gs_txn(id,owner,item_id,trade,unit,purity,weight,pend) "
                     "VALUES(?,?,?,?,?,?,?,?)", [
        (10, 1, 1, "silver", "silver", 995.0, 20.0, -19.9),     # pure grams
        (11, 7, 3, "silver", "silver", 999.0, 10.0, 0.0),
        (12, 7, None, "silver", "silver", 0.0, 5.0, -3.7),      # ambiguous
    ])
    conn.commit()
    return f.name, conn


def control_db(state):
    """A stand-in for the release control plane, in whatever state we need."""
    f = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
    c = sqlite3.connect(f.name)
    c.execute("CREATE TABLE update_state(id TEXT PRIMARY KEY, state TEXT NOT NULL)")
    if state:
        c.execute("INSERT INTO update_state(id,state) VALUES('silver_types',?)", (state,))
    c.commit()
    c.close()
    return f.name


def snapshot(conn):
    """Exactly what the published build keys on: the unit string, the assay,
    and the pure-gram quantity it derives from them."""
    out = {}
    for r in conn.execute("SELECT id,unit,purity,weight FROM gs_item ORDER BY id"):
        out["i%d" % r["id"]] = (r["unit"], r["purity"],
                                round(r["weight"] * (r["purity"] or 925) / 1000.0, 3))
    for r in conn.execute("SELECT id,unit,purity,pend FROM gs_txn ORDER BY id"):
        out["t%d" % r["id"]] = (r["unit"], r["purity"], r["pend"])
    return out


def record(conn):
    row = conn.execute("SELECT value FROM gs_meta WHERE owner=-1 "
                       "AND key='migration:silver_books_v3'").fetchone()
    return json.loads(row[0]) if row else None


def run():
    import gold_shop
    snapshots = tempfile.TemporaryDirectory(prefix="ayar-migration-snapshots-")
    os.environ["AYAR_MIGRATION_BACKUP_DIR"] = snapshots.name

    # ── 1. a candidate is prepared; nothing is published ────────────────────
    path, conn = legacy_db()
    before = snapshot(conn)
    os.environ.pop("AYAR_MIGRATION_GATE", None)
    os.environ.pop("AYAR_ISOLATED", None)
    os.environ["AYAR_RELEASE_DB"] = control_db("pending")

    res = gold_shop._migrate_silver_books(conn)
    conn.commit()
    check("۱. آپدیت منتشر نشده: میگریشن به تعویق افتاد",
          res["state"] == "deferred", res)
    check("۱. هیچ ردیفی تکان نخورد", snapshot(conn) == before)
    check("۱. هیچ رکورد میگریشنی نوشته نشد", record(conn) is None)

    # ── 2. the control plane cannot be read at all ──────────────────────────
    os.environ["AYAR_RELEASE_DB"] = "/nonexistent/control.sqlite"
    check("۲. کنترل‌پلین خوانده نشد ⇒ «منتشر نشده»",
          gold_shop.update_is_public("silver_types") is False)
    res = gold_shop._migrate_silver_books(conn)
    conn.commit()
    check("۲. باز هم به تعویق افتاد", res["state"] == "deferred", res)
    check("۲. داده دست‌نخورده", snapshot(conn) == before)

    # ── 3. «held» and «pending» are not «public» ────────────────────────────
    for state in ("held", "pending", None):
        os.environ["AYAR_RELEASE_DB"] = control_db(state)
        check("۳. وضعیت %r عمومی نیست" % (state or "بدون ردیف"),
              gold_shop.update_is_public("silver_types") is False)

    # ── 4. the customer view, while all that is true ────────────────────────
    check("۴. موجودی خالص ۹۹۵ برای نسخهٔ منتشرشده هنوز ۸۰۱٫۹۷ است",
          near(snapshot(conn)["i1"][2], 801.97), snapshot(conn)["i1"])
    check("۴. واحد هنوز دقیقاً «silver» است — نسخهٔ قدیمی آن را نقره می‌بیند",
          all(v[0] == "silver" for k, v in snapshot(conn).items()))

    # ── 5. Mohsen publishes ─────────────────────────────────────────────────
    os.environ["AYAR_RELEASE_DB"] = control_db("public")
    check("۵. آپدیت عمومی شد", gold_shop.update_is_public("silver_types") is True)
    res = gold_shop._migrate_silver_books(conn)
    conn.commit()
    check("۵. حالا میگریشن اجرا شد", res["state"] == "applied", res)

    after = snapshot(conn)
    check("۵. ۹۹۵ به دفتر خودش رفت", after["i1"][:2] == ("silver:995", 995.0), after["i1"])
    check("۵. ۹۲۵ به دفتر خودش رفت", after["i2"][:2] == ("silver:925", 925.0), after["i2"])
    check("۵. ۹۹۹ به دفتر ۹۹۹٫۹ رفت", after["i3"][:2] == ("silver:999.9", 999.9), after["i3"])
    check("۵. ردیف بدون عیار حدس زده نشد", after["i4"][:2] == ("silver", 0.0), after["i4"])
    check("۵. پند از گرم خالص به گرم واقعی رفت (یک بار)",
          near(after["t10"][2], -20.0), after["t10"])
    check("۵. تراکنش متصل، نوع جنس را به ارث برد",
          after["t11"][0] == "silver:999.9", after["t11"])
    check("۵. تراکنش مبهم دست‌نخورده و پندش ضرب نشد",
          after["t12"] == ("silver", 0.0, -3.7), after["t12"])
    amb = json.loads(conn.execute(
        "SELECT value FROM gs_meta WHERE owner=-1 AND key='silver_ambiguous_records'"
    ).fetchone()[0])
    check("۵. مبهم‌ها برای بررسی انسان ثبت شدند",
          [i["id"] for i in amb["items"]] == [4] and [t["id"] for t in amb["txns"]] == [12], amb)
    rec = record(conn)
    check("۵. رکورد میگریشن دقیقاً یک ردیف در gs_meta است",
          conn.execute("SELECT count(*) FROM gs_meta WHERE owner=-1 "
                       "AND key LIKE 'migration:%'").fetchone()[0] == 1, rec)
    check("۵. رکورد می‌گوید چند ردیف رفت و چند ردیف ماند",
          rec and rec["items"] == 3 and rec["txns"] == 2
          and rec["ambiguous_items"] == 1 and rec["ambiguous_txns"] == 1, rec)
    check("۵. عکس فوری قبل از میگریشن گرفته و در رکورد ثبت شد",
          rec and rec["backup"] and os.path.exists(rec["backup"]), rec)
    shot = sqlite3.connect(rec["backup"])
    shot.row_factory = sqlite3.Row
    check("۵. آن عکس دقیقاً دادهٔ قبل از میگریشن است", snapshot(shot) == before)
    shot.close()

    # ── 6. idempotency ──────────────────────────────────────────────────────
    res = gold_shop._migrate_silver_books(conn)
    conn.commit()
    check("۶. اجرای دوم: «قبلاً انجام شده»", res["state"] == "already", res)
    check("۶. رکورد اجرای اول بازنویسی نشد", record(conn) == rec, record(conn))
    check("۶. اجرای دوم هیچ‌چیز را عوض نکرد", snapshot(conn) == after)
    gold_shop._migrate_silver_books(conn)
    conn.commit()
    check("۶. پند دوباره ضرب نشد", near(snapshot(conn)["t10"][2], -20.0))

    # ── 7. rollback, then forward again ─────────────────────────────────────
    conn.execute("DELETE FROM gs_meta WHERE owner=-1 AND key IN "
                 "('migration:silver_books_v3','silver_types_v3')")
    conn.executemany("UPDATE gs_item SET unit=?,purity=? WHERE id=?",
                     [(before["i%d" % i][0], before["i%d" % i][1], i) for i in (1, 2, 3, 4)])
    conn.executemany("UPDATE gs_txn SET unit=?,purity=?,pend=? WHERE id=?",
                     [(before["t%d" % i][0], before["t%d" % i][1], before["t%d" % i][2], i)
                      for i in (10, 11, 12)])
    conn.commit()
    check("۷. برگشت کامل به وضعیت قبل", snapshot(conn) == before)
    gold_shop._migrate_silver_books(conn)
    conn.commit()
    check("۷. اجرای دوباره همان نتیجه را می‌دهد", snapshot(conn) == after)

    # ── 8. owner isolation ──────────────────────────────────────────────────
    owners = {r["id"]: r["owner"] for r in conn.execute("SELECT id,owner FROM gs_item")}
    check("۸. مالک هیچ ردیفی عوض نشد", owners == {1: 1, 2: 1, 3: 7, 4: 7}, owners)
    check("۸. ردیف‌های هر مالک فقط با عیار خودشان رفتند",
          snapshot(conn)["i1"][1] == 995.0 and snapshot(conn)["i3"][1] == 999.9)

    # ── 9. the schema fingerprint a release image boots against ─────────────
    # Every release image refuses to open a ledger whose sqlite_master digest
    # is not the one it was prepared against. On a copy of the live ledger the
    # first cut of the migration record — its own table — made the published
    # build exit on every restart. Deferred OR applied, the digest must hold.
    from ayar_web import schema_digest
    path2, conn2 = legacy_db()
    conn2.commit()
    before_digest = schema_digest(path2)
    os.environ["AYAR_RELEASE_DB"] = control_db("pending")
    res = gold_shop._migrate_silver_books(conn2)
    conn2.commit()
    check("۹. نسخهٔ منتشرنشده میگریشن را اجرا نکرد", res["state"] == "deferred", res)
    check("۹. اثر انگشت اسکیما بعد از تعویق همان است",
          schema_digest(path2) == before_digest)
    os.environ["AYAR_RELEASE_DB"] = control_db("public")
    res = gold_shop._migrate_silver_books(conn2)
    conn2.commit()
    check("۹. بعد از انتشار میگریشن اجرا شد", res["state"] == "applied", res)
    check("۹. و اثر انگشت اسکیما بعد از اجرای واقعی هم همان است",
          schema_digest(path2) == before_digest)
    check("۹. هیچ جدولی به دفتر اضافه نشد",
          conn2.execute("SELECT count(*) FROM sqlite_master WHERE name='gs_migration'"
                        ).fetchone()[0] == 0)
    gold_shop._migrate_silver_books(conn2)
    conn2.commit()
    check("۹. اجرای دوم هم اثر انگشت را عوض نکرد", schema_digest(path2) == before_digest)
    conn2.close()
    os.unlink(path2)

    # ── 10. atomic: a failure half-way leaves nothing behind ────────────────
    path3, conn3 = legacy_db()
    before3 = snapshot(conn3)
    real_mark = gold_shop._migration_mark

    def exploding_mark(*a, **k):
        raise RuntimeError("simulated crash after the rows were updated")

    gold_shop._migration_mark = exploding_mark
    try:
        out = gold_shop._apply_data_migrations(conn3)
    finally:
        gold_shop._migration_mark = real_mark
    check("۱۰. خطای وسط کار گزارش شد", out["silver_books_v3"]["state"] == "error", out)
    check("۱۰. هیچ ردیفی نیمه‌کاره نماند", snapshot(conn3) == before3)
    check("۱۰. هیچ رکورد یا نشانی ثبت نشد",
          record(conn3) is None and not conn3.execute(
              "SELECT 1 FROM gs_meta WHERE owner=-1 AND key='silver_types_v3'").fetchone())
    out = gold_shop._apply_data_migrations(conn3)
    check("۱۰. اجرای بعدی کامل و درست انجام شد",
          out["silver_books_v3"]["state"] == "applied" and snapshot(conn3)["i1"][0] == "silver:995", out)
    conn3.close()
    os.unlink(path3)

    conn.close()
    os.unlink(path)
    print("\nهر %d بررسی جداسازی انتشار پاس شد." % len(PASS))


if __name__ == "__main__":
    run()
