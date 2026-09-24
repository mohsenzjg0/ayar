#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Visual test and screenshots for Ayar Silver 3-way split, signs, and UI."""
import base64
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402
from _gold_demo_fixture import seed_tab         # noqa: E402


def main():
    out = pathlib.Path("/root/.gemini/antigravity-cli/brain/e6d10228-1493-46af-88c0-655d20e0d329/screenshots")
    out.mkdir(parents=True, exist_ok=True)
    shots = []

    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()

        # Login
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
        tab.drain_events(2.0)

        # Setup rates and test silver items / txns
        tab.eval_js("""
        (async function(){
            await api('rate', {day: S.today, gram18: 10000000, silver: 1000000, currencies: {USD: 900000}});
            var i925 = await api('item', {name: 'شمش نقره ۹۲۵ کارگاه', cls: 'silver', unit: 'silver:925', purity: 925, weight: 150});
            var i995 = await api('item', {name: 'شمش نقره ۹۹۵ سوئیسی', cls: 'silver', unit: 'silver:995', purity: 995, weight: 100});
            var i999 = await api('item', {name: 'ساچمه نقره ۹۹۹٫۹', cls: 'silver', unit: 'silver:999.9', purity: 999.9, weight: 200});
            var custId = S.data.customers[0].id;
            var bankId = S.data.banks[0].id;

            // Buy silver 925
            await api('txn', {kind: 'buy', trade: 'silver', unit: 'silver:925', item_id: i925.id, customer_id: custId, weight: 10, rate: 925092});
            // Sell silver 995
            await api('txn', {kind: 'sell', trade: 'silver', unit: 'silver:995', item_id: i995.id, customer_id: custId, weight: 5, rate: 995099});
            // Gold In silver 999.9
            await api('txn', {kind: 'gold_in', trade: 'silver', unit: 'silver:999.9', item_id: i999.id, customer_id: custId, weight: 12});
            // Gold Out silver 925
            await api('txn', {kind: 'gold_out', trade: 'silver', unit: 'silver:925', item_id: i925.id, customer_id: custId, weight: 3});
            // Money In & Out
            await api('txn', {kind: 'money_in', customer_id: custId, bank_id: bankId, total: 15000000});
            await api('txn', {kind: 'money_out', customer_id: custId, bank_id: bankId, total: 5000000});

            await api('state');
            render();
        })()
        """, await_promise=True, timeout=15)
        tab.drain_events(1.5)

        def take_shot(name, width, height, setup_js="", wait=1.0):
            tab.set_viewport(width, height)
            if setup_js:
                tab.eval_js(setup_js)
            tab.drain_events(wait)
            png = base64.b64decode(tab.screenshot_png_b64())
            target = out / f"{name}.png"
            target.write_bytes(png)
            shots.append(str(target))
            print(f"Captured: {target.name} ({width}x{height})")

        # 1. Desktop Dashboard / Home
        take_shot("desktop_dashboard", 1280, 800, "S.view='home';closeSheet();render();")

        # 2. Desktop Customer Statement (check signs in statement)
        take_shot("desktop_customer_statement", 1280, 800, "openCustomer(S.data.customers[0].id);")

        # 3. Desktop Transaction Form (Silver trade sheet showing 3 types and rates)
        take_shot("desktop_silver_form", 1280, 800, "txnSheet('buy', S.data.customers[0].id, null, 'silver', {});")

        # 4. Desktop Balance / Inventory (showing 3 independent silver stocks)
        take_shot("desktop_balance_view", 1280, 800, "closeSheet();S.view='bal';render();")

        # 5. Mobile Dashboard
        take_shot("mobile_dashboard", 390, 844, "S.view='home';closeSheet();render();")

        # 6. Mobile Customer Statement
        take_shot("mobile_customer_statement", 390, 844, "openCustomer(S.data.customers[0].id);")

        # 7. Mobile Silver Transaction Form (Entry with mandatory silver type)
        take_shot("mobile_silver_entry_form", 390, 844, "txnSheet('gold_in', S.data.customers[0].id, null, 'silver', {});")

    print(f"\nAll {len(shots)} screenshots captured in {out}")


if __name__ == "__main__":
    main()
