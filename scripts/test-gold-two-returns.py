#!/usr/bin/env python3
"""Both return directions share the ordinary goods ledger and retain distinct names."""
import os
import pathlib
import sys
import tempfile
from datetime import timedelta

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from _cdp_driver import HeadlessChromium
from _test_server_harness import IsolatedServer
from _gold_demo_fixture import seed_tab


def run_ledger():
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-returns-")
    import gold_shop as g

    g.save_settings(0, {"gram18": 7_000_000})
    cid = g.save_customer(0, {"name": "بازگشت"})
    shelf = g.save_item(0, {"name": "انگشتر", "cls": "gold", "purity": 750,
                            "weight": 50})
    def put(kind, mode="", source=None):
        return g.add_txn(0, {"kind": kind, "customer_id": cid,
                             "item_id": shelf, "weight": 4, "purity": 750,
                             "mode": mode, "source_delivery_id": source})

    normal_in = put("gold_in")
    normal_out = put("gold_out")
    ids = [normal_in, put("gold_in", "ret_shop", normal_out),
           normal_out, put("gold_out", "ret_cust"),
           put("gold_out", "return")]
    rows = {r["id"]: r for r in g.txns(0, 99)}
    normal_in, ret_us, normal_out, ret_customer, old_return = map(rows.get, ids)
    for a, b in ((normal_in, ret_us), (normal_out, ret_customer),
                 (normal_out, old_return)):
        assert (a["gold"], a["money"], a["pend"], a["weight"]) == (
            b["gold"], b["money"], b["pend"], b["weight"])
    assert normal_in["gold"] == -normal_out["gold"]
    assert next(i for i in g.items(0) if i["id"] == shelf)["weight"] == 46
    assert abs(next(c for c in g.customer_balances(0) if c["id"] == cid)["gold"]
               - normal_out["gold"]) < 1e-6
    assert [g._txn_lines(rows[i], 0)[0] for i in ids] == [
        "ورود جنس", "مرجوعی به ما", "خروج جنس", "مرجوعی به مشتری", "مرجوعی"]
    assert [rows[i]["mode"] for i in ids] == [
        "", "ret_shop", "", "ret_cust", "return"]


def run_ui():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(390, 844)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (srv.username, srv.password),
            await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")
        tab.drain_events(1.2)
        seed_tab(srv, tab)
        tab.drain_events(1.8)
        tab.eval_js("S.view='home';render()")
        tab.drain_events(0.4)
        buttons = tab.eval_js("Array.from(document.querySelectorAll('.quick-card .return-quick .qa')).map(b=>({text:b.textContent.trim(),kind:b.dataset.kind,mode:b.dataset.mode}))")
        assert buttons == [
            {"text": "مرجوعی به ما", "kind": "gold_in", "mode": "ret_shop"},
            {"text": "مرجوعی به مشتری", "kind": "gold_out", "mode": "ret_cust"}]
        for width in (390, 1280):
            tab.set_viewport(width, 844)
            layout = tab.eval_js("(()=>{let b=[...document.querySelectorAll('.quick-card .return-quick .qa')];let r=b.map(x=>x.getBoundingClientRect());return {sameRow:Math.abs(r[0].top-r[1].top)<2,inside:r.every(x=>x.left>=0&&x.right<=innerWidth)}})()")
            assert layout == {"sameRow": True, "inside": True}, (width, layout)
        for button in buttons:
            mode = button["mode"]
            tab.eval_js("document.querySelector('.quick-card [data-mode=\"%s\"]').click()" % mode)
            tab.drain_events(0.9)
            title = tab.eval_js("document.querySelector('#sheet .sh-h').textContent")
            stored_mode = tab.eval_js("document.querySelector('#t_mode').value")
            assert button["text"] in title and stored_mode == mode
            tab.eval_js("closeSheet()")
            tab.drain_events(0.3)
        labels = tab.eval_js("[opFa('gold_in',0,'ret_shop'),opFa('gold_out',0,'ret_cust'),opFa('gold_out',0,'return'),opFa('gold_in',0,''),opFa('gold_out',0,'')]")
        assert labels == ["مرجوعی به ما", "مرجوعی به مشتری", "مرجوعی",
                          "دریافت جنس", "پرداخت جنس"]
        customer = tab.eval_js("S.data.txns.find(t=>t.kind==='sell' && t.delivered && t.item_id).customer_id")
        tab.eval_js("document.querySelector('.quick-card [data-mode=\"ret_shop\"]').click()")
        tab.drain_events(0.7)
        tab.eval_js("document.getElementById('t_cust').value='%s';document.getElementById('t_cust').dispatchEvent(new Event('change',{bubbles:true}))" % customer)
        tab.drain_events(1.0)
        options = tab.eval_js("RETURN_PICK.rows.map(d=>({id:d.id,customer:d.customer_id,remaining:d.remaining}))")
        assert options and all(d["customer"] == customer and d["remaining"] > 0 for d in options), options
        tab.eval_js("document.getElementById('t_source').value=String(RETURN_PICK.rows[0].id);document.getElementById('t_source').dispatchEvent(new Event('change',{bubbles:true}))")
        tab.drain_events(0.5)
        chosen = tab.eval_js("({source:Number(document.getElementById('t_source').value),item:Number(document.getElementById('t_item').value),wage:Number(document.getElementById('t_wage').value),original:RETURN_PICK.rows[0].wage_val,filter:[...document.querySelectorAll('[data-act=return-filter]')].map(x=>x.textContent.trim())})")
        assert chosen["source"] == options[0]["id"] and chosen["item"] > 0, chosen
        assert chosen["wage"] == chosen["original"]
        assert chosen["filter"] == ["دیروز", "۳ روز اخیر", "هفته اخیر", "تاریخ دستی"]


def run_linked_returns():
    import gold_shop as g
    ali = g.save_customer(0, {"name": "علی مرجوعی"})
    other = g.save_customer(0, {"name": "مشتری دیگر"})
    ring = g.save_item(0, {"name": "حلقه آزمون", "cls": "gold",
                           "purity": 750, "weight": 30, "wage_pct": 3})
    base = {"trade": "item", "item_id": ring, "purity": 750,
            "wage_kind": "pct", "customer_id": ali}
    purchase = g.add_txn(0, dict(base, kind="gold_in", weight=10, wage_val=3))
    assert g.db().execute("SELECT wage_pct FROM gs_item WHERE id=?", (ring,)).fetchone()[0] == 3
    delivery = g.add_txn(0, dict(base, kind="gold_out", weight=10, wage_val=4))
    someone_else = g.add_txn(0, dict(base, kind="gold_out", customer_id=other,
                                     weight=1, wage_val=9))
    candidates = g.returnable_deliveries(0, ali)
    assert delivery in [d["id"] for d in candidates]
    assert someone_else not in [d["id"] for d in candidates]
    source = next(d for d in candidates if d["id"] == delivery)
    assert source["wage_val"] == 4 and source["remaining"] == 10
    ret = dict(base, kind="gold_in", mode="ret_shop",
               source_delivery_id=delivery, wage_val=4)
    first = g.add_txn(0, dict(ret, weight=4))
    assert g.db().execute("SELECT gold FROM gs_txn WHERE id=?", (first,)).fetchone()[0] == -4.16
    assert next(d for d in g.returnable_deliveries(0, ali)
                if d["id"] == delivery)["remaining"] == 6
    second = g.add_txn(0, dict(ret, weight=6))
    assert g.db().execute("SELECT gold FROM gs_txn WHERE id=?", (second,)).fetchone()[0] == -6.24
    effect = g.db().execute("SELECT SUM(gold) FROM gs_txn WHERE id IN (?,?)",
                            (first, second)).fetchone()[0]
    assert round(effect, 3) == -10.4
    assert delivery not in [d["id"] for d in g.returnable_deliveries(0, ali)]
    editing = next(d for d in g.returnable_deliveries(0, ali,
        g.today(), g.today(), editing_return_id=first) if d["id"] == delivery)
    assert editing["remaining"] == 4
    g.update_txn(0, first, dict(ret, weight=3))
    assert next(d for d in g.returnable_deliveries(0, ali)
                if d["id"] == delivery)["remaining"] == 1
    g.update_txn(0, first, dict(ret, weight=4))
    assert g.db().execute("SELECT wage_pct FROM gs_item WHERE id=?", (ring,)).fetchone()[0] == 3
    assert g.db().execute("SELECT source_delivery_id FROM gs_txn WHERE id=?", (first,)).fetchone()[0] == delivery
    first_row = next(r for r in g.txns(0, 200) if r["id"] == first)
    assert "تحویل #%s" % delivery in g._txn_lines(first_row, 0)[1]
    for bad in (dict(ret, weight=0.001), dict(ret, weight=1, customer_id=other),
                dict(ret, weight=1, item_id=purchase)):
        try:
            g.add_txn(0, bad)
        except g.GoldError:
            pass
        else:
            raise AssertionError("invalid return accepted: %r" % bad)
    try:
        g.delete_txn(0, delivery)
    except g.GoldError:
        pass
    else:
        raise AssertionError("delivery with returns deleted")
    days = [g.tehran_today() - timedelta(days=n) for n in (1, 2, 6, 9)]
    dated = [g.add_txn(0, dict(base, kind="gold_out", weight=1, wage_val=4,
                              day=day.isoformat())) for day in days]
    def found(frm, to):
        return {d["id"] for d in g.returnable_deliveries(0, ali, frm, to)}
    today = g.today()
    assert found(days[0].isoformat(), days[0].isoformat()) == {dated[0]}
    assert {dated[0], dated[1]}.issubset(found(days[1].isoformat(), today))
    assert dated[2] not in found(days[1].isoformat(), today)
    assert {dated[0], dated[1], dated[2]}.issubset(found(days[2].isoformat(), today))
    assert dated[3] not in found(days[2].isoformat(), today)
    assert found(days[3].isoformat(), days[2].isoformat()) == {dated[3], dated[2]}


if __name__ == "__main__":
    run_ledger()
    run_linked_returns()
    run_ui()
    print("gold two returns: ledger, stock, balances, receipts, history and UI passed")
