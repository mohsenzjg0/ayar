#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The official DATA rollback for «سه موجودی جدا برای نقره».

Once silver rows are on the 925/995/999.9 books, a build from before that
update reads them as GOLD — so «مرکز انتشار» refuses to move customers back
to such a build (see `ayar_releases.DATA_PROBES`). This tool is the one way to
lift that refusal, and it only does so when the result is genuinely readable
by the old build:

  • every value comes from a snapshot taken BEFORE the migration — by default
    the one the migration recorded in `gs_meta` itself — never from anything
    typed here;
  • a row whose weight, money, rate or timestamp moved since that snapshot has
    been edited by a person and is not the row the snapshot describes;
  • a row on a book that the snapshot does not contain was written AFTER the
    migration and has no legacy original.

If any live row falls in the last two groups the tool writes NOTHING and says
which rows. A partial restore would clear the marker while the old build still
misread those rows — exactly the state the release centre exists to prevent.
Inside the transaction it re-checks that no silver row is left on a book, and
rolls back if one is.

    restore-live-silver-legacy.py [--reference <backup.sqlite>] [--apply]
                                  [--ledger <gold-shop.sqlite>] [--backup-dir <dir>]

Without --apply it prints the plan and writes nothing.
"""
import argparse
import json
import os
import sqlite3
import sys
import time

LIVE = "/opt/mohsen-app/data/gold-shop.sqlite"
BACKUP_ROOT = "/root/mohsen-backups"
MIGRATION_KEY = "migration:silver_books_v3"
MARKERS = ("silver_types_v2", "silver_types_v3", "silver_ambiguous_records", MIGRATION_KEY)

ITEM_GUARD = ("name", "cls", "weight", "count", "unit_price", "created_at")
TXN_GUARD = ("kind", "trade", "item_id", "weight", "money", "rate", "total", "ts")


def ro(path):
    c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(path), uri=True)
    c.row_factory = sqlite3.Row
    return c


def silver_rows(conn):
    items = {r["id"]: r for r in conn.execute(
        "SELECT * FROM gs_item WHERE cls='silver' "
        "OR unit='silver' OR unit LIKE 'silver:%'")}
    txns = {r["id"]: r for r in conn.execute(
        "SELECT * FROM gs_txn WHERE trade='silver' "
        "OR unit='silver' OR unit LIKE 'silver:%'")}
    return items, txns


def same(a, b):
    if isinstance(a, str) or isinstance(b, str):
        return str(a or "") == str(b or "")
    return (a or 0) == (b or 0)


def plan(ref_rows, live_rows, guard, kind):
    todo, blocked, skipped = [], [], []
    for rid, live in sorted(live_rows.items()):
        on_book = str(live["unit"] or "").startswith("silver:")
        ref = ref_rows.get(rid)
        if ref is None:
            (blocked if on_book else skipped).append(
                (rid, "written after the snapshot"))
            continue
        moved = [f for f in guard if not same(ref[f], live[f])]
        if moved:
            (blocked if on_book else skipped).append(
                (rid, "edited since the snapshot (%s)" % ", ".join(moved)))
            continue
        want = {"unit": ref["unit"], "purity": ref["purity"]}
        if kind == "txn":
            want["pend"] = ref["pend"]
        have = {k: live[k] for k in want}
        if have == want:
            skipped.append((rid, "already legacy"))
            continue
        if str(ref["unit"] or "").startswith("silver:"):
            blocked.append((rid, "the snapshot itself is already on a book"))
            continue
        todo.append((rid, live["owner"], have, want))
    return todo, blocked, skipped


def markers(conn):
    return [r[0] for r in conn.execute(
        "SELECT key FROM gs_meta WHERE owner=-1 AND key IN (%s)"
        % ",".join("?" * len(MARKERS)), MARKERS)]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--reference")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--ledger", default=LIVE)
    ap.add_argument("--backup-dir", default=BACKUP_ROOT)
    args = ap.parse_args(argv)

    live_ro = ro(args.ledger)
    reference = args.reference
    if not reference:
        row = live_ro.execute("SELECT value FROM gs_meta WHERE owner=-1 AND key=?",
                              (MIGRATION_KEY,)).fetchone()
        record = json.loads(row[0]) if row else {}
        reference = record.get("backup") or ""
        if not reference:
            print("no --reference given and the migration record names no snapshot.")
            return 2
    if not os.path.exists(reference):
        print("reference snapshot not found: %s" % reference)
        return 2

    ref_items, ref_txns = silver_rows(ro(reference))
    live_items, live_txns = silver_rows(live_ro)
    item_todo, item_block, item_skip = plan(ref_items, live_items, ITEM_GUARD, "item")
    txn_todo, txn_block, txn_skip = plan(ref_txns, live_txns, TXN_GUARD, "txn")
    present = markers(live_ro)
    live_ro.close()

    print("reference : %s" % reference)
    print("ledger    : %s\n" % args.ledger)
    for label, todo, block, skip in (("ITEM", item_todo, item_block, item_skip),
                                     ("TXN", txn_todo, txn_block, txn_skip)):
        print("=== %s ===" % label)
        for rid, _owner, have, want in todo:
            print("  %-6s %s  ->  %s" % (rid, have, want))
        for rid, why in block:
            print("  %-6s BLOCK  %s" % (rid, why))
        for rid, why in skip:
            print("  %-6s skip   %s" % (rid, why))
        print()
    print("markers present: %s\n" % (", ".join(present) or "none"))

    if item_block or txn_block:
        print("REFUSED — %d row(s) on a silver book cannot be restored from this "
              "snapshot. Nothing was written, and the release centre keeps "
              "refusing the rollback." % (len(item_block) + len(txn_block)))
        return 3
    if not args.apply:
        print("dry run — nothing written. Re-run with --apply.")
        return 0
    if not (item_todo or txn_todo or present):
        print("nothing to do.")
        return 0

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out = os.path.join(args.backup_dir, "silver-legacy-restore-" + stamp)
    os.makedirs(out, exist_ok=True)
    dest = os.path.join(out, "gold-shop.pre-restore.sqlite")
    snap = sqlite3.connect(args.ledger)
    snap.execute("VACUUM INTO ?", (dest,))
    snap.close()
    print("backup written: %s" % dest)

    conn = sqlite3.connect(args.ledger, timeout=30, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for rid, owner, _have, want in item_todo:
            conn.execute("UPDATE gs_item SET unit=?,purity=? WHERE id=? AND owner=?",
                         (want["unit"], want["purity"], rid, owner))
        for rid, owner, _have, want in txn_todo:
            conn.execute("UPDATE gs_txn SET unit=?,purity=?,pend=? WHERE id=? AND owner=?",
                         (want["unit"], want["purity"], want["pend"], rid, owner))
        left = conn.execute(
            "SELECT (SELECT count(*) FROM gs_item WHERE unit LIKE 'silver:%') + "
            "(SELECT count(*) FROM gs_txn WHERE unit LIKE 'silver:%')").fetchone()[0]
        if left:
            raise RuntimeError("%d silver row(s) still on a book after restore" % left)
        # The ledger is legacy again: every marker of the new format goes, and
        # with them the release centre's refusal — which is the point.
        conn.execute("DELETE FROM gs_meta WHERE owner=-1 AND key IN (%s)"
                     % ",".join("?" * len(MARKERS)), MARKERS)
        conn.execute("COMMIT")
    except Exception as exc:
        conn.execute("ROLLBACK")
        print("ROLLED BACK — %s. Nothing changed." % exc)
        return 4
    finally:
        conn.close()
    print("applied: %d item(s), %d txn(s); markers cleared" % (len(item_todo), len(txn_todo)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
