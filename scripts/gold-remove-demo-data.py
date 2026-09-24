#!/usr/bin/env python3
"""Remove «داده نمونه» from every «عیار» ledger — and nothing else.

Until 2026-09-12 an empty ledger offered «پر کردن با داده نمونه»: one tap wrote
an invented shop (three banks, five customers, thirteen shelf rows, a month of
quotes, trades, cheques, a melt, a day-close and older بیلان stamps) into the
shopkeeper's REAL ledger. Mohsen removed the button and asked for every ledger
that ever used it to be cleaned, with one rule above all others: a row the
shopkeeper wrote must survive.

Nothing in the ledger marks a row as invented — the old seed made its rows with
the same functions a person uses, on purpose. So a demo row is recognised by
two facts that only the seed produces together:

1. **The fingerprint.** Its banks and customers carry MASKED card and phone
   numbers («6104-****-4417», «0912-***-1180») that no real shop types. An
   owner holding at least three of those five is a seeded ledger; one or two
   is reported as ambiguous and never touched.
2. **The burst.** The seed wrote everything in one go, and it could only run on
   an empty ledger. Every row whose own timestamp falls between the first
   fingerprinted row (less a two-second margin for the settings/rate stamp
   written just before it) and the last «بیلان نمونه» stamp — the very last
   statement the seed ever executed — is the seed's. Categories carry no
   timestamp and are matched by the seed's own names instead.

A row the shopkeeper wrote AFTER the seed but ON an invented row (a sale to
«حاج رضایی», a transfer between two demo customers) cannot outlive it. Such an
owner is BLOCKED and reported row by row; it is cleaned only when
`--include-dependents` says that decision was made — Mohsen made it for the
four rows found on 2026-09-12.

Dry run is the default. `--apply` needs the plan digest the dry run printed, so
what is deleted is exactly what was reviewed; if one row changed in between,
nothing happens. The apply writes a JSON manifest of every row it removes (full
contents) BEFORE deleting, holds the ledger's flock (the same lock the app and
every published web lane take), deletes inside one transaction with foreign-key
cascades OFF so nothing is removed that was not listed, verifies inside that
transaction that every other owner's rows are byte-identical and that no
surviving row points at a removed one, and only then commits.

Run INSIDE the main container, like scripts/gold-admin-account.py:
    docker exec mohsen-system python /host/opt/mohsen-app/scripts/gold-remove-demo-data.py
    docker exec mohsen-system python /host/opt/mohsen-app/scripts/gold-remove-demo-data.py \
        --include-dependents --apply --plan <digest> --manifest /app/data/<file>.json
`--db PATH` points it at a copy instead.
"""
import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

DEFAULT_DB = "/app/data/gold-shop.sqlite"

# The five masked numbers only the seed ever wrote: (table, name, column, value).
SIGNATURES = (
    ("gs_bank", "ملت", "card", "6104-****-4417"),
    ("gs_bank", "پاسارگاد", "card", "5022-****-9082"),
    ("gs_customer", "حاج رضایی", "phone", "0912-***-1180"),
    ("gs_customer", "کارگاه ونک", "phone", "0919-***-7702"),
    ("gs_customer", "خانم موسوی", "phone", "0935-***-4410"),
)
MIN_SIGNATURES = 3
BILAN_NOTE = "بیلان نمونه"
SHOP_NAME = "زرگری نمونه"
# Everything the seed wrote before its first bank: gs_meta, then one rate stamp.
LEAD_MARGIN = timedelta(seconds=2)
# A burst longer than this is not one tap on a button.
MAX_BURST = timedelta(minutes=5)
DEMO_CATS = (
    ("expense", "اجاره مغازه"), ("expense", "حقوق شاگرد"),
    ("expense", "بیمه و مالیات"), ("expense", "آب و برق و تلفن"),
    ("expense", "پذیرایی و متفرقه"),
    ("income", "اجرت ساخت"), ("income", "تعمیرات"), ("income", "فروش متفرقه"),
)
# Settings keys `save_rate` mirrors from the stamp it writes. They are the
# seed's only while they still hold that stamp's number; a later real quote
# overwrote them, and then they are the shop's.
MIRRORED_META = (("gram18", "gram18"), ("mesghal", "mesghal"),
                 ("silver_gram", "silver"))
# (table, timestamp column) for every owner-scoped table with a clock.
TIMED = (
    ("gs_bank", "created_at"), ("gs_customer", "created_at"),
    ("gs_item", "created_at"), ("gs_txn", "created_at"),
    ("gs_cheque", "created_at"), ("gs_balance", "created_at"),
    ("gs_melt", "created_at"), ("gs_close", "closed_at"),
    ("gs_folder", "created_at"), ("gs_investment", "created_at"),
    ("gs_investment_settlement", "created_at"),
)
# Tables whose rows are keyed by `id`. gs_rate / gs_meta / gs_ai_doc are not.
ID_TABLES = tuple(t for t, _ in TIMED) + ("gs_cat", "gs_txn_gem")


def _ts(value):
    try:
        out = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return out if out.tzinfo else None


def _rows(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args)]


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _json(value, default):
    try:
        out = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return out if isinstance(out, type(default)) else default


# ── finding the seed ────────────────────────────────────────────────────────

def candidate_owners(conn):
    hits = {}
    for table, name, column, value in SIGNATURES:
        for r in conn.execute(
                "SELECT owner, id, created_at FROM %s WHERE name=? AND %s=?"
                % (table, column), (name, value)):
            hits.setdefault(r["owner"], []).append(
                {"table": table, "id": r["id"], "created_at": r["created_at"]})
    return hits


def _window(conn, owner, anchors):
    stamps = [_ts(a["created_at"]) for a in anchors]
    if None in stamps:
        return None, "یک ردیف نشانه زمان خوانا ندارد"
    bilan = [_ts(r["created_at"]) for r in conn.execute(
        "SELECT created_at FROM gs_balance WHERE owner=? AND note=?",
        (owner, BILAN_NOTE))]
    bilan = [b for b in bilan if b is not None]
    start = min(stamps)
    end = max(stamps + bilan)
    if end - start > MAX_BURST:
        return None, "ردیف‌های نشانه در یک لحظه ساخته نشده‌اند"
    return (start - LEAD_MARGIN, end), ""


def plan_owner(conn, owner, anchors):
    """Everything the seed wrote into one ledger, and what leans on it."""
    tables = _tables(conn)
    window, why = _window(conn, owner, anchors)
    out = {"owner": owner, "signatures": len(anchors), "blocked": "",
           "delete": {}, "meta": [], "rates_deleted": [], "rates_edited": [],
           "ai_docs": [], "dependents": []}
    user = conn.execute("SELECT username FROM gs_user WHERE id=?",
                        (owner,)).fetchone()
    out["username"] = user["username"] if user else ""
    if len(anchors) < MIN_SIGNATURES:
        out["blocked"] = "فقط %d نشانه؛ مبهم است و دست نمی‌خورد" % len(anchors)
        return out
    if window is None:
        out["blocked"] = why
        return out
    lo, hi = window
    out["window"] = [lo.isoformat(), hi.isoformat()]

    def inside(value):
        t = _ts(value)
        return t is not None and lo <= t <= hi

    ids = {}
    for table, col in TIMED:
        if table not in tables:
            continue
        ids[table] = sorted(r["id"] for r in conn.execute(
            "SELECT id, %s FROM %s WHERE owner=?" % (col, table), (owner,))
            if inside(r[col]))
    # Categories: the seed's own eight names; the oldest row of each pair.
    cats = []
    for side, name in DEMO_CATS:
        r = conn.execute("SELECT MIN(id) id FROM gs_cat WHERE owner=? AND "
                         "side=? AND name=?", (owner, side, name)).fetchone()
        if r and r["id"] is not None:
            cats.append(r["id"])
    ids["gs_cat"] = sorted(cats)
    ids["gs_txn_gem"] = []
    if "gs_txn_gem" in tables and ids.get("gs_txn"):
        ids["gs_txn_gem"] = sorted(r["id"] for r in conn.execute(
            "SELECT id FROM gs_txn_gem WHERE owner=? AND txn_id IN (%s)"
            % ",".join("?" * len(ids["gs_txn"])), [owner] + ids["gs_txn"]))

    # Dependents: rows NOT in the burst that point INTO it. Grown to a
    # fixpoint, because a dependent transfer drags its other half with it.
    deps = []
    while True:
        found = _dependents(conn, owner, ids)
        if not found:
            break
        for table, row_id, why in found:
            deps.append({"table": table, "id": row_id, "why": why})
            ids.setdefault(table, [])
            ids[table] = sorted(set(ids[table]) | {row_id})
    out["dependents"] = deps

    # Rate stamps written by the seed (the month of invented quotes, and any
    # stamp of that month the seed overwrote), plus the item:N keys of demo
    # coins that later REAL quotes carried forward.
    demo_items = set(ids.get("gs_item", []))
    for r in conn.execute("SELECT day, saved_at, coins, gram18, mesghal, "
                          "silver FROM gs_rate WHERE owner=? ORDER BY day",
                          (owner,)):
        if inside(r["saved_at"]):
            out["rates_deleted"].append(r["day"])
            continue
        coins = _json(r["coins"], {})
        drop = sorted(k for k in coins if k.startswith("item:")
                      and k[5:].isdigit() and int(k[5:]) in demo_items)
        if drop:
            out["rates_edited"].append({"day": r["day"], "drop_keys": drop})

    seed_rates = [dict(r) for r in conn.execute(
        "SELECT gram18, mesghal, silver, saved_at FROM gs_rate WHERE owner=?",
        (owner,)) if inside(r["saved_at"])]
    meta = {r["key"]: r["value"] for r in conn.execute(
        "SELECT key, value FROM gs_meta WHERE owner=?", (owner,))}
    if _json(meta.get("shop_name"), "") == SHOP_NAME:
        out["meta"].append("shop_name")
    for key, col in MIRRORED_META:
        if key not in meta:
            continue
        try:
            value = float(json.loads(meta[key]))
        except (TypeError, ValueError):
            continue
        if any(float(r[col] or 0) == value for r in seed_rates):
            out["meta"].append(key)
    # Cached AI briefs written after the seed describe an invented shop.
    if "gs_ai_doc" in tables:
        out["ai_docs"] = [
            {"kind": r["kind"], "day": r["day"]} for r in conn.execute(
                "SELECT kind, day, created_at FROM gs_ai_doc WHERE owner=? "
                "ORDER BY day", (owner,))
            if _ts(r["created_at"]) is not None and _ts(r["created_at"]) >= lo]
    out["delete"] = {t: v for t, v in ids.items() if v}
    return out


def _in(values):
    return ",".join(str(int(v)) for v in values) or "NULL"


def _dependents(conn, owner, ids):
    """(table, id, reason) for rows outside `ids` that reference rows inside."""
    tables = _tables(conn)
    got = {t: set(v) for t, v in ids.items()}
    cust, bank, cat = got.get("gs_customer", set()), got.get("gs_bank", set()), got.get("gs_cat", set())
    item, txn = got.get("gs_item", set()), got.get("gs_txn", set())
    inv, sett = got.get("gs_investment", set()), got.get("gs_investment_settlement", set())
    found = []

    def add(table, row_id, why):
        if row_id not in got.get(table, set()):
            found.append((table, row_id, why))

    links = {r["link"] for r in conn.execute(
        "SELECT link FROM gs_txn WHERE owner=? AND id IN (%s) AND link<>''"
        % _in(txn), (owner,))} if txn else set()
    for r in conn.execute("SELECT * FROM gs_txn WHERE owner=?", (owner,)):
        if r["id"] in txn:
            continue
        unit = str(r["unit"] or "")
        peer_table = {"cust": "gs_customer", "customer": "gs_customer", "bank": "gs_bank",
                      "cat": "gs_cat"}.get(r["peer_kind"] or "")
        reasons = []
        if r["customer_id"] in cust: reasons.append("customer_id")
        if r["bank_id"] in bank: reasons.append("bank_id")
        if r["cat_id"] in cat: reasons.append("cat_id")
        if r["item_id"] in item: reasons.append("item_id")
        if "gem_item_id" in r.keys() and r["gem_item_id"] in item: reasons.append("gem_item_id")
        if unit.startswith("item:") and unit[5:].isdigit() and int(unit[5:]) in item:
            reasons.append("unit")
        if peer_table and r["peer_id"] in got.get(peer_table, set()): reasons.append("peer_id")
        if r["link"] and r["link"] in links: reasons.append("link")
        if "source_invoice_id" in r.keys() and r["source_invoice_id"] in txn:
            reasons.append("source_invoice_id")
        if ("investment_settlement_id" in r.keys()
                and r["investment_settlement_id"] in sett):
            reasons.append("investment_settlement_id")
        if reasons:
            add("gs_txn", r["id"], ",".join(reasons))
    if "gs_txn_gem" in tables:
        for r in conn.execute("SELECT id, txn_id, item_id FROM gs_txn_gem "
                              "WHERE owner=?", (owner,)):
            if r["txn_id"] in txn or r["item_id"] in item:
                add("gs_txn_gem", r["id"], "txn_id/item_id")
    for r in conn.execute("SELECT id, customer_id FROM gs_cheque WHERE owner=?", (owner,)):
        if r["customer_id"] in cust: add("gs_cheque", r["id"], "customer_id")
    for r in conn.execute("SELECT id, bank_id FROM gs_close WHERE owner=?", (owner,)):
        if r["bank_id"] in bank: add("gs_close", r["id"], "bank_id")
    for r in conn.execute("SELECT id, item_id, lines FROM gs_melt WHERE owner=?", (owner,)):
        used = {int(l.get("item_id")) for l in _json(r["lines"], [])
                if isinstance(l, dict) and str(l.get("item_id", "")).isdigit()}
        if r["item_id"] in item or used & item: add("gs_melt", r["id"], "item_id/lines")
    if "gs_investment" in tables:
        for r in conn.execute("SELECT id, customer_id FROM gs_investment WHERE owner=?", (owner,)):
            if r["customer_id"] in cust: add("gs_investment", r["id"], "customer_id")
    if "gs_investment_settlement" in tables:
        for r in conn.execute("SELECT * FROM gs_investment_settlement WHERE owner=?", (owner,)):
            if (r["investment_id"] in inv or r["bank_id"] in bank or r["cat_id"] in cat
                    or r["account_txn_id"] in txn or r["flow_txn_id"] in txn):
                add("gs_investment_settlement", r["id"], "investment/bank/cat/txn")
    if "gs_folder" in tables:
        for r in conn.execute("SELECT id FROM gs_item WHERE owner=? AND folder_id IN (%s)"
                              % _in(got.get("gs_folder", set())), (owner,)):
            add("gs_item", r["id"], "folder_id")
    return found


def build_plan(conn, include_dependents=False):
    owners = []
    for owner, anchors in sorted(candidate_owners(conn).items()):
        p = plan_owner(conn, owner, anchors)
        if p["dependents"] and not include_dependents and not p["blocked"]:
            p["blocked"] = ("%d ردیفِ نوشتهٔ کاربر روی ردیف‌های نمونه نشسته؛ "
                            "فقط با --include-dependents" % len(p["dependents"]))
        owners.append(p)
    body = json.dumps(owners, sort_keys=True, ensure_ascii=False)
    return {"owners": owners,
            "digest": hashlib.sha256(body.encode()).hexdigest()[:16]}


# ── applying it ─────────────────────────────────────────────────────────────

def _owner_digest(conn, exclude):
    """A digest of every row in every table that does NOT belong to `exclude`."""
    h = hashlib.sha256()
    for table in sorted(_tables(conn)):
        if table.startswith("sqlite_"):
            continue
        cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
        where = ""
        if "owner" in cols and exclude:
            where = " WHERE owner NOT IN (%s)" % _in(exclude)
        h.update(table.encode())
        for r in conn.execute("SELECT * FROM %s%s ORDER BY rowid" % (table, where)):
            h.update(repr(tuple(r)).encode())
    return h.hexdigest()


def _fk_problems(conn):
    return sorted(tuple(r) for r in conn.execute("PRAGMA foreign_key_check"))


def apply_plan(conn, plan, manifest_path):
    live = [p for p in plan["owners"] if not p["blocked"]]
    owners = [p["owner"] for p in live]
    if not owners:
        return {"removed": 0, "owners": []}
    others_before = _owner_digest(conn, owners)
    fk_before = _fk_problems(conn)
    counts_before = {}
    manifest = {"created_at": datetime.now().astimezone().isoformat(),
                "plan_digest": plan["digest"], "owners": []}
    for p in live:
        o = p["owner"]
        entry = {"owner": o, "username": p["username"], "rows": {},
                 "rates": [], "rates_edited_before": [], "meta": [],
                 "ai_docs": []}
        for table, id_list in p["delete"].items():
            entry["rows"][table] = _rows(
                conn, "SELECT * FROM %s WHERE owner=? AND id IN (%s) ORDER BY id"
                % (table, _in(id_list)), (o,))
            if len(entry["rows"][table]) != len(id_list):
                raise RuntimeError("owner %s: %s changed under the plan" % (o, table))
        days = p["rates_deleted"] + [e["day"] for e in p["rates_edited"]]
        for day in p["rates_deleted"]:
            entry["rates"] += _rows(conn, "SELECT * FROM gs_rate WHERE owner=? AND day=?", (o, day))
        for e in p["rates_edited"]:
            entry["rates_edited_before"] += _rows(
                conn, "SELECT * FROM gs_rate WHERE owner=? AND day=?", (o, e["day"]))
        for key in p["meta"]:
            entry["meta"] += _rows(conn, "SELECT * FROM gs_meta WHERE owner=? AND key=?", (o, key))
        for d in p["ai_docs"]:
            entry["ai_docs"] += _rows(conn, "SELECT * FROM gs_ai_doc WHERE owner=? AND kind=? AND day=?",
                                      (o, d["kind"], d["day"]))
        for table in list(p["delete"]) + ["gs_rate", "gs_meta", "gs_ai_doc"]:
            counts_before[(o, table)] = conn.execute(
                "SELECT COUNT(*) FROM %s WHERE owner=?" % table, (o,)).fetchone()[0]
        manifest["owners"].append(entry)
        del days

    # The manifest reaches the disk before the first DELETE does.
    tmp = manifest_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1, default=str)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, manifest_path)

    removed = 0
    for p in live:
        o = p["owner"]
        # Children before parents, so the order never matters to a reader.
        for table in ("gs_txn_gem", "gs_investment_settlement", "gs_txn",
                      "gs_investment", "gs_cheque", "gs_close", "gs_melt",
                      "gs_balance", "gs_item", "gs_folder", "gs_customer",
                      "gs_bank", "gs_cat"):
            id_list = p["delete"].get(table)
            if id_list:
                removed += conn.execute(
                    "DELETE FROM %s WHERE owner=? AND id IN (%s)"
                    % (table, _in(id_list)), (o,)).rowcount
        for day in p["rates_deleted"]:
            removed += conn.execute("DELETE FROM gs_rate WHERE owner=? AND day=?",
                                    (o, day)).rowcount
        for e in p["rates_edited"]:
            row = conn.execute("SELECT coins FROM gs_rate WHERE owner=? AND day=?",
                               (o, e["day"])).fetchone()
            coins = _json(row["coins"], {})
            for k in e["drop_keys"]:
                coins.pop(k, None)
            conn.execute("UPDATE gs_rate SET coins=? WHERE owner=? AND day=?",
                         (json.dumps(coins, ensure_ascii=False), o, e["day"]))
        for key in p["meta"]:
            removed += conn.execute("DELETE FROM gs_meta WHERE owner=? AND key=?",
                                    (o, key)).rowcount
        for d in p["ai_docs"]:
            removed += conn.execute("DELETE FROM gs_ai_doc WHERE owner=? AND kind=? AND day=?",
                                    (o, d["kind"], d["day"])).rowcount

    # ── verification, still inside the transaction ──
    problems = []
    if _owner_digest(conn, owners) != others_before:
        problems.append("rows of another owner changed")
    if _fk_problems(conn) != fk_before:
        problems.append("a surviving row points at a removed one")
    for p in live:
        o = p["owner"]
        for table, id_list in p["delete"].items():
            want = counts_before[(o, table)] - len(id_list)
            got = conn.execute("SELECT COUNT(*) FROM %s WHERE owner=?" % table, (o,)).fetchone()[0]
            if got != want:
                problems.append("owner %s %s: %s rows, expected %s" % (o, table, got, want))
        want = counts_before[(o, "gs_rate")] - len(p["rates_deleted"])
        if conn.execute("SELECT COUNT(*) FROM gs_rate WHERE owner=?", (o,)).fetchone()[0] != want:
            problems.append("owner %s gs_rate count" % o)
    again = build_plan(conn, include_dependents=True)
    leftovers = [q["owner"] for q in again["owners"] if q["owner"] in owners]
    if leftovers:
        problems.append("fingerprints still present for %s" % leftovers)
    if problems:
        raise RuntimeError("; ".join(problems))
    return {"removed": removed, "owners": owners}


class _Flock:
    """The ledger's own lock: `ayar_lock.LedgerLock` flocks this same file."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def connect(path):
    if not os.path.exists(path):
        raise SystemExit("no database at %s" % path)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    # Explicit deletes only: a cascade would remove rows no plan listed.
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def summary(plan):
    lines = ["plan %s" % plan["digest"]]
    for p in plan["owners"]:
        head = "owner %-3s %-24s signatures=%d" % (p["owner"], p["username"], p["signatures"])
        if p["blocked"]:
            lines.append(head + "  BLOCKED: " + p["blocked"])
        else:
            counts = " ".join("%s=%d" % (t[3:], len(v)) for t, v in sorted(p["delete"].items()))
            lines.append(head + "  " + counts + " rate=%d rate_keys=%d meta=%s ai_doc=%d"
                         % (len(p["rates_deleted"]), len(p["rates_edited"]),
                            ",".join(p["meta"]) or "-", len(p["ai_docs"])))
        for d in p["dependents"]:
            lines.append("    dependent %s #%s (%s)" % (d["table"], d["id"], d["why"]))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--include-dependents", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--plan", default="", help="digest printed by the dry run")
    ap.add_argument("--manifest", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    conn = connect(args.db)
    if not args.apply:
        conn.execute("BEGIN")
        plan = build_plan(conn, args.include_dependents)
        conn.execute("COMMIT")
        print(json.dumps(plan, ensure_ascii=False, indent=1) if args.json else summary(plan))
        return 0
    if not args.plan or not args.manifest:
        raise SystemExit("--apply needs --plan <digest> and --manifest <path>")
    with _Flock(args.db + ".process-lock"):
        conn.execute("BEGIN IMMEDIATE")
        try:
            plan = build_plan(conn, args.include_dependents)
            if plan["digest"] != args.plan:
                raise RuntimeError("the ledger changed since the dry run (plan %s, "
                                   "now %s); nothing was removed" % (args.plan, plan["digest"]))
            result = apply_plan(conn, plan, args.manifest)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    print(json.dumps(dict(result, plan=plan["digest"], manifest=args.manifest),
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
