#!/usr/bin/env python3
"""Automated tests for coin transfer and coin obligation to gold conversion.

Tests:
  A. Coin حواله (transfer between customers, equal and opposite obligations,
     money/gold/bank/stock untouched)
  B. Coin حواله‌خوانی (mode="read", correct sign propagation, no stock/bank movement)
  C. Same-name / different-ID coin items (exact ID resolution)
  D. Coin -> gold conversion (Parsian 600 soot to 0.600g 750 gold weight,
     coin closed, gold created, money/bank/stock untouched)
  E. Partial conversion (3 coins owed, 1 converted => 2 remain, 0.600g gold added)
  F. Opposite ledger direction (creditor coin obligation -> creditor gold obligation)
  G. Missing metadata rejected with clear Persian error
  H. Edit/delete/retry idempotency (no duplicate obligations or half-converted state)
  I. Existing money & gold transfer flows unchanged
"""
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, "/opt/mohsen-app")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (("  → " + str(detail))
                                                 if (detail and not cond) else ""))
    return bool(cond)


def fresh_module():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="coin-trans-")
    for m in list(sys.modules):
        if m == "gold_shop":
            del sys.modules[m]
    import gold_shop as g
    return g


def get_stock(g, iid):
    hits = [it for it in g.items(0) if it["id"] == iid]
    return hits[0] if hits else {}


def test_a_coin_transfer():
    print("\n── A. حواله سکه بین دو مشتری ────────────────────────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "مشتری ۱"})
    c2 = g.save_customer(0, {"name": "مشتری ۲"})
    bk = g.save_bank(0, {"name": "بانک ملی", "opening": 50_000_000})
    coin1 = g.save_item(0, {"name": "تمام بهار", "cls": "coin", "weight": 8.133, "purity": 900})
    unit = f"item:{coin1}"

    # Customer 1 owes 5 coins (adjust obligation)
    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit, "count": 5, "weight": 5, "purity": 1000, "reverse": False})

    # Transfer 2 units of coin1 from c1 to c2
    res = g.transfer(0, {
        "from": {"kind": "cust", "id": c1},
        "to": {"kind": "cust", "id": c2},
        "item_id": coin1,
        "count": 2,
    })
    check("A1. Transfer returned two txn IDs", len(res.get("ids", [])) == 2)

    st1 = g.statement(0, c1)
    st2 = g.statement(0, c2)
    check("A2. Customer 1 coin obligation reduced by 2 (5 -> 3)", st1["pend"].get(unit) == 3.0)
    check("A3. Customer 2 coin obligation increased by 2 (0 -> 2)", st2["pend"].get(unit) == 2.0)
    check("A4. Customer 1 money untouched (0)", st1["money"] == 0.0)
    check("A5. Customer 2 money untouched (0)", st2["money"] == 0.0)
    check("A6. Customer 1 gold untouched (0)", st1["gold"] == 0.0)
    check("A7. Customer 2 gold untouched (0)", st2["gold"] == 0.0)
    check("A8. Bank balance untouched", [b for b in g.bank_balances(0) if b["id"] == bk][0]["balance"] == 50_000_000)
    check("A9. Physical stock untouched (0)", get_stock(g, coin1).get("count") == 0.0)


def test_b_coin_read_transfer():
    print("\n── B. حواله‌خوانی سکه ────────────────────────────────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "مشتری علی"})
    c2 = g.save_customer(0, {"name": "مشتری محمد"})
    bk = g.save_bank(0, {"name": "بانک سامان", "opening": 30_000_000})
    coin1 = g.save_item(0, {"name": "نیم سکه", "cls": "coin", "weight": 4.066, "purity": 900, "count": 10})
    unit = f"item:{coin1}"

    # Customer 1 has credit of 5 coins (shop owes c1, pend = -5)
    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit, "count": -5})

    # Read 1 coin from c1 to c2
    res = g.transfer(0, {
        "from": {"kind": "cust", "id": c1},
        "to": {"kind": "cust", "id": c2},
        "item_id": coin1,
        "count": 1,
        "mode": "read",
    })
    check("B1. Read transfer returned two txn IDs", len(res.get("ids", [])) == 2)

    st1 = g.statement(0, c1)
    st2 = g.statement(0, c2)
    check("B2. Customer 1 credit shrinks toward zero (-5 -> -4)", st1["pend"].get(unit) == -4.0)
    check("B3. Customer 2 credit grows away from zero (0 -> -1)", st2["pend"].get(unit) == -1.0)
    check("B4. Neither bank nor cashbox moved", [b for b in g.bank_balances(0) if b["id"] == bk][0]["balance"] == 30_000_000)
    check("B5. Physical stock untouched", get_stock(g, coin1).get("count") == 10.0)


def test_c_same_name_different_id():
    print("\n── C. سکه‌های هم‌نام با شناسه متفاوت ──────────────────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "مشتری الف"})
    c2 = g.save_customer(0, {"name": "مشتری ب"})
    # Two distinct items with the EXACT same name
    coin_a = g.save_item(0, {"name": "پارسیان", "cls": "coin", "weight": 0.500, "purity": 750})
    conn = g.db()
    cur = conn.execute(
        "INSERT INTO gs_item (owner, name, cls, weight, purity, count, created_at) VALUES (0, ?, ?, ?, ?, ?, ?)",
        ("پارسیان", "coin", 1.000, 750, 0, g.now_iso()))
    conn.commit()
    coin_b = cur.lastrowid
    check("C1. Coins have different IDs", coin_a != coin_b)

    unit_a = f"item:{coin_a}"
    unit_b = f"item:{coin_b}"

    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit_a, "count": 3, "weight": 3, "purity": 1000})
    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit_b, "count": 3, "weight": 3, "purity": 1000})

    # Transfer coin_b ONLY
    g.transfer(0, {
        "from": {"kind": "cust", "id": c1},
        "to": {"kind": "cust", "id": c2},
        "item_id": coin_b,
        "count": 2,
    })

    st1 = g.statement(0, c1)
    st2 = g.statement(0, c2)
    check("C2. Coin A in c1 completely untouched (3)", st1["pend"].get(unit_a) == 3.0)
    check("C3. Coin A in c2 untouched (0)", st2["pend"].get(unit_a) is None)
    check("C4. Coin B in c1 reduced by 2 (3 -> 1)", st1["pend"].get(unit_b) == 1.0)
    check("C5. Coin B in c2 increased by 2 (0 -> 2)", st2["pend"].get(unit_b) == 2.0)


def test_d_coin_to_gold_conversion():
    print("\n── D. تبدیل سکه به وزن طلا ──────────────────────────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "رضا"})
    bk = g.save_bank(0, {"name": "بانک ملت", "opening": 20_000_000})
    # Parsian 600 soot => 0.600g at purity 750 => exactly 0.600g 750 gold
    coin = g.save_item(0, {"name": "پارسیان ۶۰۰ سوت", "cls": "coin", "weight": 0.600, "purity": 750})
    unit = f"item:{coin}"

    # Customer owes 1 coin
    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit, "count": 1, "weight": 1, "purity": 1000})
    st0 = g.statement(0, c1)
    check("D1. Initial coin obligation is 1", st0["pend"].get(unit) == 1.0)
    check("D2. Initial gold balance is 0", st0["gold"] == 0.0)

    # Convert coin obligation to gold weight
    tid = g.convert_coin_to_gold(0, {"customer_id": c1, "item_id": coin, "count": 1})
    check("D3. Conversion created txn ID", bool(tid))

    st1 = g.statement(0, c1)
    check("D4. Coin obligation closed (0)", st1["pend"].get(unit, 0.0) == 0.0)
    check("D5. Gold weight obligation is +0.600g", st1["gold"] == 0.600)
    check("D6. Money balance is 0", st1["money"] == 0.0)
    check("D7. Bank balance untouched", [b for b in g.bank_balances(0) if b["id"] == bk][0]["balance"] == 20_000_000)
    check("D8. Stock untouched", get_stock(g, coin).get("count") == 0.0)


def test_e_partial_conversion():
    print("\n── E. تبدیل بخشی از سکه‌ها ─────────────────────────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "حسین"})
    # Emami coin: 8.133g @ 900 purity => to750 = (8.133 * 900) / 750 = 9.7596 => 9.760g per coin
    coin = g.save_item(0, {"name": "تمام امامی", "cls": "coin", "weight": 8.133, "purity": 900})
    unit = f"item:{coin}"

    # Customer owes 3 coins
    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit, "count": 3, "weight": 3, "purity": 1000})

    # Convert only 1 coin
    g.convert_coin_to_gold(0, {"customer_id": c1, "item_id": coin, "count": 1})

    st = g.statement(0, c1)
    check("E1. 2 coins remain in obligation (3 -> 2)", st["pend"].get(unit) == 2.0)
    expected_g = round(g.to750(8.133, 900) * 1, 3)
    check("E2. Gold obligation increased by 1 coin eq (9.760g)", st["gold"] == expected_g)


def test_f_opposite_ledger_direction():
    print("\n── F. جهت معکوس دفتر (طلبکار بودن مشتری) ────────────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "طلبکار سکه"})
    coin = g.save_item(0, {"name": "ربع سکه", "cls": "coin", "weight": 2.033, "purity": 900, "count": 10})
    unit = f"item:{coin}"

    # Shop owes customer 2 coins (pend = -2)
    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit, "count": -2})
    st0 = g.statement(0, c1)
    check("F1. Customer starts as coin creditor (-2)", st0["pend"].get(unit) == -2.0)

    # Convert both coins to gold weight
    g.convert_coin_to_gold(0, {"customer_id": c1, "item_id": coin, "count": 2})

    st1 = g.statement(0, c1)
    check("F2. Coin obligation closed (0)", st1["pend"].get(unit, 0.0) == 0.0)
    single750 = g.to750(2.033, 900)
    expected_gold = -round(single750 * 2, 3)
    check("F3. Customer is now gold creditor (negative gold balance)", st1["gold"] == expected_gold)


def test_g_missing_metadata_rejected():
    print("\n── G. رد سکه با مشخصات ناقص ─────────────────────────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "مشتری گ"})
    conn = g.db()
    cur = conn.execute(
        "INSERT INTO gs_item (owner, name, cls, weight, purity, count, created_at) VALUES (0, ?, ?, ?, ?, ?, ?)",
        ("سکه یادبود نامشخص", "coin", 0, 0, 0, g.now_iso()))
    conn.commit()
    coin_bad = cur.lastrowid
    unit = f"item:{coin_bad}"

    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit, "count": 1, "weight": 1, "purity": 1000})

    err = None
    try:
        g.convert_coin_to_gold(0, {"customer_id": c1, "item_id": coin_bad, "count": 1})
    except g.GoldError as e:
        err = str(e)

    check("G1. Rejected with GoldError", err is not None)
    check("G2. Persian error message clear", err == "مشخصات وزن یا عیار این سکه برای تبدیل به طلا کامل نیست.")
    st = g.statement(0, c1)
    check("G3. Coin obligation remains intact (1)", st["pend"].get(unit) == 1.0)
    check("G4. Gold obligation remains 0", st["gold"] == 0.0)


def test_h_edit_delete_retry():
    print("\n── H. برگشت‌پذیری و عدم تکرار (Edit/Delete/Retry) ───────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "مشتری ه"})
    coin = g.save_item(0, {"name": "پارسیان", "cls": "coin", "weight": 0.500, "purity": 750})
    unit = f"item:{coin}"

    g.add_txn(0, {"kind": "adjust", "customer_id": c1, "unit": unit, "count": 2, "weight": 2, "purity": 1000})

    # Step 1: Convert 2 coins
    tid = g.convert_coin_to_gold(0, {"customer_id": c1, "item_id": coin, "count": 2})
    st1 = g.statement(0, c1)
    check("H1. Converted: pend is 0, gold is +1.000", st1["pend"].get(unit, 0.0) == 0.0 and st1["gold"] == 1.0)

    # Step 2: Delete conversion transaction
    g.delete_txn(0, tid)
    st2 = g.statement(0, c1)
    check("H2. Deleted: coin restored to 2, gold restored to 0", st2["pend"].get(unit) == 2.0 and st2["gold"] == 0.0)

    # Step 3: Retry conversion
    tid2 = g.convert_coin_to_gold(0, {"customer_id": c1, "item_id": coin, "count": 2})
    st3 = g.statement(0, c1)
    check("H3. Retried: cleanly converted again with no duplicates",
          st3["pend"].get(unit, 0.0) == 0.0 and st3["gold"] == 1.0)


def test_i_existing_transfers_unaffected():
    print("\n── I. عدم تغییر رفتار حواله‌های پولی و طلایی قبلی ─────────")
    g = fresh_module()
    c1 = g.save_customer(0, {"name": "مشتری ۱"})
    c2 = g.save_customer(0, {"name": "مشتری ۲"})

    # Money transfer
    g.transfer(0, {
        "from": {"kind": "cust", "id": c1},
        "to": {"kind": "cust", "id": c2},
        "amount": 10_000_000,
    })
    st1 = g.statement(0, c1)
    st2 = g.statement(0, c2)
    check("I1. Money transfer: c1 owes -10m, c2 owes +10m",
          st1["money"] == -10_000_000 and st2["money"] == 10_000_000)

    # Gold weight transfer
    g.transfer(0, {
        "from": {"kind": "cust", "id": c1},
        "to": {"kind": "cust", "id": c2},
        "grams": 5.0,
    })
    st1 = g.statement(0, c1)
    st2 = g.statement(0, c2)
    check("I2. Gold transfer: c1 gold -5g, c2 gold +5g",
          st1["gold"] == -5.0 and st2["gold"] == 5.0)

    # Gold read transfer
    g.transfer(0, {
        "from": {"kind": "cust", "id": c1},
        "to": {"kind": "cust", "id": c2},
        "grams": 2.0,
        "mode": "read",
    })
    st1 = g.statement(0, c1)
    st2 = g.statement(0, c2)
    check("I3. Gold read transfer: c1 gold grows towards zero (-5 + 2 = -3), c2 gold shrinks (+5 - 2 = +3)",
          st1["gold"] == -3.0 and st2["gold"] == 3.0)


def main():
    test_a_coin_transfer()
    test_b_coin_read_transfer()
    test_c_same_name_different_id()
    test_d_coin_to_gold_conversion()
    test_e_partial_conversion()
    test_f_opposite_ledger_direction()
    test_g_missing_metadata_rejected()
    test_h_edit_delete_retry()
    test_i_existing_transfers_unaffected()

    print(f"\nPassed: {len(PASS)}, Failed: {len(FAIL)}")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
