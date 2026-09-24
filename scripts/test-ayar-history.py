#!/usr/bin/env python3
"""«بازگردانی دفتر» — capture, reconstruction, rewind and its guarantees, offline.

Everything runs against a throwaway data dir with invented shops; no real
ledger is read or written. Time is simulated by handing `now` in, so «24 hours
later» takes a millisecond.

What is pinned:
  * a baseline capture records no changes; later captures record ONLY the rows
    that changed, with before/after;
  * an idle ledger costs a capture nothing (the file signature short-circuit);
  * the state at any moment inside the history is exactly the state the
    captures saw at that moment;
  * «دیروز/هفتهٔ قبل/ماه قبل» resolve to an exact point, or to the nearest
    point before and after (seeds, the start of the history), with the
    account's creation date and data migrations as hard floors;
  * a rewind restores deleted rows, removes added ones, reverts edits — for
    ONE shop — and leaves every other shop and the account untouched;
  * a rewind that would touch a row it must not is rolled back whole;
  * a second rewind to the same moment finds nothing to do;
  * housekeeping keeps 32 days and raises the history's start with it;
  * what it costs on a large ledger (printed, and bounded).
"""
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import tracemalloc

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = tempfile.mkdtemp(prefix="ayar-history-test-")
assert "/opt/mohsen-app/data" not in os.path.realpath(TMP)
os.environ.update({"MOHSEN_BASE_DIR": TMP, "AYAR_PREVIEW_ALL": "1",
                   "GOLD_RATE_ONLINE": "0", "GOLD_REMINDER_OFF": "1",
                   "RESEND_API_KEY": ""})
sys.path.insert(0, str(ROOT))

import gold_shop as g  # noqa: E402
import ayar_history as H  # noqa: E402

assert g._db_path().startswith(TMP)
assert H.db_path().startswith(TMP)

FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


def raises(fn, needle=""):
    try:
        fn()
    except g.GoldError as e:
        return needle in str(e)
    return False


def make_user(name):
    return g.admin_create_user({"username": name, "email": "%s@example.com" % name,
                                "phone": "0912%07d" % (abs(hash(name)) % 10 ** 7),
                                "password": "Passw0rd!long", "plan": "pro", "days": 60})


def rows_of(owner):
    return {k: d for k, (_o, d) in H._scan(g.db(), owner).items()}


def set_created(owner, epoch):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(epoch))
    with g._DB_LOCK:
        g.db().execute("UPDATE gs_user SET created_at=? WHERE id=?", (stamp, owner))
        g.db().commit()


REAL = time.time()
A = make_user("shopa")
B = make_user("shopb")
set_created(A, REAL - 40 * 86400)
set_created(B, REAL - 40 * 86400)

ali = g.save_customer(A, {"name": "علی"})
mellat = g.save_bank(A, {"name": "ملت", "kind": "bank"})
for n in range(3):
    g.add_txn(A, {"kind": "money_in", "customer_id": ali, "bank_id": mellat,
                  "total": 1_000_000 * (n + 1)})
g.save_settings(A, {"shop_name": "طلای الف"})
bcust = g.save_customer(B, {"name": "رضا"})
bbank = g.save_bank(B, {"name": "صادرات", "kind": "bank"})
g.add_txn(B, {"kind": "money_in", "customer_id": bcust, "bank_id": bbank, "total": 5_000_000})


def seed_copy(label):
    path = os.path.join(TMP, "seed-%s.sqlite" % label)
    src = sqlite3.connect(g._db_path())
    dst = sqlite3.connect(path)
    src.backup(dst)
    dst.close()
    src.close()
    return path


initial_A = rows_of(A)
seed_initial = seed_copy("initial")

print("\n== baseline ==")
T0 = REAL + 2 * 86400
check("the first capture is a baseline with no changes", H.capture(now=T0, force=True) == 0)
mirror = H.db().execute("SELECT COUNT(*) FROM hx_row").fetchone()[0]
check("the mirror holds every shop-owned row", mirror == len(rows_of(A)) + len(rows_of(B)), mirror)
check("an idle ledger costs a capture nothing", H.capture(now=T0 + 1) == 0)

print("\n== changes are recorded, and only changes ==")
T1 = T0 + 3600
txn4 = g.add_txn(A, {"kind": "money_in", "customer_id": ali, "bank_id": mellat, "total": 9_000_000})
g.save_customer(A, {"id": ali, "name": "علی رضایی"})
g.add_txn(B, {"kind": "money_in", "customer_id": bcust, "bank_id": bbank, "total": 1_000})
n1 = H.capture(now=T1)
kinds = sorted((r["owner"], r["tbl"], r["op"]) for r in
               H.db().execute("SELECT owner, tbl, op FROM hx_change WHERE ts=?", (T1,)))
check("three rows changed: A's new txn, A's customer, B's txn", n1 == 3, kinds)
check("each is recorded against its own shop",
      (A, "gs_customer", "update") in kinds and (A, "gs_txn", "insert") in kinds
      and (B, "gs_txn", "insert") in kinds, kinds)
state_T1 = rows_of(A)

print("\n== the mistake: A deletes a bank ==")
T2 = T0 + 3 * 3600
g.delete_bank(A, mellat)
g.save_settings(A, {"shop_name": "اسم اشتباهی"})
n2 = H.capture(now=T2)
check("deleting a bank is recorded with the rows it touched", n2 >= 5, n2)
del_row = H.db().execute("SELECT before FROM hx_change WHERE ts=? AND tbl='gs_bank' AND op='delete'",
                         (T2,)).fetchone()
check("the deleted bank's whole row is kept", del_row and "ملت" in del_row["before"])

print("\n== reconstruction ==")
check("state at T0+2h is exactly what the capture at T1 saw",
      H._state_from_chain(A, T0 + 2 * 3600) == state_T1)
check("state at T0+10min is the baseline", H._state_from_chain(A, T0 + 600) == initial_A)

print("\n== the three choices ==")
T3 = T0 + 2 * 3600 + 86400          # «دیروز» → T0+2h: inside the history
H.add_seed(seed_initial, REAL - 6 * 86400, "backup -6d")
H.add_seed(seed_initial, REAL - 1 * 86400, "backup -1d")
opts = {o["choice"]: o for o in H.options(A, now=T3)["options"]}
check("«دیروز» is an exact point", opts["day"]["exact"] is not None
      and abs(opts["day"]["exact"]["ts"] - (T0 + 2 * 3600)) < 1, opts["day"])
wk = opts["week"]
check("«هفتهٔ قبل» is older than the history → no exact point", wk["exact"] is None)
check("…the nearest point BEFORE it is offered", wk["before"] and wk["before"]["kind"] == "seed"
      and abs(wk["before"]["ts"] - (REAL - 6 * 86400)) < 1, wk)
check("…and the nearest point AFTER it", wk["after"] and wk["after"]["kind"] == "seed"
      and abs(wk["after"]["ts"] - (REAL - 1 * 86400)) < 1, wk)
check("each point carries its exact Persian moment", "ساعت" in (wk["before"] or {}).get("at_fa", ""))
mo = opts["month"]
check("«ماه قبل» with no older point offers only the one after it",
      mo["before"] is None and mo["after"] and mo["after"]["kind"] == "seed", mo)

set_created(A, REAL - 3 * 86400)
opts2 = {o["choice"]: o for o in H.options(A, now=T3)["options"]}
check("a choice from before the account existed is not offered",
      opts2["month"]["reason"] == "created" and not opts2["month"]["before"]
      and not opts2["month"]["after"], opts2["month"])
check("a seed from before the account existed is never a candidate",
      opts2["week"]["before"] is None, opts2["week"])
set_created(A, REAL - 40 * 86400)

print("\n== preview says what will happen ==")
body = {"choice": "day", "kind": "exact", "ts": T0 + 2 * 3600}
pv = H.preview(A, body, now=T3)
groups = {grp["kind"]: grp for grp in pv["groups"]}
restored = {i["table"]: i for i in groups["restore"]["items"]}
reverted = {i["table"]: i for i in groups["revert"]["items"]}
check("the bank comes back, by name", restored.get("gs_bank", {}).get("names") == ["ملت"], restored)
check("the three documents that lost their bank are reverted", reverted.get("gs_txn", {}).get("count") == 4,
      reverted)
check("the shop name is reverted", "gs_meta" in reverted)
check("nothing added after the target is removed", groups["remove"]["total"] == 0, groups["remove"])
check("it is meaningful", pv["meaningful"] is True)
check("a stale exact time is refused",
      raises(lambda: H.preview(A, {"choice": "day", "kind": "exact", "ts": T0 - 5 * 3600}, now=T3),
             "زمان تغییر"))
check("a made-up choice is refused", raises(lambda: H.preview(A, {"choice": "year", "ts": 1}, now=T3)))

print("\n== rewind: one shop, exactly, nothing else ==")
before_B = rows_of(B)
with g._DB_LOCK:
    user_before = dict(g.db().execute("SELECT * FROM gs_user WHERE id=?", (A,)).fetchone())
others_before = H._others_digest(g.db(), A)
out = H.rewind(A, body, now=T3)
check("A's books are exactly what they were at T0+2h", rows_of(A) == state_T1)
check("the deleted bank is back with its own id",
      g.db().execute("SELECT name FROM gs_bank WHERE id=? AND owner=?", (mellat, A)).fetchone()[0] == "ملت")
check("the documents point at it again",
      g.db().execute("SELECT COUNT(*) FROM gs_txn WHERE owner=? AND bank_id=?", (A, mellat)).fetchone()[0] == 4)
check("the edit made BEFORE the target stays (customer name)",
      g.db().execute("SELECT name FROM gs_customer WHERE id=?", (ali,)).fetchone()[0] == "علی رضایی")
check("B's books did not move by a byte", rows_of(B) == before_B)
check("…and neither did anyone else's (digest)", H._others_digest(g.db(), A) == others_before)
with g._DB_LOCK:
    user_after = dict(g.db().execute("SELECT * FROM gs_user WHERE id=?", (A,)).fetchone())
check("the account row is untouched", user_after == user_before)
check("Mohsen is owed a notice", H.pending_notices() and H.pending_notices()[0]["owner"] == A)
check("the summary line reads naturally", "برگشت" in H.summary_line(out))
check("the rewind itself is in the history",
      H.db().execute("SELECT COUNT(*) FROM hx_change WHERE source='rewind' AND owner=?", (A,)).fetchone()[0] > 0)
check("the mirror equals the live ledger again", H.capture(now=T3 + 5, force=True) == 0)

print("\n== the same rewind twice finds nothing to do ==")
again = {"choice": "day", "kind": "exact", "ts": T0 + 2 * 3600 + 300}
check("preview: not meaningful", H.preview(A, again, now=T3 + 300)["meaningful"] is False)
check("apply: refused honestly", raises(lambda: H.rewind(A, again, now=T3 + 300), "تغییری"))

print("\n== rewind to a seed (older than the history) ==")
before_B = rows_of(B)
seed_pt = {o["choice"]: o for o in H.options(A, now=T3 + 600)["options"]}["week"]["before"]
H.rewind(A, {"choice": "week", "kind": "seed", "ts": seed_pt["ts"], "seed_id": seed_pt["seed_id"]},
         now=T3 + 600)
check("A's books equal the backup's copy of them", rows_of(A) == initial_A)
check("B still did not move", rows_of(B) == before_B)
check("a point that is not on offer is refused",
      raises(lambda: H.rewind(A, {"choice": "week", "kind": "seed", "ts": 12345, "seed_id": 1},
                              now=T3 + 700), "دیگر در دسترس"))

print("\n== a rewind that would touch another shop's row is rolled back whole ==")
current = rows_of(A)
target = dict(current)
b_txn = next(k for k in rows_of(B) if k[0] == "gs_txn")
forged = dict(rows_of(B)[b_txn])
forged["owner"] = A
target[b_txn] = forged
target.pop(next(k for k in current if k[0] == "gs_customer"))
snapA, snapB = rows_of(A), rows_of(B)
with g._DB_LOCK:
    with H._LOCK:
        refused = raises(lambda: H._apply(A, current, target), "هیچ چیزی تغییر نکرد")
check("a clash on another shop's id is refused", refused)
check("…and A's books did not change at all", rows_of(A) == snapA)
check("…nor B's", rows_of(B) == snapB)

print("\n== data migrations are a floor ==")
with g._DB_LOCK:
    g.db().execute("INSERT OR REPLACE INTO gs_meta(owner,key,value) VALUES(-1,'migration:test',?)",
                   ('{"applied_at": "%s", "items": 3, "txns": 0}' % time.strftime(
                       "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(REAL - 3 * 86400)),))
    g.db().commit()
wk = {o["choice"]: o for o in H.options(A, now=T3 + 900)["options"]}["week"]
check("a seed older than the migration is no longer offered",
      wk["before"] is None and wk["after"] and wk["after"]["ts"] >= REAL - 3 * 86400, wk)
with g._DB_LOCK:
    g.db().execute("INSERT OR REPLACE INTO gs_meta(owner,key,value) VALUES(-1,'migration:test',?)",
                   ('{"applied_at": "%s", "items": 0, "txns": 0}' % time.strftime(
                       "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(REAL - 3 * 86400)),))
    g.db().commit()
wk = {o["choice"]: o for o in H.options(A, now=T3 + 950)["options"]}["week"]
check("…but a migration that moved no row is not a floor",
      wk["before"] and abs(wk["before"]["ts"] - (REAL - 6 * 86400)) < 1, wk)
with g._DB_LOCK:
    g.db().execute("DELETE FROM gs_meta WHERE owner=-1 AND key='migration:test'")
    g.db().commit()

print("\n== the HTTP door lets only the shop itself in ==")
check("a shopkeeper in their own session may", g._rewind_person({"owner": A, "admin": False}) == A)
check("the admin may not", g._rewind_person({"owner": 0, "admin": True}) is None)
check("an admin viewing a shop may not",
      g._rewind_person({"owner": A, "admin": True, "viewing": {"id": A}}) is None)

print("\n== housekeeping keeps 32 days ==")
T_late = T3 + 40 * 86400
hk = H.housekeeping(now=T_late)
check("changes older than 32 days are dropped", hk["changes"] > 0, hk)
since = H._chain_since(A)
check("the history's start moves up with them", since >= T_late - 32 * 86400 - 1, since)

print("\n== what it costs on a big ledger ==")
BIG = [make_user("big%d" % n) for n in range(25)]
conn = g.db()
with g._DB_LOCK:
    for owner in BIG:
        cid = conn.execute("INSERT INTO gs_customer(name, owner, created_at) VALUES(?,?,?)",
                           ("مشتری", owner, g.now_iso())).lastrowid
        conn.executemany(
            "INSERT INTO gs_txn(ts, day, kind, customer_id, title, money, total, note, created_at, owner) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            [(g.now_iso(), "2026-09-15", "money_in", cid, "سند %d" % i, 1000 * i, 1000 * i,
              "یادداشت آزمایشی", g.now_iso(), owner) for i in range(1600)])
    conn.commit()
total_rows = sum(conn.execute("SELECT COUNT(*) FROM %s WHERE owner>0" % t).fetchone()[0]
                 for t, _k in H.TABLES)
t0 = time.perf_counter()
H.capture(now=T_late + 10, force=True)
first = time.perf_counter() - t0
with g._DB_LOCK:
    conn.execute("UPDATE gs_txn SET note='ویرایش' WHERE id=(SELECT MAX(id) FROM gs_txn)")
    conn.commit()
tracemalloc.start()
t0 = time.perf_counter()
changed = H.capture(now=T_late + 20)
steady = time.perf_counter() - t0
peak = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
t0 = time.perf_counter()
idle = H.capture(now=T_late + 30)
idle_s = time.perf_counter() - t0
size = os.path.getsize(H.db_path()) + (os.path.getsize(H.db_path() + "-wal")
                                        if os.path.exists(H.db_path() + "-wal") else 0)
print("   ledger rows: %d · first capture %.0f ms · one-change capture %.0f ms (peak %.1f MB) · idle %.2f ms · history file %.1f MB"
      % (total_rows, first * 1000, steady * 1000, peak / 1e6, idle_s * 1000, size / 1e6))
check("one edit on a %d-row ledger is one recorded change" % total_rows, changed == 1, changed)
check("an idle check costs under 5ms", idle == 0 and idle_s < 0.005, idle_s)
check("a capture of 40k rows stays under 4s on this box", steady < 4.0, steady)
check("…and under 150MB of transient memory", peak < 150e6, peak)

print()
if FAILS:
    print("FAILED %d:" % len(FAILS))
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print("AYAR_HISTORY_OK")
