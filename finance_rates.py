"""Cached public exchange rates for the Finance mini app.

OMPFinex supplies the Iranian market prices (its ``IRR`` quote is returned in
rial-sized numbers even though the public label says toman), while the ECB
daily reference table supplies EUR/USD and TRY/EUR.  The browser only talks to
this same-origin adapter, so upstream CORS changes or a brief outage cannot
erase the last known-good rates.
"""

import json
import http.client
import math
import os
import socket
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urlsplit


OMP_URL = "https://api.ompfinex.com/v1/market"
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"


class FinanceRateError(Exception):
    pass


_CACHE = {"quote": None, "at": 0.0, "failed_at": 0.0, "error": None}
_LOCK = threading.Lock()


def _positive(value, label, low, high):
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise FinanceRateError("نرخ %s در پاسخ معتبر نبود" % label)
    if not math.isfinite(value) or not (low <= value <= high):
        raise FinanceRateError("نرخ %s در پاسخ معتبر نبود" % label)
    return value


def parse_omp_markets(payload):
    """Return the two prices Finance needs from an OMP market response."""
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise FinanceRateError("ساختار پاسخ OMPFinex معتبر نبود")
    found = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        base = (row.get("base_currency") or {}).get("id")
        quote = (row.get("quote_currency") or {}).get("id")
        if (base, quote) == ("USDT", "IRR"):
            found["USDT_IRR"] = row.get("last_price")
        elif (base, quote) == ("BTC", "USDT"):
            found["BTC_USDT"] = row.get("last_price")

    # OMP's IRR wire value is ten times the toman amount used throughout the
    # Finance UI (the cross-check BTC/IRR ÷ BTC/USDT gives the same value).
    usdt_rial = _positive(found.get("USDT_IRR"), "تتر", 10_000, 1_000_000_000)
    btc_usdt = _positive(found.get("BTC_USDT"), "بیت‌کوین", 1_000, 10_000_000)
    return {"USDT_IRR": usdt_rial / 10.0, "BTC_USDT": btc_usdt}


def parse_ecb_rates(blob):
    """Convert the ECB's EUR-base daily table to the app's USDT-base pairs."""
    try:
        root = ET.fromstring(blob)
    except (ET.ParseError, TypeError, ValueError):
        raise FinanceRateError("ساختار پاسخ ECB معتبر نبود")
    table = {}
    table_date = None
    for element in root.iter():
        currency = element.attrib.get("currency")
        if currency:
            table[currency] = element.attrib.get("rate")
        if element.attrib.get("time"):
            table_date = element.attrib["time"]
    eur_usd = _positive(table.get("USD"), "یورو", 0.2, 5)
    eur_try = _positive(table.get("TRY"), "لیر", 0.2, 1_000)
    return {
        "EUR_USDT": eur_usd,
        "TRY_USDT": eur_usd / eur_try,
        "tableDate": table_date,
    }


def _mss_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                    source_address=None, _all_errors=False):
    """socket.create_connection with TCP_MAXSEG set *before* connect.

    The production Docker bridge has an MTU black-hole on OMPFinex's CDN:
    TCP connects, but a normal-sized TLS ClientHello is never answered.  A
    1100-byte MSS completes TLS immediately.  Keeping the workaround on this
    one upstream avoids changing Docker networking for the rest of the app.
    """
    host, port = address
    errors = []
    mss = max(536, min(1160, int(os.environ.get("FINANCE_RATE_TCP_MSS", "1100"))))
    for family, socktype, proto, _canonname, sockaddr in socket.getaddrinfo(
            host, port, 0, socket.SOCK_STREAM):
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, mss)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            errors.clear()
            return sock
        except OSError as exc:
            errors.append(exc)
            if sock is not None:
                sock.close()
    if not errors:
        raise OSError("getaddrinfo returned no addresses")
    if _all_errors and hasattr(__builtins__, "ExceptionGroup"):
        raise ExceptionGroup("create_connection failed", errors)
    raise errors[-1]


class _MSSHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _mss_connection


def _read_omp(headers, timeout, limit):
    parsed = urlsplit(OMP_URL)
    conn = _MSSHTTPSConnection(parsed.hostname, parsed.port or 443,
                               timeout=timeout)
    try:
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        conn.request("GET", target, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise FinanceRateError("سرویس نرخ پاسخ معتبر نداد")
        body = response.read(limit + 1)
    finally:
        conn.close()
    return body


def _read(url, accept, limit):
    timeout = max(3, min(20, int(os.environ.get("FINANCE_RATE_TIMEOUT", "9"))))
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; MohsenFinanceRate/1.0)",
        "Accept": accept,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    if url == OMP_URL:
        body = _read_omp(headers, timeout, limit)
    else:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.getcode() != 200:
                raise FinanceRateError("سرویس نرخ پاسخ معتبر نداد")
            body = response.read(limit + 1)
    if len(body) > limit:
        raise FinanceRateError("پاسخ سرویس نرخ بیش از حد بزرگ بود")
    return body


def _fetch():
    omp_blob = _read(OMP_URL, "application/json", 4_000_000)
    try:
        omp = parse_omp_markets(json.loads(omp_blob.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise FinanceRateError("پاسخ OMPFinex قابل خواندن نبود")
    ecb = parse_ecb_rates(_read(ECB_URL, "application/xml,text/xml", 500_000))
    rates = dict(omp)
    rates.update({
        "USD_USDT": 1.0,
        "EUR_USDT": ecb["EUR_USDT"],
        "TRY_USDT": ecb["TRY_USDT"],
    })
    return {
        "rates": rates,
        "source": "OMPFinex + ECB",
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "marketDate": ecb.get("tableDate"),
        "stale": False,
    }


def get_rates(force=False):
    """Get a fresh/cached quote; preserve last-good data through outages."""
    if os.environ.get("FINANCE_RATE_ONLINE", "1").strip().lower() in {
            "0", "false", "no", "off"}:
        raise FinanceRateError("دریافت آنلاین نرخ غیرفعال است")
    ttl = max(60, min(900, int(os.environ.get("FINANCE_RATE_TTL", "300"))))
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get("quote")
        if cached and not force and now - _CACHE.get("at", 0) < ttl:
            return dict(cached)
        if (not force and _CACHE.get("error") and
                now - _CACHE.get("failed_at", 0) < 30):
            if cached:
                stale = dict(cached)
                stale.update(stale=True, error=_CACHE["error"])
                return stale
            raise FinanceRateError(_CACHE["error"])
    try:
        quote = _fetch()
    except Exception as exc:
        message = str(exc) if isinstance(exc, FinanceRateError) else "اتصال به سرویس نرخ برقرار نشد"
        with _LOCK:
            _CACHE["failed_at"] = now
            _CACHE["error"] = message
            cached = _CACHE.get("quote")
        if cached:
            stale = dict(cached)
            stale.update(stale=True, error="دریافت تازه ممکن نشد؛ آخرین نرخ حفظ شد")
            return stale
        raise FinanceRateError(message)
    with _LOCK:
        _CACHE.update(quote=quote, at=now, failed_at=0.0, error=None)
    return dict(quote)
