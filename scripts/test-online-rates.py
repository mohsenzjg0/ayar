#!/usr/bin/env python3
"""Deterministic contracts for Finance online rates and Ayar cache busting."""

import json
import os
import pathlib
import sys
import urllib.error

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import finance_rates as rates  # noqa: E402
import gold_shop as gold  # noqa: E402
from _test_server_harness import IsolatedServer  # noqa: E402


passed = failed = 0


def check(label, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print("PASS  " + label)
    else:
        failed += 1
        print("FAIL  %s: %s" % (label, detail))


omp = {
    "data": [
        {"base_currency": {"id": "USDT"}, "quote_currency": {"id": "IRR"},
         "last_price": "2027900"},
        {"base_currency": {"id": "BTC"}, "quote_currency": {"id": "USDT"},
         "last_price": "77588.0"},
    ]
}
parsed_omp = rates.parse_omp_markets(omp)
check("OMP wire quote is converted from rial-sized value to toman",
      parsed_omp == {"USDT_IRR": 202790.0, "BTC_USDT": 77588.0}, parsed_omp)

ecb_xml = b'''<?xml version="1.0"?>
<Envelope><Cube><Cube time="2026-08-28">
  <Cube currency="USD" rate="1.1643"/>
  <Cube currency="TRY" rate="56.1718"/>
</Cube></Cube></Envelope>'''
parsed_ecb = rates.parse_ecb_rates(ecb_xml)
check("ECB EUR and TRY crosses are converted to USDT-base pairs",
      abs(parsed_ecb["EUR_USDT"] - 1.1643) < 1e-9 and
      abs(parsed_ecb["TRY_USDT"] - (1.1643 / 56.1718)) < 1e-12,
      parsed_ecb)

saved_fetch = rates._fetch
saved_cache = dict(rates._CACHE)
saved_flag = os.environ.get("FINANCE_RATE_ONLINE")
try:
    os.environ["FINANCE_RATE_ONLINE"] = "1"
    rates._CACHE.update(quote=None, at=0.0, failed_at=0.0, error=None)
    sample = {
        "rates": {**parsed_omp, "USD_USDT": 1.0,
                  "EUR_USDT": parsed_ecb["EUR_USDT"],
                  "TRY_USDT": parsed_ecb["TRY_USDT"]},
        "source": "OMPFinex + ECB", "fetchedAt": "2026-08-29T00:00:00+00:00",
        "marketDate": "2026-08-28", "stale": False,
    }
    rates._fetch = lambda: sample
    first = rates.get_rates(force=True)
    rates._fetch = lambda: (_ for _ in ()).throw(OSError("offline"))
    fallback = rates.get_rates(force=True)
    check("a market outage returns the last known-good Finance quote",
          first["rates"] == fallback["rates"] and fallback["stale"] is True,
          fallback)
finally:
    rates._fetch = saved_fetch
    rates._CACHE.clear()
    rates._CACHE.update(saved_cache)
    if saved_flag is None:
        os.environ.pop("FINANCE_RATE_ONLINE", None)
    else:
        os.environ["FINANCE_RATE_ONLINE"] = saved_flag


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def getcode(self):
        return 200

    def read(self, _limit):
        return self.body


tgju_page = b'''
<tr data-market-row="geram18" data-price="217,464,000"></tr>
<tr data-market-row="mesghal" data-price="941,950,000"></tr>
<tr data-market-row="price_dollar_rl" data-price="2,006,000"></tr>'''
captured = {}
saved_urlopen = gold.urllib.request.urlopen
try:
    def fake_open(request, timeout=None):
        captured["url"] = request.full_url
        captured["cache"] = request.get_header("Cache-control")
        captured["pragma"] = request.get_header("Pragma")
        return Response(tgju_page)

    gold.urllib.request.urlopen = fake_open
    quote = gold._fetch_tgju_quote()
finally:
    gold.urllib.request.urlopen = saved_urlopen
check("Ayar bypasses the TGJU edge cache on every market poll",
      "?_ayar=" in captured.get("url", "") and captured.get("cache") == "no-cache"
      and captured.get("pragma") == "no-cache", captured)
check("Ayar still parses the cache-busted TGJU response",
      quote["values"]["gram18"] == 217_464_000, quote)

chartix_sample = b'{"status":"ok","price":100000000,"changes":{"7d":"3.5"}}'
try:
    def fake_chartix_open(request, timeout=None):
        if "chartix" in request.full_url:
            return Response(chartix_sample)
        return Response(tgju_page)
    gold.urllib.request.urlopen = fake_chartix_open
    ch_quote = gold._fetch_tgju_quote()
finally:
    gold.urllib.request.urlopen = saved_urlopen

check("Ayar uses Chartix for mesghal and calculates gram 18K",
      ch_quote["source"] == "chartix" and
      ch_quote["values"]["mesghal"] == 1_000_000_000 and
      abs(ch_quote["values"]["gram18"] - (1_000_000_000 / gold.MESGHAL_TO_GRAM18)) < 1e-6 and
      ch_quote["values"]["cur:USD"] == 2_006_000, ch_quote)


with IsolatedServer() as server:
    server.login()
    try:
        server.get("/api/finance/rates")
        endpoint_disabled = False
        endpoint_body = {}
    except urllib.error.HTTPError as exc:
        endpoint_disabled = exc.code == 503
        endpoint_body = json.loads(exc.read())
    check("same-origin Finance rate endpoint fails closed when disabled",
          endpoint_disabled and endpoint_body.get("ok") is False, endpoint_body)

print("\n%d passed, %d failed" % (passed, failed))
raise SystemExit(1 if failed else 0)
