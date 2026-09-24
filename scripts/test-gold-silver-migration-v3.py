#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression test suite for Ayar silver migration v3:
1. legacy unit="silver" + purity 925
2. legacy purity 995
3. legacy purity 999/999.9
4. empty unit + valid purity
5. ambiguous record without valid purity (never guess 999.9)
6. transaction linked to item inherits item type
7. re-running migration (idempotency)
8. repair corrupted data without touching new transactions
"""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

# The silver split is a BREAKING migration: it only runs once «مرکز انتشار»
# has published its update. This suite tests the migration itself, so it opens
# the gate explicitly — never by leaning on whatever the live release state
# happens to be. `test-gold-release-isolation.py` tests the gate.
os.environ["AYAR_MIGRATION_GATE"] = "open"
# The migration snapshots the ledger before it moves a row; keep those copies
# out of the real backup directory.
os.environ["AYAR_MIGRATION_BACKUP_DIR"] = tempfile.mkdtemp(prefix="ayar-migration-v3-")

PASS = []


def check(label, condition, detail=None):
    if not condition:
        raise AssertionError("%s: %r" % (label, detail))
    PASS.append(label)
    print("  ✓ " + label)


def near(a, b, eps=1e-3):
    return abs(float(a) - float(b)) <= eps


def create_legacy_db():
    f = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
    conn = sqlite3.connect(f.name)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE gs_meta (owner INTEGER NOT NULL DEFAULT 0, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(owner, key));
        CREATE TABLE gs_customer (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, phone TEXT DEFAULT '', open_money REAL NOT NULL DEFAULT 0, open_gold REAL NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT '');
        CREATE TABLE gs_bank (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'bank', opening REAL NOT NULL DEFAULT 0, balance REAL NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, is_cash INTEGER NOT NULL DEFAULT 0, card_pan TEXT DEFAULT '', card_holder TEXT DEFAULT '', account_no TEXT DEFAULT '', iban TEXT DEFAULT '', note TEXT DEFAULT '', created_at TEXT NOT NULL DEFAULT '');
        CREATE TABLE gs_cat (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, side TEXT NOT NULL DEFAULT 'expense', icon TEXT NOT NULL DEFAULT '🏷️', archived INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE gs_item (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, cls TEXT NOT NULL, code TEXT DEFAULT '', purity REAL NOT NULL DEFAULT 0, weight REAL NOT NULL DEFAULT 0, count REAL NOT NULL DEFAULT 0, wage_pct REAL NOT NULL DEFAULT 0, unit_price REAL NOT NULL DEFAULT 0, note TEXT DEFAULT '', archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT '', unit TEXT DEFAULT '', tag TEXT DEFAULT '', lab TEXT DEFAULT '', real750 REAL NOT NULL DEFAULT 0, cost750 REAL NOT NULL DEFAULT 0, coin_market TEXT DEFAULT NULL, measure_unit TEXT NOT NULL DEFAULT 'g', sale_wage_kind TEXT NOT NULL DEFAULT 'pct', sale_wage_val REAL NOT NULL DEFAULT 0, sale_profit_pct REAL NOT NULL DEFAULT 0, sale_vat_pct REAL NOT NULL DEFAULT 0, conditional INTEGER NOT NULL DEFAULT 0, folder_id INTEGER DEFAULT NULL);
        CREATE TABLE gs_txn (id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL DEFAULT 0, ts TEXT NOT NULL DEFAULT '', day TEXT NOT NULL, kind TEXT NOT NULL, customer_id INTEGER DEFAULT NULL, bank_id INTEGER DEFAULT NULL, cat_id INTEGER DEFAULT NULL, item_id INTEGER DEFAULT NULL, title TEXT DEFAULT '', money REAL NOT NULL DEFAULT 0, gold REAL NOT NULL DEFAULT 0, weight REAL NOT NULL DEFAULT 0, purity REAL NOT NULL DEFAULT 0, rate REAL NOT NULL DEFAULT 0, wage_kind TEXT NOT NULL DEFAULT 'pct', wage_val REAL NOT NULL DEFAULT 0, gold_value REAL NOT NULL DEFAULT 0, wage_amt REAL NOT NULL DEFAULT 0, profit_amt REAL NOT NULL DEFAULT 0, vat_amt REAL NOT NULL DEFAULT 0, total REAL NOT NULL DEFAULT 0, count REAL NOT NULL DEFAULT 0, note TEXT DEFAULT '', created_at TEXT NOT NULL DEFAULT '', unit TEXT DEFAULT '', pend REAL NOT NULL DEFAULT 0, trade TEXT DEFAULT '', delivered INTEGER NOT NULL DEFAULT 0, tag TEXT DEFAULT '', lab TEXT DEFAULT '', link TEXT DEFAULT '', peer_id INTEGER DEFAULT NULL, peer_label TEXT DEFAULT '', peer_kind TEXT DEFAULT '', mode TEXT DEFAULT '', profit_pct REAL NOT NULL DEFAULT 0, investment_settlement_id INTEGER DEFAULT NULL, purity_real REAL NOT NULL DEFAULT 0, draw750 REAL NOT NULL DEFAULT 0, draw_cost REAL NOT NULL DEFAULT 0, gem_item_id INTEGER DEFAULT NULL, gem_label TEXT DEFAULT '', gem_qty REAL NOT NULL DEFAULT 0, gem_unit TEXT DEFAULT '', gem_weight REAL NOT NULL DEFAULT 0, gem_unit_price REAL NOT NULL DEFAULT 0, gem_value REAL NOT NULL DEFAULT 0, source_invoice_id INTEGER DEFAULT NULL, client_ref TEXT DEFAULT '', mesghal REAL DEFAULT NULL, disc_pct REAL NOT NULL DEFAULT 0, disc_amt REAL NOT NULL DEFAULT 0, disc_val REAL NOT NULL DEFAULT 0, conditional INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE gs_rate (owner INTEGER NOT NULL DEFAULT 0, day TEXT NOT NULL, mesghal REAL NOT NULL DEFAULT 0, gram18 REAL NOT NULL DEFAULT 0, ounce REAL NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0, coins TEXT NOT NULL DEFAULT '{}', saved_at TEXT NOT NULL, currencies TEXT NOT NULL DEFAULT '{}', silver REAL NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'legacy', source_at TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '', PRIMARY KEY(owner, day));
    """)
    return f.name, conn


def test_silver_migration():
    path, conn = create_legacy_db()

    # 1. Legacy unit="silver" + purity 925
    conn.execute("INSERT INTO gs_item(id, owner, name, cls, unit, purity, weight) VALUES(1, 0, 'النگو نقره ۹۲۵', 'silver', 'silver', 925.0, 100.0)")
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, purity, weight, pend) VALUES(1, 0, '2026-09-01', 'sell', 'silver', 'silver', 925.0, 50.0, -46.25)")

    # 2. Legacy purity 995
    conn.execute("INSERT INTO gs_item(id, owner, name, cls, unit, purity, weight) VALUES(2, 0, 'ساچمه ۹۹۵', 'silver', 'silver', 995.0, 200.0)")
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, purity, weight, pend) VALUES(2, 0, '2026-09-02', 'sell', 'silver', 'silver', 995.0, 20.0, -19.9)")

    # 3. Legacy purity 999 / 999.9
    conn.execute("INSERT INTO gs_item(id, owner, name, cls, unit, purity, weight) VALUES(3, 0, 'شمش ۹۹۹', 'silver', 'silver', 999.0, 50.0)")
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, purity, weight, pend) VALUES(3, 0, '2026-09-03', 'sell', 'silver', 'silver', 999.9, 10.0, -10.0)")

    # 4. Empty unit + valid purity
    conn.execute("INSERT INTO gs_item(id, owner, name, cls, unit, purity, weight) VALUES(4, 0, 'سرویس نقره کارگاهی', 'silver', '', 925.0, 340.0)")
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, purity, weight, pend) VALUES(4, 0, '2026-09-04', 'sell', 'silver', '', 925.0, 15.0, 0.0)")

    # 5. Ambiguous record without valid purity (never guess 999.9)
    conn.execute("INSERT INTO gs_item(id, owner, name, cls, unit, purity, weight) VALUES(5, 0, 'نقره قدیمی بدون مشخصات', 'silver', 'silver', 0.0, 30.0)")
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, purity, weight, pend) VALUES(5, 0, '2026-09-05', 'sell', 'silver', 'silver', 0.0, 10.0, -10.0)")

    # 6. Transaction linked to item inherits item type
    conn.execute("INSERT INTO gs_item(id, owner, name, cls, unit, purity, weight) VALUES(6, 0, 'نقره ۹۹۵ سوئیسی', 'silver', 'silver', 995.0, 84.06)")
    # Txn linked to item 6, but having empty/zero purity
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, item_id, purity, weight, pend) VALUES(6, 0, '2026-09-06', 'buy', 'silver', 'silver', 6, 0.0, 10.0, 0.0)")

    # Non-silver transactions (should never be touched)
    conn.execute("INSERT INTO gs_item(id, owner, name, cls, unit, purity, weight) VALUES(100, 0, 'طلای ۱۸ عیار', 'gold', '', 750.0, 20.0)")
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, item_id, purity, weight, money) VALUES(100, 0, '2026-09-07', 'buy', 'gold', '', 100, 750.0, 5.0, -50000000)")

    conn.commit()

    # Import gold_shop and run _migrate
    import gold_shop
    gold_shop._migrate(conn)
    conn.commit()

    # Verify 1: legacy 925
    r_item1 = dict(conn.execute("SELECT * FROM gs_item WHERE id=1").fetchone())
    check("1. آیتم ۹۲۵ به silver:925 تبدیل شد", r_item1["unit"] == "silver:925" and r_item1["purity"] == 925.0, r_item1)
    r_txn1 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=1").fetchone())
    check("1. تراکنش ۹۲۵ به silver:925 تبدیل شد", r_txn1["unit"] == "silver:925" and r_txn1["purity"] == 925.0, r_txn1)
    check("1. پند تراکنش ۹۲۵ به گرم واقعی تبدیل شد (-50.0)", near(r_txn1["pend"], -50.0), r_txn1["pend"])

    # Verify 2: legacy 995
    r_item2 = dict(conn.execute("SELECT * FROM gs_item WHERE id=2").fetchone())
    check("2. آیتم ۹۹۵ به silver:995 تبدیل شد", r_item2["unit"] == "silver:995" and r_item2["purity"] == 995.0, r_item2)
    r_txn2 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=2").fetchone())
    check("2. تراکنش ۹۹۵ به silver:995 تبدیل شد", r_txn2["unit"] == "silver:995" and r_txn2["purity"] == 995.0, r_txn2)
    check("2. پند تراکنش ۹۹۵ به گرم واقعی تبدیل شد (-20.0)", near(r_txn2["pend"], -20.0), r_txn2["pend"])

    # Verify 3: legacy 999 / 999.9
    r_item3 = dict(conn.execute("SELECT * FROM gs_item WHERE id=3").fetchone())
    check("3. آیتم ۹۹۹ به silver:999.9 تبدیل شد", r_item3["unit"] == "silver:999.9" and r_item3["purity"] == 999.9, r_item3)
    r_txn3 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=3").fetchone())
    check("3. تراکنش ۹۹۹ به silver:999.9 تبدیل شد", r_txn3["unit"] == "silver:999.9" and r_txn3["purity"] == 999.9, r_txn3)
    check("3. پند تراکنش ۹۹۹ دست‌نخورده یا در اندازه واقعی است", near(r_txn3["pend"], -10.0, eps=0.01), r_txn3["pend"])

    # Verify 4: empty unit + valid purity
    r_item4 = dict(conn.execute("SELECT * FROM gs_item WHERE id=4").fetchone())
    check("4. آیتم با unit خالی به silver:925 تبدیل شد", r_item4["unit"] == "silver:925" and r_item4["purity"] == 925.0, r_item4)
    r_txn4 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=4").fetchone())
    check("4. تراکنش با unit خالی به silver:925 تبدیل شد", r_txn4["unit"] == "silver:925" and r_txn4["purity"] == 925.0, r_txn4)

    # Verify 5: ambiguous record without valid purity
    r_item5 = dict(conn.execute("SELECT * FROM gs_item WHERE id=5").fetchone())
    check("5. آیتم مبهم به 999.9 تبدیل نشد و دست‌نخورده ماند", r_item5["unit"] == "silver" and r_item5["purity"] == 0.0, r_item5)
    r_txn5 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=5").fetchone())
    check("5. تراکنش مبهم به 999.9 تبدیل نشد و دست‌نخورده ماند", r_txn5["unit"] == "silver" and r_txn5["purity"] == 0.0, r_txn5)
    check("5. پند تراکنش مبهم ضرب نشد و دست‌نخورده ماند", r_txn5["pend"] == -10.0, r_txn5["pend"])

    # Check ambiguous metadata was recorded
    ambig_row = conn.execute("SELECT value FROM gs_meta WHERE owner=-1 AND key='silver_ambiguous_records'").fetchone()
    check("5. رکوردهای مبهم در gs_meta ثبت شدند", ambig_row is not None, ambig_row)
    if ambig_row:
        data = json.loads(ambig_row["value"])
        item_ids = [i["id"] for i in data.get("items", [])]
        txn_ids = [t["id"] for t in data.get("txns", [])]
        check("5. آیتم ۵ در لیست مبهم‌هاست", 5 in item_ids, item_ids)
        check("5. تراکنش ۵ در لیست مبهم‌هاست", 5 in txn_ids, txn_ids)

    # Verify 6: transaction linked to item inherits item type
    r_item6 = dict(conn.execute("SELECT * FROM gs_item WHERE id=6").fetchone())
    check("6. آیتم ۶ به silver:995 تبدیل شد", r_item6["unit"] == "silver:995" and r_item6["purity"] == 995.0, r_item6)
    r_txn6 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=6").fetchone())
    check("6. تراکنش ۶ متصل به آیتم ۶ نوع silver:995 را به ارث برد", r_txn6["unit"] == "silver:995" and r_txn6["purity"] == 995.0, r_txn6)

    # Verify non-silver transactions were untouched
    r_item100 = dict(conn.execute("SELECT * FROM gs_item WHERE id=100").fetchone())
    r_txn100 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=100").fetchone())
    check("آیتم غیرنقره دست‌نخورده ماند", r_item100["cls"] == "gold" and r_item100["purity"] == 750.0, r_item100)
    check("تراکنش غیرنقره دست‌نخورده ماند", r_txn100["trade"] == "gold" and r_txn100["money"] == -50000000, r_txn100)

    # 7. Re-running migration (Idempotency)
    # Remove silver_types_v3 from gs_meta to force re-running the migration logic itself!
    conn.execute("DELETE FROM gs_meta WHERE owner=-1 AND key='silver_types_v3'")
    conn.execute("DELETE FROM gs_meta WHERE owner=-1 AND key='migration:silver_books_v3'")
    conn.commit()

    gold_shop._migrate(conn)
    conn.commit()

    r_txn1_again = dict(conn.execute("SELECT * FROM gs_txn WHERE id=1").fetchone())
    check("7. اجرای مجدد: پند تراکنش ۱ دوباره ضرب نشد", near(r_txn1_again["pend"], -50.0), r_txn1_again["pend"])
    r_txn2_again = dict(conn.execute("SELECT * FROM gs_txn WHERE id=2").fetchone())
    check("7. اجرای مجدد: پند تراکنش ۲ دوباره ضرب نشد", near(r_txn2_again["pend"], -20.0), r_txn2_again["pend"])
    r_item1_again = dict(conn.execute("SELECT * FROM gs_item WHERE id=1").fetchone())
    check("7. اجرای مجدد: آیتم ۱ بدون تغییر ماند", r_item1_again["unit"] == "silver:925", r_item1_again)

    # 8. Repair corrupted data without touching new transactions
    # Simulate corrupted data from v2:
    conn.execute("UPDATE gs_item SET unit='silver:999.9', purity=999.9 WHERE id=2") # was 995 named 'ساچمه ۹۹۵'
    conn.execute("UPDATE gs_txn SET unit='silver:999.9', purity=999.9 WHERE id=2")
    # v2 always left its own marker behind; the corrective sweep fires only
    # where that fingerprint is present, so the simulation carries it too.
    conn.execute("INSERT OR REPLACE INTO gs_meta(owner,key,value) VALUES(-1,'silver_types_v2','true')")
    # Add a brand new transaction (created after v2)
    conn.execute("INSERT INTO gs_txn(id, owner, day, kind, trade, unit, purity, weight, money) VALUES(500, 0, '2026-09-13', 'buy', 'gold', '', 750.0, 3.0, -30000000)")
    conn.execute("DELETE FROM gs_meta WHERE owner=-1 AND key='silver_types_v3'")
    conn.execute("DELETE FROM gs_meta WHERE owner=-1 AND key='migration:silver_books_v3'")
    conn.commit()

    gold_shop._migrate(conn)
    conn.commit()

    r_item2_repaired = dict(conn.execute("SELECT * FROM gs_item WHERE id=2").fetchone())
    check("8. داده خراب نقره ۹۹۵ ترمیم شد و به silver:995 برگشت", r_item2_repaired["unit"] == "silver:995" and r_item2_repaired["purity"] == 995.0, r_item2_repaired)
    r_txn500 = dict(conn.execute("SELECT * FROM gs_txn WHERE id=500").fetchone())
    check("8. تراکنش جدید بعد از میگریشن کاملاً سالم و دست‌نخورده است", r_txn500["trade"] == "gold" and r_txn500["money"] == -30000000, r_txn500)

    conn.close()
    os.unlink(path)
    print(f"\nتمامی {len(PASS)} تست رگرسیون با موفقیت پاس شدند.")


if __name__ == "__main__":
    test_silver_migration()
