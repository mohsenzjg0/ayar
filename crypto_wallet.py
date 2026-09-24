"""Disposable crypto wallets for the Telegram bot.

Purpose: the admin wants throwaway "pass-through" wallets — the bot mints a
fresh address on any major chain, the admin deposits to it, then tells the bot
a destination and it sweeps the funds out. No third-party custodial wallet, no
manual create/delete dance.

Design constraints (this server has 1GB RAM):
  - Every third-party crypto library is LAZILY imported inside the family that
    needs it, so a bot that never touches wallets pays zero RAM, and using only
    EVM never loads the Tron/Solana/Bitcoin stacks.
  - Private keys are encrypted at rest with Fernet (WALLET_ENC_KEY in .env);
    the plaintext key only ever exists in memory for the moment a send is
    signed. Nothing is logged.
  - All chain I/O is plain JSON-RPC / REST over urllib — no web3/solana-py
    heavyweight clients (Tron is the one exception: tronpy is small and its tx
    building is fiddly enough to be worth it).

Supported families (one secp256k1/ed25519 keypair per wallet row):
  - evm     : Ethereum, BSC, Polygon, Arbitrum, Optimism, Base, Avalanche-C
              — native coin + ERC-20 tokens (USDT/USDC). One address works on
              every EVM chain; the chain is chosen per wallet.
  - tron    : TRX native + TRC-20 (USDT).
  - bitcoin : BTC native, native SegWit (P2WPKH, bc1…).
  - solana  : SOL native + SPL tokens (USDT/USDC).
  - ton     : TON native + USDT jetton; optional text-comment (memo) on sends.

Public surface used by telegram_bot.py:
  wallet_available(), list_chain_groups(), get_chain(), create_wallet(),
  decrypt_secret(), get_balances(), get_balances_many_detailed(), send(),
  validate_address(), explorer_addr_url(), explorer_tx_url(), fmt_amount().
"""

import hashlib
import json
import os
import threading
import time
import urllib.request
import urllib.error

# ---------------------------------------------------------------------------
# Encryption of private keys at rest
# ---------------------------------------------------------------------------

_FERNET = None
_FERNET_TRIED = False


def _fernet():
    global _FERNET, _FERNET_TRIED
    if _FERNET_TRIED:
        return _FERNET
    _FERNET_TRIED = True
    key = os.environ.get("WALLET_ENC_KEY", "").strip()
    if not key:
        return None
    try:
        from cryptography.fernet import Fernet
        _FERNET = Fernet(key.encode())
    except Exception:
        _FERNET = None
    return _FERNET


def wallet_available():
    """The feature is usable only when an encryption key is configured — we
    never store a private key in plaintext."""
    return _fernet() is not None


def encrypt_secret(plaintext):
    f = _fernet()
    if not f:
        raise RuntimeError("WALLET_ENC_KEY not configured")
    return f.encrypt(plaintext.encode()).decode()


def decrypt_secret(token):
    f = _fernet()
    if not f:
        raise RuntimeError("WALLET_ENC_KEY not configured")
    return f.decrypt(token.encode()).decode()


def generate_enc_key():
    """One-off helper to mint a WALLET_ENC_KEY for .env."""
    from cryptography.fernet import Fernet
    return Fernet.generate_key().decode()


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------

# Several public RPCs 403 the stdlib urllib User-Agent; send a browser-ish one.
_UA = "Mozilla/5.0 (compatible; MohsenWallet/1.0)"

# Balance READS get a short timeout: a hung public node must never freeze the
# wallet UI for 25s — we fail over to the next node fast. Money-moving calls
# (broadcast etc.) keep the generous default.
_READ_TIMEOUT = 8

# Shared worker pool for fanning balance reads out in parallel (unified EVM =
# 7 networks at once instead of one after another). Lazily created; sized so
# a couple of concurrent wallet scans can overlap.
_POOL = None


def _pool():
    global _POOL
    if _POOL is None:
        from concurrent.futures import ThreadPoolExecutor
        _POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="cwallet")
    return _POOL


# Last RPC endpoint that answered, per chain — tried FIRST on the next call so
# one dead node in the list doesn't cost a timeout on every single read.
_RPC_PREF = {}


def _throttle_wait(exc):
    """Seconds this error asks us to wait, or 0 when it is not a rate limit.

    HTTP 429 means "you are asking too fast", which is a completely different
    thing from a node being down — and the difference matters most exactly
    where it used to be lost: a bulk sweep is ~20 requests per wallet, so the
    wallets at the end of the queue met a metered endpoint and the withdrawal
    was reported as «All aptos nodes failed» when nothing was wrong except our
    own pace."""
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
        try:
            after = float((exc.headers or {}).get("Retry-After") or 0)
        except (TypeError, ValueError, AttributeError):
            after = 0
        return max(after, 1.0)
    # Some gateways answer 200/JSON-RPC with the limit in the message instead.
    # Matched on words, never on the bare number: a transaction hash contains
    # "429" often enough, and re-broadcasting a REJECTED transfer is the one
    # thing this must never cause.
    text = str(exc).lower()
    if "too many requests" in text or "rate limit" in text or "rate-limit" in text:
        return 1.0
    return 0


def _try_urls(urls, pref_key, fn, attempts=1, max_wait=5.0):
    """Run fn(url) against each url, last-known-good first; remember the
    winner. Raises the last error if every endpoint fails.

    `attempts` > 1 repeats the WHOLE rotation when the failures were rate
    limits, after the wait the endpoint asked for (bounded by `max_wait` — a
    node may ask for a minute, but a withdrawal the admin is watching cannot
    sit that long). Only throttling is retried: a node that is down stays down
    a second later, so nothing else pays for the wait."""
    pref = _RPC_PREF.get(pref_key)
    ordered = ([pref] + [u for u in urls if u != pref]) if pref in urls else list(urls)
    answered = None      # a node that READ the request and refused it
    throttle = None      # a gateway that would not look at it at all
    for attempt in range(max(1, int(attempts))):
        wait = 0
        for url in ordered:
            try:
                res = fn(url)
                _RPC_PREF[pref_key] = url
                return res
            except Exception as e:
                pause = _throttle_wait(e)
                if pause:
                    throttle = e
                    if _RPC_PREF.get(pref_key) == url:
                        # Do not keep going back to the endpoint that is
                        # metering us just because it answered last time.
                        _RPC_PREF.pop(pref_key, None)
                else:
                    answered = e
                wait = max(wait, pause)
        if not wait or attempt >= max(1, int(attempts)) - 1:
            break
        time.sleep(min(wait * (attempt + 1), max_wait))
    # WHICH failure gets reported decides how long the next bug takes to find.
    # An exhausted free gateway saying "upgrade your plan" explains nothing
    # about a transaction a healthy node actually read and rejected — and for
    # two Aptos withdrawals it hid the real answer («the gas limit is below the
    # network minimum») behind an HTTP 429 that had nothing to do with it.
    if answered is not None:
        raise RuntimeError("All %s nodes failed: %s" % (pref_key, answered))
    if throttle is not None:
        raise RuntimeError(
            "Every %s endpoint is rate-limiting this server (HTTP 429) — the "
            "request never reached the chain. Wait a minute and try again."
            % pref_key)
    raise RuntimeError("All %s nodes failed: no endpoint configured" % pref_key)


def _http_json(url, payload=None, headers=None, timeout=25, method=None):
    data = None
    hdrs = {"Accept": "application/json", "User-Agent": _UA}
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs,
                                 method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode()
    return json.loads(raw) if raw.strip() else {}


def _http_text(url, data=None, timeout=25, method=None, headers=None):
    body = data.encode() if isinstance(data, str) else data
    hdrs = {"User-Agent": _UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs,
                                 method=method or ("POST" if body else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode().strip()
    except urllib.error.HTTPError as e:
        # str(HTTPError) is «HTTP Error 400: Bad Request» and nothing else, but
        # the REASON is in the body: a rejected broadcast comes back as
        # «sendrawtransaction RPC error: {"code":-26,"message":"dust"}». Losing
        # that turned a one-line diagnosis into a guessing game, so it is
        # carried into the exception every caller already reports.
        detail = ""
        try:
            detail = (e.read() or b"").decode("utf-8", "replace").strip()[:300]
        except Exception:
            pass
        if not detail:
            raise
        raise urllib.error.HTTPError(
            e.url, e.code, "%s: %s" % (e.reason, detail), e.headers, None) from None


def _rpc(url, method, params, timeout=25):
    """JSON-RPC 2.0 call; raises on error."""
    res = _http_json(url, {"jsonrpc": "2.0", "id": 1,
                           "method": method, "params": params}, timeout=timeout)
    if isinstance(res, dict) and res.get("error"):
        raise RuntimeError("RPC %s: %s" % (method, res["error"]))
    return res.get("result") if isinstance(res, dict) else res


def _rpc_batch_urls(urls, pref_key, calls, timeout=_READ_TIMEOUT, headers=None):
    """Run many JSON-RPC calls in one HTTP request.

    The return list is aligned with ``calls`` and contains ``None`` for an
    individual RPC error.  A transport/batch failure is retried against the
    next configured endpoint.  Keeping this helper family-neutral lets the
    realtime wallet monitor collapse EVM, TRON and Solana reads from hundreds
    of HTTP requests into a handful of bounded batches.
    """
    payload = [
        {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
        for i, (method, params) in enumerate(calls)
    ]

    def do(url):
        res = _http_json(url, payload, headers=headers, timeout=timeout)
        if not isinstance(res, list):
            raise RuntimeError("JSON-RPC batch unsupported")
        out = [None] * len(calls)
        for item in res:
            if (
                isinstance(item, dict)
                and isinstance(item.get("id"), int)
                and not item.get("error")
                and 0 <= item["id"] < len(calls)
            ):
                out[item["id"]] = item.get("result")
        if calls and not any(value is not None for value in out):
            raise RuntimeError("node returned no usable batch results")
        return out

    return _try_urls(urls, pref_key, do)


# ---------------------------------------------------------------------------
# Chain registry
# ---------------------------------------------------------------------------
# Each chain: family + display + native symbol/decimals + public RPC/API +
# explorer templates + token table {token_key: {symbol, decimals, address}}.
# RPCs are public, no-key endpoints; if one is flaky the whole list is tried.

ERC20_USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"

CHAINS = {
    # ---- EVM family ----
    "eth": {
        "family": "evm", "name": "Ethereum", "symbol": "ETH",
        "decimals": 18, "chain_id": 1, "emoji": "⟠",
        # Measured 2026-08-04: publicnode/llamarpc were refusing connections and
        # ankr/cloudflare answered 200 with an empty result, so EVERY Ethereum
        # read failed — which, before the balance readers learned to tell
        # "unreadable" from "zero", quietly erased mainnet assets from the card.
        "rpc": ["https://eth.drpc.org", "https://rpc.mevblocker.io",
                "https://eth-pokt.nodies.app", "https://eth.merkle.io",
                "https://1rpc.io/eth", "https://ethereum-rpc.publicnode.com",
                "https://rpc.ankr.com/eth", "https://cloudflare-eth.com"],
        "explorer_addr": "https://etherscan.io/address/%s",
        "explorer_tx": "https://etherscan.io/tx/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6, "address": ERC20_USDT},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"},
        },
    },
    "bsc": {
        "family": "evm", "name": "BNB", "symbol": "BNB",
        "decimals": 18, "chain_id": 56, "emoji": "🟡",
        # Network-wide validator minimum since the 0.05 Gwei rollout.  Some
        # public gateways (notably PublicNode) currently return 0x0 from
        # eth_gasPrice; signing that value turns an ordinary transfer into a
        # MegaFuel/gasless request which is rejected with "matching policy".
        "min_gas_price": 50_000_000,
        # Keep this list aligned with BNB Chain's maintained mainnet list.  The
        # old binance.org/numbered Defibit hosts still answer reads, but their
        # transaction gateways can apply a different (paymaster) policy and
        # reject an otherwise normal raw transaction.
        "rpc": ["https://bsc-rpc.publicnode.com",
                "https://bsc-dataseed.bnbchain.org",
                "https://bsc-dataseed-public.bnbchain.org",
                "https://bsc-dataseed.defibit.io"],
        # Reads and broadcasts deliberately have separate preference keys.
        # An endpoint being good for eth_getBalance does not mean its public
        # gateway permits eth_sendRawTransaction.
        "broadcast_rpc": ["https://bsc-rpc.publicnode.com",
                          "https://bsc-dataseed.bnbchain.org",
                          "https://bsc-dataseed-public.bnbchain.org",
                          "https://bsc-dataseed.defibit.io"],
        "explorer_addr": "https://bscscan.com/address/%s",
        "explorer_tx": "https://bscscan.com/tx/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 18,
                     "address": "0x55d398326f99059fF775485246999027B3197955"},
            "usdc": {"symbol": "USDC", "decimals": 18,
                     "address": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d"},
        },
    },
    "polygon": {
        "family": "evm", "name": "Polygon", "symbol": "POL",
        "decimals": 18, "chain_id": 137, "emoji": "🟣",
        "rpc": ["https://polygon-bor-rpc.publicnode.com", "https://polygon-rpc.com",
                "https://polygon.llamarpc.com"],
        "explorer_addr": "https://polygonscan.com/address/%s",
        "explorer_tx": "https://polygonscan.com/tx/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F"},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"},
        },
    },
    "arbitrum": {
        "family": "evm", "name": "Arbitrum", "symbol": "ETH",
        "decimals": 18, "chain_id": 42161, "emoji": "🔵",
        "rpc": ["https://arbitrum-one-rpc.publicnode.com", "https://arb1.arbitrum.io/rpc"],
        "explorer_addr": "https://arbiscan.io/address/%s",
        "explorer_tx": "https://arbiscan.io/tx/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9"},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"},
        },
    },
    "optimism": {
        "family": "evm", "name": "Optimism", "symbol": "ETH",
        "decimals": 18, "chain_id": 10, "emoji": "🔴",
        "rpc": ["https://optimism-rpc.publicnode.com", "https://mainnet.optimism.io"],
        "explorer_addr": "https://optimistic.etherscan.io/address/%s",
        "explorer_tx": "https://optimistic.etherscan.io/tx/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "0x94b008aA00579c1307B0EF2c499aD98a8ce58e58"},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85"},
        },
    },
    "base": {
        "family": "evm", "name": "Base", "symbol": "ETH",
        "decimals": 18, "chain_id": 8453, "emoji": "🔷",
        "rpc": ["https://base-rpc.publicnode.com", "https://mainnet.base.org"],
        "explorer_addr": "https://basescan.org/address/%s",
        "explorer_tx": "https://basescan.org/tx/%s",
        "tokens": {
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"},
        },
    },
    "avalanche": {
        "family": "evm", "name": "Avalanche", "symbol": "AVAX",
        "decimals": 18, "chain_id": 43114, "emoji": "🔺",
        "rpc": ["https://avalanche-c-chain-rpc.publicnode.com",
                "https://api.avax.network/ext/bc/C/rpc"],
        "explorer_addr": "https://snowtrace.io/address/%s",
        "explorer_tx": "https://snowtrace.io/tx/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "0x9702230A8Ea53601f5cD2dc00fDBc13d4dF4A8c7"},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E"},
        },
    },
    # ---- Tron ----
    "tron": {
        "family": "tron", "name": "TRON", "symbol": "TRX",
        "decimals": 6, "emoji": "🔻",
        "rpc": ["https://api.trongrid.io"],
        # Balance READS deliberately prefer a different host than signing does.
        # TronGrid rate-limits an unkeyed IP to roughly one request before it
        # starts answering 429, and a dozen monitored wallets blow through that
        # in seconds — which used to be silently reported as "balance is zero".
        # Reading from publicnode keeps TronGrid's quota for broadcasts.
        "read_rpc": ["https://tron-rpc.publicnode.com",
                     "https://api.trongrid.io",
                     "https://api.tronstack.io"],
        "explorer_addr": "https://tronscan.org/#/address/%s",
        "explorer_tx": "https://tronscan.org/#/transaction/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "TEkxiTehnzSmSe2XqrBj4w32RUN966rdz8"},
        },
    },
    # ---- Bitcoin ----
    "bitcoin": {
        "family": "bitcoin", "name": "Bitcoin", "symbol": "BTC",
        "decimals": 8, "emoji": "₿",
        "api": ["https://mempool.space/api", "https://blockstream.info/api"],
        "explorer_addr": "https://mempool.space/address/%s",
        "explorer_tx": "https://mempool.space/tx/%s",
        "tokens": {},
    },
    # ---- Litecoin ---- (Bitcoin family: P2WPKH native SegWit, ltc1… addresses)
    "litecoin": {
        "family": "bitcoin", "name": "Litecoin", "symbol": "LTC",
        "decimals": 8, "emoji": "Ł",
        # litecoinspace.org is a mempool.space fork → identical REST shape.
        "api": ["https://litecoinspace.org/api"],
        "explorer_addr": "https://litecoinspace.org/address/%s",
        "explorer_tx": "https://litecoinspace.org/tx/%s",
        "tokens": {},
        # marks the embit network params used for address/WIF derivation.
        "btc_network": "litecoin",
    },
    # ---- TON ----
    "ton": {
        "family": "ton", "name": "TON", "symbol": "TON",
        "decimals": 9, "emoji": "💎",
        # toncenter v2 = balance/seqno/broadcast; v3 = jetton-wallet lookup.
        "rpc": ["https://toncenter.com/api/v2"],
        "api_v3": "https://toncenter.com/api/v3",
        "explorer_addr": "https://tonviewer.com/%s",
        "explorer_tx": "https://tonviewer.com/transaction/%s",
        "tokens": {
            # Official Tether USD₮ jetton master on TON.
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"},
        },
    },
    # ---- Solana ----
    "solana": {
        "family": "solana", "name": "Solana", "symbol": "SOL",
        "decimals": 9, "emoji": "◎",
        "rpc": ["https://api.mainnet-beta.solana.com",
                "https://solana-rpc.publicnode.com"],
        "explorer_addr": "https://solscan.io/account/%s",
        "explorer_tx": "https://solscan.io/tx/%s",
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"},
        },
    },
    # ---- Aptos ----
    "aptos": {
        "family": "aptos", "name": "Aptos", "symbol": "APT",
        "decimals": 8, "emoji": "🅰",
        # Aptos speaks REST, not JSON-RPC, and every URL below is a `/v1` base.
        # Measured 2026-08-13: publicnode 404s, ankr and nodereal answer 403/401
        # without a key, drpc says Aptos is not on its free plan, and pontem was
        # down. 1rpc.io answered reads that morning and by evening refused
        # everything from this server ("you've reached the usage limit for your
        # current plan", then a Cloudflare 403) — it is dropped rather than left
        # in the rotation, because an endpoint that refuses to LOOK at a request
        # contributes nothing but a misleading error for the ones that did.
        "rpc": ["https://fullnode.mainnet.aptoslabs.com/v1",
                "https://api.mainnet.aptoslabs.com/v1"],
        "explorer_addr": "https://explorer.aptoslabs.com/account/%s?network=mainnet",
        "explorer_tx": "https://explorer.aptoslabs.com/txn/%s?network=mainnet",
        # Both are FUNGIBLE ASSETS, addressed by their metadata object, not
        # legacy `coin` types — symbol and decimals read back live from
        # 0x1::fungible_asset on 2026-08-13 rather than copied off a list.
        "tokens": {
            "usdt": {"symbol": "USDT", "decimals": 6,
                     "address": "0x357b0b74bc833e95a115ad22604854d6b0fca151"
                                "cecd94111770e5d6ffc9dc2b"},
            "usdc": {"symbol": "USDC", "decimals": 6,
                     "address": "0xbae207659db88bea0cbead6da0ed00aac12edcdda"
                                "169e591cd41c94180b46f3b"},
        },
    },
}

# All concrete EVM networks share ONE secp256k1 address, so a single wallet can
# receive on any of them. The unified "evm" pseudo-chain below is what the bot
# actually mints: one address, balances scanned across every member network,
# and each send routed to the concrete member the chosen asset lives on.
EVM_MEMBERS = ["eth", "bsc", "polygon", "arbitrum", "optimism", "base", "avalanche"]

CHAINS["evm"] = {
    "family": "evm", "unified": True, "members": EVM_MEMBERS,
    "name": "All EVM Networks", "symbol": "EVM", "decimals": 18, "emoji": "🧬",
    # blockscan searches an address across every chain — handy for one address
    # that lives on all of them.
    "explorer_addr": "https://blockscan.com/address/%s",
    "explorer_tx": "https://blockscan.com/tx/%s",
    "tokens": {},
}

# Menu grouping order (the create menu offers the ONE unified EVM option, not
# the seven separate networks).
CHAIN_GROUPS = [
    ("Popular", ["tron", "evm", "ton"]),
    ("Other", ["bitcoin", "litecoin", "solana", "aptos"]),
]


def get_chain(key):
    return CHAINS.get(key)


def list_chain_groups():
    out = []
    for title, keys in CHAIN_GROUPS:
        out.append((title, [(k, CHAINS[k]) for k in keys if k in CHAINS]))
    return out


def chain_token(chain_key, token_key):
    ch = CHAINS.get(chain_key) or {}
    return (ch.get("tokens") or {}).get(token_key)


def asset_meta(chain_key, token_key):
    """Resolve a (concrete chain, token) pair to display metadata. Used to
    reconstruct a balance line from a stored asset id without a network read."""
    ch = CHAINS.get(chain_key) or {}
    if not token_key or token_key == "native":
        return {"symbol": ch.get("symbol", "?"), "decimals": ch.get("decimals", 0),
                "network": ch.get("name", chain_key), "emoji": ch.get("emoji", "🪙"),
                "token_key": None, "chain": chain_key}
    meta = (ch.get("tokens") or {}).get(token_key)
    if not meta:
        return None
    return {"symbol": meta["symbol"], "decimals": meta["decimals"],
            "network": ch.get("name", chain_key), "emoji": ch.get("emoji", "🪙"),
            "token_key": token_key, "chain": chain_key}


# ---------------------------------------------------------------------------
# Amount formatting
# ---------------------------------------------------------------------------

def to_base_units(amount, decimals):
    """Human amount (str/float) -> integer base units, no float error."""
    from decimal import Decimal
    q = Decimal(str(amount)) * (Decimal(10) ** decimals)
    return int(q.to_integral_value(rounding="ROUND_DOWN"))


def from_base_units(raw, decimals):
    from decimal import Decimal
    return Decimal(int(raw)) / (Decimal(10) ** decimals)


def fmt_amount(raw, decimals, symbol=""):
    from decimal import Decimal
    v = from_base_units(raw, decimals)
    s = format(v.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return (s + " " + symbol).strip() if symbol else s


# Sensible DISPLAY precision per asset. The underlying `raw` is always exact and
# send math never uses this — it only controls how many decimals we SHOW so a
# wallet card isn't a wall of dust digits. Stablecoins need cents; BTC keeps
# full satoshi precision; everything else is trimmed. Hard-capped at 10.
_DISPLAY_DECIMALS = {
    "USDT": 2, "USDC": 2, "DAI": 2, "BUSD": 2, "TUSD": 2, "FDUSD": 2,
    "BTC": 8,
    "ETH": 6, "BNB": 6, "POL": 6, "MATIC": 6, "AVAX": 6,
    "SOL": 6, "TRX": 4, "TON": 6,
}
_DISPLAY_DECIMALS_DEFAULT = 6
_DISPLAY_DECIMALS_CAP = 10


def fmt_display(raw, decimals, symbol=""):
    """Number string for DISPLAY only: the exact value rounded DOWN to a sensible
    number of decimals for the asset (stablecoins 2, BTC 8, most others 4–6;
    hard cap 10), trailing zeros trimmed. `symbol` selects the precision but is
    NOT appended — callers render the symbol label themselves. If a genuinely
    non-zero balance would round to 0 at that precision, more decimals are shown
    (up to the cap) so a real balance is never displayed as 0. NEVER used for
    send amounts (that stays exact via fmt_amount / raw units)."""
    from decimal import Decimal, ROUND_DOWN
    raw = int(raw or 0)
    sym = (symbol or "").upper()
    pref = min(_DISPLAY_DECIMALS.get(sym, _DISPLAY_DECIMALS_DEFAULT),
               _DISPLAY_DECIMALS_CAP, decimals)
    hardcap = min(decimals, _DISPLAY_DECIMALS_CAP)
    v = from_base_units(raw, decimals)
    d = pref
    while True:
        q = Decimal(1).scaleb(-d) if d > 0 else Decimal(1)
        vv = v.quantize(q, rounding=ROUND_DOWN)
        if vv != 0 or raw == 0 or d >= hardcap:
            break
        d += 1
    s = format(vv, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("", "-0"):
        s = "0"
    return s


# ---------------------------------------------------------------------------
# Wallet creation (address derivation) — dispatch by family
# ---------------------------------------------------------------------------

def create_wallet(chain_key):
    """Returns {"address", "secret_plain", "family"} for a brand-new wallet on
    the chain. secret_plain is the raw private key/WIF/seed — the CALLER must
    encrypt it (encrypt_secret) before storing and then discard the plaintext."""
    ch = CHAINS.get(chain_key)
    if not ch:
        raise ValueError("unknown chain: %s" % chain_key)
    fam = ch["family"]
    if fam == "evm":
        return _evm_create()
    if fam == "tron":
        return _tron_create()
    if fam == "bitcoin":
        return _btc_create(chain_key)
    if fam == "solana":
        return _sol_create()
    if fam == "ton":
        return _ton_create()
    if fam == "aptos":
        return _aptos_create()
    raise ValueError("unsupported family: %s" % fam)


# ---------------------------------------------------------------------------
# Importing a wallet he already has — from its recovery words or its key
# ---------------------------------------------------------------------------
#
# Every import produces exactly what create_wallet produces — {"address",
# "secret_plain", "family"} with the secret in the SAME format that family's
# send path already reads — so an imported wallet is indistinguishable from a
# minted one everywhere downstream (monitor, withdraw, gas station, vault).
#
# Derivation paths are Trust Wallet's, because that is the wallet he would be
# copying words out of (and they are also what MetaMask/Phantom/Petra/Electrum
# use for the same coins):

_TON_ED25519_PREFIX = "ed25519:"

IMPORT_PATHS = {
    "evm": "m/44'/60'/0'/0/0",
    "tron": "m/44'/195'/0'/0/0",
    "bitcoin": "m/84'/0'/0'/0/0",
    "litecoin": "m/84'/2'/0'/0/0",
    "solana": "m/44'/501'/0'/0'",
    "ton": "m/44'/607'/0'",
    "aptos": "m/44'/637'/0'/0'/0'",
}

#: The chains an import can produce, in the order a picker shows them.
IMPORT_CHAINS = ["evm", "tron", "bitcoin", "litecoin", "solana", "ton", "aptos"]


class ImportError_(ValueError):
    """A phrase or key that cannot become a wallet — the message is Persian
    and meant to be shown as it is."""


def _ed25519_nacl_pair(seed32):
    """(public 32 bytes, NaCl-style private 64 bytes) from an Ed25519 seed."""
    from nacl.signing import SigningKey
    sk = SigningKey(bytes(seed32))
    pub = bytes(sk.verify_key)
    return pub, bytes(seed32) + pub


def _slip10_ed25519(seed, path):
    """SLIP-0010 Ed25519 derivation (hardened steps only, as the curve demands)."""
    import hmac as _hmac
    digest = _hmac.new(b"ed25519 seed", seed, hashlib.sha512).digest()
    key, chain = digest[:32], digest[32:]
    for part in path.split("/")[1:]:
        if not part.endswith("'"):
            raise ValueError("ed25519 paths are hardened only: %s" % path)
        index = (int(part[:-1]) + 0x80000000).to_bytes(4, "big")
        digest = _hmac.new(chain, b"\x00" + key + index, hashlib.sha512).digest()
        key, chain = digest[:32], digest[32:]
    return key


def normalize_phrase(phrase):
    """Words as typed on a phone: any spacing, capitals, Persian commas, line
    breaks, numbered lists («1. word»)."""
    text = (phrase or "").replace("‌", " ").replace("،", " ").replace(",", " ")
    words = []
    for w in text.split():
        w = w.strip().lower().strip(".)-:")
        if not w or w.isdigit():
            continue
        words.append(w)
    return words


def phrase_kind(phrase):
    """'bip39', 'ton' (a TON-native 24-word mnemonic) or None."""
    words = normalize_phrase(phrase)
    if len(words) not in (12, 15, 18, 21, 24):
        return None
    try:
        from embit import bip39
        if bip39.mnemonic_is_valid(" ".join(words)):
            return "bip39"
    except Exception:
        pass
    if len(words) == 24:
        try:
            from tonsdk.crypto import mnemonic_is_valid
            if mnemonic_is_valid(words):
                return "ton"
        except Exception:
            pass
    return None


def _from_secp_secret(family, chain_key, secret32):
    if family == "evm":
        from eth_account import Account
        acct = Account.from_key(secret32)
        return {"address": acct.address, "secret_plain": acct.key.hex(),
                "family": "evm"}
    if family == "tron":
        from tronpy.keys import PrivateKey
        pk = PrivateKey(bytes(secret32))
        return {"address": pk.public_key.to_base58check_address(),
                "secret_plain": pk.hex(), "family": "tron"}
    if family == "bitcoin":
        from embit import ec
        from embit.script import p2wpkh
        net = _btc_net(chain_key)
        key = ec.PrivateKey(bytes(secret32))
        return {"address": p2wpkh(key.get_public_key()).address(net),
                "secret_plain": key.wif(net), "family": "bitcoin"}
    raise ValueError(family)


def _from_ed_seed(family, seed32):
    if family == "solana":
        from solders.keypair import Keypair
        kp = Keypair.from_seed(bytes(seed32))
        return {"address": str(kp.pubkey()), "secret_plain": bytes(kp).hex(),
                "family": "solana"}
    if family == "aptos":
        secret = bytes(seed32).hex()
        return {"address": _aptos_address_of_pub(_aptos_pubkey_bytes(_aptos_key(secret))),
                "secret_plain": secret, "family": "aptos"}
    if family == "ton":
        secret = _TON_ED25519_PREFIX + bytes(seed32).hex()
        return {"address": _ton_wallet(secret).address.to_string(True, True, False),
                "secret_plain": secret, "family": "ton"}
    raise ValueError(family)


def import_from_phrase(phrase, chain_keys=None, passphrase=""):
    """{chain_key: wallet} for every requested chain the words can open.

    A BIP39 phrase opens every chain in IMPORT_CHAINS. A TON-native mnemonic
    (Tonkeeper, Tonhub — and the bot's own TON wallets) opens TON alone, as the
    v4r2 contract every TON wallet app shows for it.
    """
    kind = phrase_kind(phrase)
    if kind is None:
        n = len(normalize_phrase(phrase))
        if n not in (12, 15, 18, 21, 24):
            raise ImportError_("عبارت بازیابی باید ۱۲، ۱۵، ۱۸، ۲۱ یا ۲۴ کلمه باشد؛ %s کلمه آمد."
                              % str(n).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")))
        raise ImportError_("این کلمات یک عبارت بازیابی معتبر نیستند — یک کلمه اشتباه یا جابه‌جاست.")
    words = normalize_phrase(phrase)
    wanted = [c for c in (chain_keys or IMPORT_CHAINS) if c in IMPORT_CHAINS]
    if not wanted:
        raise ImportError_("هیچ شبکه‌ای انتخاب نشده.")
    out = {}
    if kind == "ton":
        if "ton" not in wanted:
            raise ImportError_("این ۲۴ کلمه مخصوص شبکهٔ TON است (مثل Tonkeeper) و فقط کیف‌پول TON را باز می‌کند.")
        out["ton"] = {"address": _ton_wallet(" ".join(words)).address.to_string(True, True, False),
                      "secret_plain": " ".join(words), "family": "ton"}
        return out
    from embit import bip39, bip32
    seed = bip39.mnemonic_to_seed(" ".join(words), password=passphrase or "")
    root = None
    for chain_key in wanted:
        family = CHAINS[chain_key]["family"]
        path = IMPORT_PATHS[chain_key]
        if family in ("evm", "tron", "bitcoin"):
            if root is None:
                root = bip32.HDKey.from_seed(seed)
            child = root.derive(path)
            out[chain_key] = _from_secp_secret(family, chain_key, child.key.secret)
        else:
            out[chain_key] = _from_ed_seed(family, _slip10_ed25519(seed, path))
    return out


def _hex_bytes(text, sizes):
    raw = text.strip()
    for prefix in ("ed25519-priv-", "0x", "0X"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    if raw.startswith("0x"):
        raw = raw[2:]
    try:
        b = bytes.fromhex(raw)
    except ValueError:
        return None
    return b if len(b) in sizes else None


def import_private_key(chain_key, text):
    """One wallet from a private key in whatever shape that chain's apps
    export it: hex for EVM/Tron/Aptos, WIF (or hex) for Bitcoin/Litecoin,
    base58 / hex / a JSON byte array for Solana, the 24 words for TON."""
    ch = CHAINS.get(chain_key)
    if not ch or chain_key not in IMPORT_CHAINS:
        raise ImportError_("شبکهٔ نامعتبر.")
    family = ch["family"]
    text = (text or "").strip()
    if not text:
        raise ImportError_("کلید خصوصی خالی است.")
    name = "EVM" if ch.get("unified") else ch["name"]
    bad = ImportError_("این کلید خصوصی برای %s معتبر نیست." % name)
    try:
        if family in ("evm", "tron"):
            b = _hex_bytes(text, (32,))
            if b is None:
                raise bad
            return _from_secp_secret(family, chain_key, b)
        if family == "bitcoin":
            b = _hex_bytes(text, (32,))
            if b is not None:
                return _from_secp_secret(family, chain_key, b)
            from embit import ec
            try:
                key = ec.PrivateKey.from_wif(text)
            except Exception:
                raise bad
            # The WIF's version byte says which chain it was written for.
            import base58 as _b58
            version = _b58.b58decode_check(text)[0]
            if version != _btc_net(chain_key)["wif"][0]:
                raise ImportError_("این کلید WIF مال شبکهٔ دیگری است، نه %s." % name)
            return _from_secp_secret(family, chain_key, key.secret)
        if family == "solana":
            raw = None
            if text.startswith("["):
                try:
                    raw = bytes(json.loads(text))
                except Exception:
                    raise bad
            if raw is None:
                raw = _hex_bytes(text, (32, 64))
            if raw is None:
                try:
                    import base58 as _b58
                    raw = _b58.b58decode(text)
                except Exception:
                    raise bad
            if len(raw) not in (32, 64):
                raise bad
            wallet = _from_ed_seed("solana", raw[:32])
            if len(raw) == 64 and raw[32:].hex() != _sol_keypair(wallet["secret_plain"]).pubkey().__bytes__().hex():
                raise ImportError_("کلید Solana خراب است — نیمهٔ عمومی‌اش با نیمهٔ خصوصی جور نیست.")
            return wallet
        if family == "aptos":
            b = _hex_bytes(text, (32,))
            if b is None:
                raise bad
            return _from_ed_seed("aptos", b)
        if family == "ton":
            b = _hex_bytes(text, (32, 64))
            if b is not None:
                return _from_ed_seed("ton", b[:32])
            got = import_from_phrase(text, ["ton"])
            return got["ton"]
    except ImportError_:
        raise
    except Exception:
        raise bad
    raise bad


def validate_address(chain_key, address):
    ch = CHAINS.get(chain_key)
    if not ch:
        return False
    fam = ch["family"]
    address = (address or "").strip()
    try:
        if fam == "evm":
            return _evm_valid(address)
        if fam == "tron":
            return _tron_valid(address)
        if fam == "bitcoin":
            return _btc_valid(address, chain_key)
        if fam == "solana":
            return _sol_valid(address)
        if fam == "ton":
            return _ton_valid(address)
        if fam == "aptos":
            return _aptos_valid(address)
    except Exception:
        return False
    return False


def _tag(items, chain_key):
    """Stamp each balance item with the CONCRETE chain to send from and its
    display network name, so callers uniformly know where an asset lives."""
    ch = CHAINS.get(chain_key) or {}
    for it in items:
        it["chain"] = chain_key
        it["network"] = ch.get("name", chain_key)
    return items


# Short-lived balance cache: (chain, address) -> (ts, items). Lets the UI
# reuse a read the deposit monitor (or a previous tap) did seconds ago instead
# of hitting the network again. Money-moving code paths never rely on this —
# send() re-reads balances on-chain when it builds the transaction.
_BAL_CACHE = {}


def _cache_put(chain_key, address, items):
    _BAL_CACHE[(chain_key, address)] = (time.time(), [dict(it) for it in items])
    # keep it tiny — a handful of wallets, not a leak
    if len(_BAL_CACHE) > 200:
        oldest = sorted(_BAL_CACHE.items(), key=lambda kv: kv[1][0])[:100]
        for k, _v in oldest:
            _BAL_CACHE.pop(k, None)


def cached_balances(chain_key, address, max_age):
    """Cached balance items no older than max_age seconds, else None."""
    e = _BAL_CACHE.get((chain_key, address))
    if e and time.time() - e[0] <= max_age:
        return [dict(it) for it in e[1]]
    return None


def get_balances(chain_key, address, cache_age=0):
    """Returns balance items:
      {"key","symbol","raw","decimals","amount","is_native","chain","network"}
    where "chain" is the concrete network to send that asset from (== chain_key
    for single-network wallets, or the member network for a unified EVM wallet).

    Unified "evm" wallets scan every EVM member network IN PARALLEL and return
    only the funded assets across all of them. Single-network wallets always
    include the native coin (even at zero) plus any funded token.

    cache_age > 0 allows returning a recent cached read (that many seconds
    old) instead of touching the network — for UI screens, never for sends."""
    return get_balances_detailed(chain_key, address, cache_age)["items"]


def get_balances_detailed(chain_key, address, cache_age=0):
    """get_balances plus WHICH networks the answer actually covers:

        {"items": [...], "read": ["bsc", …], "failed": ["polygon", …]}

    `read` lists the concrete networks whose asset set is authoritative —
    an asset absent there really is absent. `failed` lists the ones that could
    not be reached, whose assets are simply UNKNOWN this round.

    The distinction is the whole point: a unified EVM wallet spans seven
    networks, and treating one flaky network's assets as "gone" is how a live
    balance silently disappeared from the card and how the monitor announced
    withdrawals that never happened."""
    ch = CHAINS.get(chain_key)
    if not ch:
        return {"items": [], "read": [], "failed": []}
    if cache_age > 0:
        hit = cached_balances(chain_key, address, cache_age)
        if hit is not None:
            return {"items": hit, "read": _scopes_of(chain_key), "failed": []}
    if ch.get("unified"):
        members = list(ch.get("members", []))
        futs = [(m, _pool().submit(_evm_balances, m, address)) for m in members]
        out, read, failed = [], [], []
        for member, fut in futs:
            try:
                items = fut.result()
            except Exception:
                failed.append(member)   # a flaky network shouldn't hide the others
                continue
            read.append(member)
            for it in _tag(items, member):
                # Across seven networks, drop the zero natives so the card isn't
                # a wall of "0 ETH / 0 BNB / …"; keep everything with funds.
                if it["is_native"] and it["raw"] == 0:
                    continue
                out.append(it)
        if read:
            _cache_put(chain_key, address, out)
        return {"items": out, "read": read, "failed": failed}
    fam = ch["family"]
    if fam == "evm":
        out = _tag(_evm_balances(chain_key, address), chain_key)
    elif fam == "tron":
        out = _tag(_tron_balances(chain_key, address), chain_key)
    elif fam == "bitcoin":
        out = _tag(_btc_balances(chain_key, address), chain_key)
    elif fam == "solana":
        out = _tag(_sol_balances(chain_key, address), chain_key)
    elif fam == "ton":
        out = _tag(_ton_balances(chain_key, address), chain_key)
    elif fam == "aptos":
        out = _tag(_aptos_balances(chain_key, address), chain_key)
    else:
        return {"items": [], "read": [], "failed": []}
    _cache_put(chain_key, address, out)
    return {"items": out, "read": [chain_key], "failed": []}


def get_balances_many_detailed(requests):
    """Batch-aware equivalent of :func:`get_balances_detailed`.

    ``requests`` contains ``{"id", "chain", "address"}`` dictionaries and the
    returned mapping is keyed by that caller-provided id.  EVM networks, TRON,
    Solana and TON are collapsed into bounded multi-address requests.  Other
    families retain their proven individual readers but run concurrently.

    Every result still carries ``read`` versus ``failed`` scopes.  The caller
    can therefore preserve the last known value for an unreadable network and
    must never turn a rate limit or RPC outage into a false zero.
    """
    normalized = []
    seen_ids = set()
    for index, request in enumerate(requests or []):
        key = request.get("id", index)
        chain_key = str(request.get("chain") or "")
        address = str(request.get("address") or "")
        if key in seen_ids:
            raise ValueError("duplicate balance-batch id")
        seen_ids.add(key)
        normalized.append({"id": key, "chain": chain_key, "address": address})

    results = {
        item["id"]: {"items": [], "read": [], "failed": []}
        for item in normalized
    }
    groups = {}
    for item in normalized:
        groups.setdefault(item["chain"], []).append(item)

    jobs = []
    for chain_key, entries in groups.items():
        chain = CHAINS.get(chain_key) or {}
        addresses = [entry["address"] for entry in entries]
        if chain.get("unified"):
            for member in chain.get("members") or []:
                jobs.append((
                    "evm-member",
                    member,
                    entries,
                    _pool().submit(_evm_balances_many, member, addresses),
                ))
        elif chain.get("family") == "evm":
            jobs.append((
                "single",
                chain_key,
                entries,
                _pool().submit(_evm_balances_many, chain_key, addresses),
            ))
        elif chain.get("family") == "tron":
            jobs.append((
                "single",
                chain_key,
                entries,
                _pool().submit(_tron_balances_many, chain_key, addresses),
            ))
        elif chain.get("family") == "solana":
            jobs.append((
                "single",
                chain_key,
                entries,
                _pool().submit(_sol_balances_many, chain_key, addresses),
            ))
        elif chain.get("family") == "ton":
            jobs.append((
                "single",
                chain_key,
                entries,
                _pool().submit(_ton_balances_many, chain_key, addresses),
            ))
        else:
            for entry in entries:
                jobs.append((
                    "individual",
                    chain_key,
                    [entry],
                    _pool().submit(
                        get_balances_detailed,
                        chain_key,
                        entry["address"],
                    ),
                ))

    for kind, scope, entries, future in jobs:
        try:
            value = future.result()
        except Exception as exc:
            value = None
            error = str(exc)[:240]
        else:
            error = ""

        if kind == "individual":
            entry = entries[0]
            if isinstance(value, dict) and value.get("read"):
                results[entry["id"]] = value
            else:
                results[entry["id"]] = {
                    "items": [],
                    "read": [],
                    "failed": _scopes_of(entry["chain"]),
                    "error": error or str((value or {}).get("error") or "read failed"),
                }
            continue

        batch = value if isinstance(value, dict) else {}
        for entry in entries:
            one = batch.get(entry["address"]) or {}
            if one.get("error") or "items" not in one:
                results[entry["id"]]["failed"].append(scope)
                results[entry["id"]]["error"] = (
                    one.get("error") or error or "%s read failed" % scope
                )
                continue
            tagged = _tag([dict(item) for item in one["items"]], scope)
            results[entry["id"]]["read"].append(scope)
            if kind == "evm-member":
                tagged = [
                    item for item in tagged
                    if not (item["is_native"] and int(item["raw"] or 0) == 0)
                ]
            results[entry["id"]]["items"].extend(tagged)

    for entry in normalized:
        scan = results[entry["id"]]
        if scan["read"]:
            _cache_put(entry["chain"], entry["address"], scan["items"])
    return results


def _scopes_of(chain_key):
    """The concrete networks a wallet of this chain holds assets on."""
    ch = CHAINS.get(chain_key) or {}
    return list(ch.get("members", [])) if ch.get("unified") else [chain_key]


def send(chain_key, secret_plain, to_address, token_key=None,
         amount=None, sweep=False, memo=None,
         fee_payer_secret=None, drain_to=None):
    """Broadcast a transfer. token_key=None => native coin.
    sweep=True => send the entire available balance (max, minus fees for the
    native coin). amount is a human string/number, ignored when sweep=True.
    memo: optional text comment — only TON uses it (exchanges require it to
    credit deposits); other families ignore it.
    fee_payer_secret: gas-station key that pays the network fee instead of the
    sending wallet. Only Solana can do this natively; other families ignore it
    (they are funded ahead of time by the gas station instead).
    drain_to: on a sweep, where to return whatever the wallet still holds after
    the transfer, so nothing is left stranded. Solana does it inside the same
    transaction; the other families need a follow-up tx (see smart_withdraw).
    Returns {"txid", "explorer_url", "sent_raw", "decimals", "symbol"}."""
    ch = CHAINS.get(chain_key)
    if not ch:
        raise ValueError("unknown chain")
    if not validate_address(chain_key, to_address):
        raise ValueError("Invalid destination")
    fam = ch["family"]
    if fam == "evm":
        r = _evm_send(chain_key, secret_plain, to_address, token_key, amount, sweep)
    elif fam == "tron":
        r = _tron_send(chain_key, secret_plain, to_address, token_key, amount, sweep)
    elif fam == "bitcoin":
        r = _btc_send(chain_key, secret_plain, to_address, amount, sweep)
    elif fam == "solana":
        if token_key:
            r = _sol_send_spl(chain_key, secret_plain, to_address, token_key,
                              amount, sweep, fee_payer_secret=fee_payer_secret,
                              drain_to=drain_to)
        else:
            r = _sol_send(chain_key, secret_plain, to_address, token_key, amount,
                          sweep, fee_payer_secret=fee_payer_secret)
    elif fam == "ton":
        r = _ton_send(chain_key, secret_plain, to_address, token_key, amount, sweep, memo)
    elif fam == "aptos":
        r = _aptos_send(chain_key, secret_plain, to_address, token_key, amount, sweep)
    else:
        raise ValueError("unsupported family")
    r["explorer_url"] = explorer_tx_url(chain_key, r["txid"])
    return r


def explorer_addr_url(chain_key, address):
    ch = CHAINS.get(chain_key) or {}
    t = ch.get("explorer_addr")
    return (t % address) if t else ""


def explorer_tx_url(chain_key, txid):
    ch = CHAINS.get(chain_key) or {}
    t = ch.get("explorer_tx")
    return (t % txid) if t else ""


# ===========================================================================
# EVM family (secp256k1; one address, many chains)
# ===========================================================================

# ERC-20 function selectors (keccak256(sig)[:4]) — hardcoded so we need no ABI
# encoder / web3.
_SEL_TRANSFER = "a9059cbb"   # transfer(address,uint256)
_SEL_BALANCEOF = "70a08231"  # balanceOf(address)


def _evm_create():
    from eth_account import Account
    acct = Account.create()
    return {"address": acct.address,
            "secret_plain": acct.key.hex(),
            "family": "evm"}


def _evm_valid(address):
    import re
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", address or ""):
        return False
    return True


def _evm_checksum(address):
    """EIP-55 form of an address, for the fields of a transaction we SIGN.

    eth_account validates `to` with `is_checksum_address`, which rejects an
    all-lowercase address just as hard as a corrupt one — the only error it
    gives back is "Transaction had invalid fields: {'to': ...}", which reads
    like the address is bad when it is merely unmixed. Addresses reach us in
    whatever case they were pasted in (block explorers and exchanges hand out
    lowercase freely), so every address is normalised on the way into a tx.
    An address that is not 20 hex bytes is left alone, so a genuinely wrong
    destination still fails where it is validated instead of here.
    """
    if not _evm_valid((address or "").strip()):
        return address
    from eth_utils import to_checksum_address
    return to_checksum_address(address.strip())


def _evm_rpc_call(chain_key, method, params, timeout=25):
    ch = CHAINS[chain_key]
    return _try_urls(_evm_rpc_urls(chain_key), chain_key,
                     lambda url: _rpc(url, method, params, timeout=timeout))


def _evm_rpc_urls(chain_key, broadcast=False):
    """Return RPCs for an EVM chain, with an optional deployment override.

    Production can set e.g. BSC_RPC_URLS for reads and
    BSC_BROADCAST_RPC_URLS for transaction-capable/provider-keyed endpoints.
    Values are comma separated.  Keeping these out of the source also avoids
    ever committing a paid provider key.
    """
    ch = CHAINS[chain_key]
    suffix = "_BROADCAST_RPC_URLS" if broadcast else "_RPC_URLS"
    raw = os.environ.get(chain_key.upper() + suffix, "")
    urls = [u.strip() for u in raw.split(",") if u.strip()]
    if urls:
        return urls
    if broadcast:
        return list(ch.get("broadcast_rpc") or ch["rpc"])
    return list(ch["rpc"])


def _evm_broadcast(chain_key, raw_hex, tx_hash, timeout=25):
    """Broadcast an already-signed transaction safely and idempotently.

    Public RPC gateways sometimes accept a transaction but lose the HTTP
    response.  Retrying then yields ``already known`` (or even ``nonce too
    low``), which used to be reported as a failed transfer.  The locally known
    signed-transaction hash lets us recognize that outcome and verify it on
    chain/mempool before telling the caller the send failed.
    """
    urls = _evm_rpc_urls(chain_key, broadcast=True)
    pref_key = chain_key + ":broadcast"
    pref = _RPC_PREF.get(pref_key)
    ordered = ([pref] + [u for u in urls if u != pref]) if pref in urls else urls
    last = None

    for url in ordered:
        try:
            result = _rpc(url, "eth_sendRawTransaction", [raw_hex], timeout=timeout)
            _RPC_PREF[pref_key] = url
            # Standards-compliant nodes return the same hash.  If a gateway
            # returns an empty result after accepting, our local hash is still
            # the authoritative transaction identifier.
            return result or tx_hash
        except Exception as e:
            last = e
            msg = str(e).lower()
            if "already known" in msg or "known transaction" in msg \
                    or "already imported" in msg:
                _RPC_PREF[pref_key] = url
                return tx_hash

    # A timeout/lost response may mean one node accepted the transaction.  Ask
    # every provider for the exact local hash before declaring failure.  This
    # also handles a later provider replying "nonce too low" after acceptance.
    for url in ordered:
        try:
            found = _rpc(url, "eth_getTransactionByHash", [tx_hash],
                         timeout=min(timeout, _READ_TIMEOUT))
            if found:
                _RPC_PREF[pref_key] = url
                return tx_hash
        except Exception:
            pass

    raise RuntimeError("Broadcasting %s failed across %d nodes: %s" %
                       (chain_key, len(ordered), last))


def _evm_rpc_batch(chain_key, calls, timeout=_READ_TIMEOUT):
    """One HTTP round trip for many JSON-RPC calls (native + every token
    balance together). calls = [(method, params), …]; returns a result list in
    the same order, None where an individual call errored. Falls back to
    sequential single calls if the node rejects batch requests."""
    try:
        return _rpc_batch_urls(
            _evm_rpc_urls(chain_key), chain_key, calls, timeout=timeout
        )
    except Exception:
        out = []
        for m, p in calls:
            try:
                out.append(_evm_rpc_call(chain_key, m, p, timeout=timeout))
            except Exception:
                out.append(None)
        return out


def _evm_balances_many(chain_key, addresses):
    """Read one concrete EVM network for many wallet addresses efficiently.

    Public EVM gateways generally cap JSON-RPC batches at 100 calls.  Each
    address needs one native read plus the configured official tokens, so the
    chunks below stay under that cap.  Failure is isolated per address: one
    bad token call makes that address/network unknown, never falsely zero.
    """
    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    unique = list(dict.fromkeys(str(address) for address in addresses))
    per_address = 1 + len(tokens)
    chunk_size = max(1, 100 // per_address)
    output = {}

    for start in range(0, len(unique), chunk_size):
        chunk = unique[start:start + chunk_size]
        calls = []
        for address in chunk:
            calls.append(("eth_getBalance", [address, "latest"]))
            owner = _addr_no0x_padded(address)
            for _token_key, meta in tokens:
                data = _SEL_BALANCEOF + owner
                calls.append((
                    "eth_call",
                    [{"to": meta["address"], "data": "0x" + data}, "latest"],
                ))
        try:
            results = _rpc_batch_urls(
                _evm_rpc_urls(chain_key),
                chain_key + ":wallet-monitor",
                calls,
                timeout=_READ_TIMEOUT,
            )
        except Exception as exc:
            for address in chunk:
                output[address] = {"error": str(exc)[:240]}
            continue

        for index, address in enumerate(chunk):
            values = results[
                index * per_address:(index + 1) * per_address
            ]
            if len(values) != per_address or any(value is None for value in values):
                output[address] = {
                    "error": "incomplete %s balance batch" % chain_key
                }
                continue
            native = _hex_to_int(values[0])
            items = [{
                "key": None,
                "symbol": ch["symbol"],
                "raw": native,
                "decimals": ch["decimals"],
                "amount": fmt_amount(native, ch["decimals"]),
                "is_native": True,
            }]
            for (token_key, meta), value in zip(tokens, values[1:]):
                raw = _hex_to_int(value)
                if raw > 0:
                    items.append({
                        "key": token_key,
                        "symbol": meta["symbol"],
                        "raw": raw,
                        "decimals": meta["decimals"],
                        "amount": fmt_amount(raw, meta["decimals"]),
                        "is_native": False,
                    })
            output[address] = {"items": items}
    return output


def _evm_call_readonly(chain_key, to, data):
    return _evm_rpc_call(chain_key, "eth_call",
                         [{"to": to, "data": "0x" + data}, "latest"])


def _hex_to_int(h):
    if h in (None, "0x", ""):
        return 0
    return int(h, 16)


def _addr_no0x_padded(address):
    return address.lower().replace("0x", "").rjust(64, "0")


def _evm_token_balance(chain_key, token_addr, owner):
    data = _SEL_BALANCEOF + _addr_no0x_padded(owner)
    res = _evm_call_readonly(chain_key, token_addr, data)
    return _hex_to_int(res)


def _evm_balances(chain_key, address):
    """Native + every token balance in a SINGLE batched round trip."""
    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    calls = [("eth_getBalance", [address, "latest"])]
    for _tk, meta in tokens:
        data = _SEL_BALANCEOF + _addr_no0x_padded(address)
        calls.append(("eth_call", [{"to": meta["address"], "data": "0x" + data},
                                   "latest"]))
    results = _evm_rpc_batch(chain_key, calls)
    if results[0] is None:
        raise RuntimeError("Failed to read %s balance" % chain_key)
    native = _hex_to_int(results[0])
    out = [{"key": None, "symbol": ch["symbol"], "raw": native,
            "decimals": ch["decimals"],
            "amount": fmt_amount(native, ch["decimals"]), "is_native": True}]
    for (tk, meta), res in zip(tokens, results[1:]):
        if res is None:
            # A token call that errored is UNKNOWN, not zero. Dropping it here
            # made a funded wallet look like it had just been emptied.
            raise RuntimeError("Failed to read %s %s balance"
                               % (chain_key, meta["symbol"]))
        bal = _hex_to_int(res)
        if bal > 0:
            out.append({"key": tk, "symbol": meta["symbol"], "raw": bal,
                        "decimals": meta["decimals"],
                        "amount": fmt_amount(bal, meta["decimals"]),
                        "is_native": False})
    return out


def _evm_gas_price(chain_key):
    """Return a usable legacy gas price, never a provider's bogus zero.

    A zero legacy gas price has special gas-sponsorship semantics on BSC.  It
    must never be signed for a normal self-funded transfer.  Gas-price probing
    has its own preferred endpoint so a fast-but-broken quote cannot poison
    balance/nonce RPC selection (or vice versa).
    """
    ch = CHAINS[chain_key]
    floor = int(ch.get("min_gas_price", 0) or 0)
    urls = _evm_rpc_urls(chain_key)
    pref_key = chain_key + ":gas-price"
    pref = _RPC_PREF.get(pref_key)
    ordered = ([pref] + [u for u in urls if u != pref]) if pref in urls else urls
    last = None
    for url in ordered:
        try:
            price = _hex_to_int(_rpc(url, "eth_gasPrice", [], timeout=_READ_TIMEOUT))
            if price <= 0:
                raise RuntimeError("eth_gasPrice returned zero")
            _RPC_PREF[pref_key] = url
            return max(price, floor)
        except Exception as e:
            last = e
    # BSC has a published network-wide floor, so it is safer to use that known
    # non-zero value than accidentally create a sponsored transaction.  Other
    # chains without a configured floor fail closed.
    if floor > 0:
        return floor
    raise RuntimeError("Failed to read gas price on %s: %s" %
                       (chain_key, last))


def _evm_effective_gas_price(chain_key):
    """The gas price a transaction will ACTUALLY be signed with: the network
    quote plus 20% headroom so a slightly rising base fee doesn't strand it.

    The gas station quotes fees through this same function, so the amount it
    refuels an address with and the amount the send then spends cannot drift
    apart — a mismatch there is exactly what strands a wallet mid-withdrawal.
    """
    gas_price = _evm_gas_price(chain_key)
    return gas_price + gas_price // 5


def _evm_send(chain_key, secret, to, token_key, amount, sweep):
    from eth_account import Account
    ch = CHAINS[chain_key]
    acct = Account.from_key(secret)
    frm = acct.address
    to = _evm_checksum(to)
    nonce = _hex_to_int(_evm_rpc_call(chain_key, "eth_getTransactionCount",
                                      [frm, "pending"]))
    gas_price = _evm_effective_gas_price(chain_key)
    if gas_price <= 0:  # defensive invariant: never sign a gasless tx here
        raise RuntimeError("Invalid gas price; transaction was not signed")

    if token_key:
        meta = chain_token(chain_key, token_key)
        if not meta:
            raise ValueError("This token is not configured on this network")
        bal = _evm_token_balance(chain_key, meta["address"], frm)
        value = bal if sweep else to_base_units(amount, meta["decimals"])
        if value <= 0 or value > bal:
            raise ValueError("Insufficient token balance")
        data = (_SEL_TRANSFER + _addr_no0x_padded(to)
                + format(value, "064x"))
        tx = {"to": _evm_checksum(meta["address"]), "value": 0,
              "data": "0x" + data}
        gas_limit = _evm_estimate_gas(chain_key, frm, meta["address"], 0, data)
        # A token send needs the native coin for gas — make the failure legible.
        native = _hex_to_int(_evm_rpc_call(chain_key, "eth_getBalance", [frm, "latest"]))
        if native < gas_limit * gas_price:
            raise ValueError(
                "This address needs some %s for network fees "
                "(currently %s)." % (
                    ch["symbol"], fmt_amount(native, ch["decimals"], ch["symbol"])))
        sent_raw, sent_dec, sent_sym = value, meta["decimals"], meta["symbol"]
    else:
        bal = _hex_to_int(_evm_rpc_call(chain_key, "eth_getBalance", [frm, "latest"]))
        gas_limit = _evm_native_gas_limit(chain_key, frm, to, bal)
        fee = gas_limit * gas_price
        if sweep:
            value = bal - fee
            if value <= 0:
                raise ValueError("Insufficient balance to cover the network fee")
        else:
            value = to_base_units(amount, ch["decimals"])
            if value + fee > bal:
                # Asking for the whole balance is not an error, it is a sweep.
                # The fee for moving the native coin can only come OUT of the
                # native coin, so an amount that leaves no room for it means
                # "all of it" — which is what a withdrawal of the exact figure
                # on the card always meant. Anything genuinely beyond the
                # balance is still refused.
                if value > bal:
                    raise ValueError(
                        "Insufficient balance for the amount plus network fee")
                value = bal - fee
                if value <= 0:
                    raise ValueError("Insufficient balance to cover the network fee")
        tx = {"to": to, "value": value, "data": "0x"}
        sent_raw, sent_dec, sent_sym = value, ch["decimals"], ch["symbol"]

    tx.update({"nonce": nonce, "gas": gas_limit, "gasPrice": gas_price,
               "chainId": ch["chain_id"]})
    signed = Account.sign_transaction(tx, secret)
    raw = signed.raw_transaction if hasattr(signed, "raw_transaction") else signed.rawTransaction
    # Read the signed bytes back and check they are still ours. Same principle
    # as _btc_assert_spends: recovering the sender re-derives it from the
    # SIGNATURE over the encoded fields, so a wrong key or a chainId that did
    # not survive encoding shows up here instead of as a stranger's address
    # rejected — or worse, accepted — on the network.
    try:
        signer = Account.recover_transaction(raw)
    except Exception as exc:
        raise RuntimeError("Refusing to broadcast: signed %s transaction is "
                           "unreadable (%s)" % (ch["name"], exc))
    if signer.lower() != frm.lower():
        raise RuntimeError(
            "Refusing to broadcast: transaction signs as %s, not %s"
            % (signer, frm))
    signed_hash = signed.hash.hex()
    if not signed_hash.startswith("0x"):
        signed_hash = "0x" + signed_hash
    txid = _evm_broadcast(chain_key, "0x" + raw.hex(), signed_hash)
    return {"txid": txid, "sent_raw": sent_raw, "decimals": sent_dec, "symbol": sent_sym}


def _evm_native_gas_limit(chain_key, frm, to, value_hint):
    """Gas for a plain coin transfer — 21000 to a person, more to a contract.

    Most exchange deposit addresses are contracts, and a contract runs code on
    receipt: 21000 gas is then not enough, and the transaction burns the fee
    without delivering anything. Only a destination that actually HAS code is
    estimated, so the ordinary wallet-to-wallet case costs no extra RPC round
    trip and cannot be inflated by a flaky estimator.
    """
    try:
        code = _evm_rpc_call(chain_key, "eth_getCode", [to, "latest"],
                             timeout=_READ_TIMEOUT)
    except Exception:
        return _EVM_NATIVE_GAS      # unreadable: the floor is the safe guess
    if not code or code in ("0x", "0x0"):
        return _EVM_NATIVE_GAS
    try:
        est = _hex_to_int(_evm_rpc_call(
            chain_key, "eth_estimateGas",
            [{"from": frm, "to": to, "value": hex(max(1, value_hint // 2)),
              "data": "0x"}]))
        return max(_EVM_NATIVE_GAS, est + est // 4)     # 25% headroom
    except Exception:
        return 120_000              # a receive hook we could not price


def _evm_estimate_gas(chain_key, frm, to, value, data):
    try:
        est = _hex_to_int(_evm_rpc_call(chain_key, "eth_estimateGas",
                                        [{"from": frm, "to": to,
                                          "value": hex(value), "data": "0x" + data}]))
        return est + est // 4        # 25% headroom
    except Exception:
        return 120000                # safe default for an ERC-20 transfer


# ===========================================================================
# Tron family (secp256k1, base58check addresses; TRC-20 via tronpy)
# ===========================================================================

def _tron_client(chain_key="tron"):
    from tronpy import Tron
    from tronpy.providers import HTTPProvider
    ch = CHAINS[chain_key]
    api_key = os.environ.get("TRONGRID_API_KEY", "").strip()
    if api_key:
        return Tron(HTTPProvider(ch["rpc"][0], api_key=api_key))
    return Tron(HTTPProvider(ch["rpc"][0]))


def _tron_create():
    from tronpy.keys import PrivateKey
    import os as _os
    pk = PrivateKey(_os.urandom(32))
    return {"address": pk.public_key.to_base58check_address(),
            "secret_plain": pk.hex(),
            "family": "tron"}


def _tron_valid(address):
    from tronpy.keys import is_base58check_address
    return bool(is_base58check_address(address))


# Bandwidth a signed transaction consumes (~270 bytes for a transfer, ~350 for
# a contract call); every account gets 600 free per day. Energy a USDT TRC-20
# transfer costs — roughly double when the receiver has never held the token,
# because the contract has to allocate a storage slot for it.
_TRON_TX_BANDWIDTH = 400
_TRON_TRANSFER_ENERGY = 65_000
_TRON_NEW_HOLDER_ENERGY = 131_000


def _tron_account_resources(chain_key, address):
    """What `address` can spend without burning TRX:
    {"energy", "bandwidth", "energy_per_trx"}. Never raises — an address the
    network has never seen simply has nothing, which is the honest answer.

    Read over plain HTTP rather than through tronpy: the deposit monitor and
    the fee quote both need this on every pass, and going through the client
    made them depend on the heavy crypto stack (and silently report zero
    energy wherever it was not importable)."""
    out = {"energy": 0, "bandwidth": 0, "energy_per_trx": 0.0}
    try:
        res = _tron_post(chain_key, "/wallet/getaccountresource",
                         {"address": address, "visible": True}) or {}
    except Exception:
        return out
    out["energy"] = max(0, int(res.get("EnergyLimit", 0) or 0)
                        - int(res.get("EnergyUsed", 0) or 0))
    out["bandwidth"] = max(0, (int(res.get("freeNetLimit", 0) or 0)
                               - int(res.get("freeNetUsed", 0) or 0))
                           + (int(res.get("NetLimit", 0) or 0)
                              - int(res.get("NetUsed", 0) or 0)))
    total_limit = int(res.get("TotalEnergyLimit", 0) or 0)
    total_weight = int(res.get("TotalEnergyWeight", 0) or 0)
    if total_weight > 0:
        # Network-wide energy produced per staked TRX — the exchange rate the
        # gas station needs to turn "65k energy" into "stake this much".
        out["energy_per_trx"] = float(total_limit) / float(total_weight)
    return out


def _tron_transfer_energy(chain_key, token_addr, frm, to):
    """Energy a TRC-20 transfer to `to` will cost. Sending to an address that
    has never held this token writes a new storage slot and costs about twice
    as much, so check before quoting rather than under-funding the send."""
    try:
        client = _tron_client(chain_key)
        bal = int(client.get_contract(token_addr).functions.balanceOf(to))
        return _TRON_TRANSFER_ENERGY if bal > 0 else _TRON_NEW_HOLDER_ENERGY
    except Exception:
        return _TRON_NEW_HOLDER_ENERGY   # quote the safe (expensive) side


_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _tron_addr_hex(address):
    """base58check Tron address -> the 20-byte body as hex (no 0x41 prefix).
    Pure python so the balance poller stays free of the tronpy import."""
    n = 0
    for ch in address:
        idx = _B58_ALPHABET.find(ch)
        if idx < 0:
            raise ValueError("not a base58 address")
        n = n * 58 + idx
    body = n.to_bytes(25, "big")
    if body[0] != 0x41:
        raise ValueError("not a mainnet Tron address")
    return body[1:21].hex()


def _tron_read_urls(chain_key):
    raw = os.environ.get("TRON_RPC_URLS", "")
    urls = [u.strip() for u in raw.split(",") if u.strip()]
    if urls:
        return urls
    ch = CHAINS[chain_key]
    return list(ch.get("read_rpc") or ch["rpc"])


def _tron_read_headers():
    headers = {}
    api_key = os.environ.get("TRONGRID_API_KEY", "").strip()
    if api_key:
        headers["TRON-PRO-API-KEY"] = api_key
    return headers


def _tron_post(chain_key, path, payload, timeout=_READ_TIMEOUT):
    """Full-node HTTP API call, tried across every read endpoint. Raises when
    they all fail — a Tron read that did not happen must never be mistaken for
    an answer of zero."""
    def do(url):
        return _http_json(url.rstrip("/") + path, payload,
                          headers=_tron_read_headers(), timeout=timeout)
    return _try_urls(_tron_read_urls(chain_key), chain_key + ":read", do)


def _tron_trc20_balance(chain_key, token_addr, address):
    res = _tron_post(chain_key, "/wallet/triggerconstantcontract", {
        "owner_address": address, "contract_address": token_addr,
        "function_selector": "balanceOf(address)",
        "parameter": _tron_addr_hex(address).rjust(64, "0"),
        "visible": True,
    })
    result = ((res or {}).get("result") or {})
    constant = (res or {}).get("constant_result") or []
    if not constant:
        # An empty constant_result is a FAILED call, not a zero balance.
        raise RuntimeError("TRC-20 balanceOf gave no result: %s"
                           % str(result.get("message") or result)[:120])
    return int(constant[0] or "0", 16)


def _tron_balances(chain_key, address):
    """Read TRX + every configured TRC-20 balance using only urllib — NO
    tronpy. This is what the deposit-notification poller calls every cycle, so
    keeping it library-free means the background monitor never pulls the heavy
    crypto stack into RAM.

    Raises when the network could not be read. It used to swallow every
    exception and report zero, so a rate-limited (HTTP 429) TronGrid made a
    funded wallet look empty: a real USDT deposit was invisible in the card,
    in the totals, and in the deposit notifications, with no error anywhere.
    """
    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    raw = None
    contract_bals = {}

    # Fast path: one TronGrid v1 call returns TRX plus every TRC-20 the account
    # holds. Only worth trying with a key — unkeyed it answers 429 almost at
    # once, and a wasted round trip per wallet per cycle adds up.
    if os.environ.get("TRONGRID_API_KEY", "").strip():
        try:
            res = _http_json(ch["rpc"][0] + "/v1/accounts/" + address,
                             headers=_tron_read_headers(), timeout=_READ_TIMEOUT)
            if isinstance(res, dict) and isinstance(res.get("data"), list):
                data = (res["data"] or [None])[0]
                # data == None is a real answer: the account is not activated.
                raw = int((data or {}).get("balance") or 0)
                for entry in ((data or {}).get("trc20") or []):
                    for caddr, amt in (entry or {}).items():
                        contract_bals[caddr] = int(amt)
        except Exception:
            raw = None

    if raw is None:
        # An account the chain has never seen returns {} — that IS zero, and is
        # the one and only case where zero is the honest answer.
        acct = _tron_post(chain_key, "/wallet/getaccount",
                          {"address": address, "visible": True})
        if not isinstance(acct, dict):
            raise RuntimeError("Tron returned an unreadable account payload")
        raw = int(acct.get("balance") or 0)
        for _tk, meta in tokens:
            contract_bals[meta["address"]] = _tron_trc20_balance(
                chain_key, meta["address"], address)

    out = [{"key": None, "symbol": "TRX", "raw": raw, "decimals": ch["decimals"],
            "amount": fmt_amount(raw, ch["decimals"]), "is_native": True}]
    for tk, meta in tokens:
        bal = int(contract_bals.get(meta["address"], 0) or 0)
        if bal > 0:
            out.append({"key": tk, "symbol": meta["symbol"], "raw": bal,
                        "decimals": meta["decimals"],
                        "amount": fmt_amount(bal, meta["decimals"]),
                        "is_native": False})
    return out


def _tron_jsonrpc_urls(chain_key):
    """JSON-RPC counterparts of the configured TRON HTTP API endpoints."""
    urls = []
    for base in _tron_read_urls(chain_key):
        base = base.rstrip("/")
        urls.append(base if base.endswith("/jsonrpc") else base + "/jsonrpc")
    return urls


def _tron_balances_many(chain_key, addresses):
    """TRX + official TRC-20 balances for many owners in batched JSON-RPC.

    The legacy monitor needed three HTTP requests per TRON wallet.  TRON's
    Ethereum-compatible JSON-RPC accepts batches of up to 100 calls, so the
    current production set fits in one request while retaining the exact same
    authoritative balance checks.
    """
    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    unique = list(dict.fromkeys(str(address) for address in addresses))
    per_address = 1 + len(tokens)
    chunk_size = max(1, 100 // per_address)
    output = {}

    for start in range(0, len(unique), chunk_size):
        chunk = unique[start:start + chunk_size]
        calls = []
        for address in chunk:
            owner = _tron_addr_hex(address)
            calls.append(("eth_getBalance", ["0x" + owner, "latest"]))
            for _token_key, meta in tokens:
                contract = _tron_addr_hex(meta["address"])
                calls.append((
                    "eth_call",
                    [{
                        "to": "0x" + contract,
                        "data": "0x" + _SEL_BALANCEOF + owner.rjust(64, "0"),
                    }, "latest"],
                ))
        try:
            results = _rpc_batch_urls(
                _tron_jsonrpc_urls(chain_key),
                chain_key + ":wallet-monitor-jsonrpc",
                calls,
                timeout=_READ_TIMEOUT,
                headers=_tron_read_headers(),
            )
        except Exception as exc:
            for address in chunk:
                output[address] = {"error": str(exc)[:240]}
            continue

        for index, address in enumerate(chunk):
            values = results[
                index * per_address:(index + 1) * per_address
            ]
            if len(values) != per_address or any(value is None for value in values):
                output[address] = {"error": "incomplete TRON balance batch"}
                continue
            native = _hex_to_int(values[0])
            items = [{
                "key": None,
                "symbol": ch["symbol"],
                "raw": native,
                "decimals": ch["decimals"],
                "amount": fmt_amount(native, ch["decimals"]),
                "is_native": True,
            }]
            for (token_key, meta), value in zip(tokens, values[1:]):
                raw = _hex_to_int(value)
                if raw > 0:
                    items.append({
                        "key": token_key,
                        "symbol": meta["symbol"],
                        "raw": raw,
                        "decimals": meta["decimals"],
                        "amount": fmt_amount(raw, meta["decimals"]),
                        "is_native": False,
                    })
            output[address] = {"items": items}
    return output


def _tron_send(chain_key, secret, to, token_key, amount, sweep):
    from tronpy.keys import PrivateKey
    ch = CHAINS[chain_key]
    client = _tron_client(chain_key)
    pk = PrivateKey(bytes.fromhex(secret))
    frm = pk.public_key.to_base58check_address()

    if token_key:
        meta = chain_token(chain_key, token_key)
        c = client.get_contract(meta["address"])
        bal = int(c.functions.balanceOf(frm))
        value = bal if sweep else to_base_units(amount, meta["decimals"])
        if value <= 0 or value > bal:
            raise ValueError("Insufficient token balance")
        # A TRC-20 send is paid for with ENERGY, and TRX is burned only to make
        # up whatever energy the account does not already have. An account that
        # has been delegated energy by the gas station can therefore send with a
        # zero TRX balance, so check the actual resources before the balance.
        res = _tron_account_resources(chain_key, frm)
        need_energy = _tron_transfer_energy(chain_key, meta["address"], frm, to)
        if res["energy"] < need_energy or res["bandwidth"] < _TRON_TX_BANDWIDTH:
            trx_raw = to_base_units(client.get_account_balance(frm), ch["decimals"])
            if trx_raw < to_base_units("5", ch["decimals"]):
                raise ValueError(
                    "This address has no network energy and no TRX to burn for "
                    "it — it needs either delegated energy or about 5 TRX.")
        txn = (c.functions.transfer(to, value)
               .with_owner(frm).fee_limit(30_000_000).build().sign(pk))
        res = txn.broadcast()
        txid = res.get("txid") or res.get("id") or txn.txid
        return {"txid": txid, "sent_raw": value, "decimals": meta["decimals"],
                "symbol": meta["symbol"]}

    # native TRX
    bal = to_base_units(client.get_account_balance(frm), ch["decimals"])
    # A plain TRX transfer is paid in BANDWIDTH, and every account gets a free
    # daily allowance of it. When that allowance covers the transfer nothing is
    # burned, so a sweep can take the balance to exactly zero instead of
    # stranding a TRX of "fee headroom" that then has to be collected by hand.
    fee = (0 if _tron_account_resources(chain_key, frm)["bandwidth"] >= _TRON_TX_BANDWIDTH
           else to_base_units("1.1", ch["decimals"]))
    if sweep:
        value = bal - fee
        if value <= 0:
            raise ValueError("Insufficient balance to cover the network fee")
    else:
        value = to_base_units(amount, ch["decimals"])
        if value + fee > bal:
            raise ValueError("Insufficient balance for the amount plus network fee")
    txn = (client.trx.transfer(frm, to, value)
           .build().sign(pk))
    res = txn.broadcast()
    txid = res.get("txid") or res.get("id") or txn.txid
    return {"txid": txid, "sent_raw": value, "decimals": ch["decimals"], "symbol": "TRX"}


# ---------------------------------------------------------------------------
# Tron staking (Stake 2.0) — the only way to make TRC-20 transfers free
# ---------------------------------------------------------------------------
# Tron does not charge gas; it charges ENERGY, and TRX is burned only to cover
# whatever energy an account is short of. Freezing TRX produces energy for as
# long as it stays frozen and gives the TRX back on request, so a tank that
# stakes once pays no fee ever again — while an unstaked tank burns roughly
# 6.5 TRX of every USDT transfer, permanently.
#
# The cost of that convenience is a 14-day wait between asking for the TRX back
# and being able to withdraw it, which is exactly why only the gas tank is ever
# staked and never a deposit wallet.

_TRON_UNSTAKE_DAYS = 14


def tron_stake_status(chain_key, address):
    """Everything the staking screen needs, read over plain HTTP.

    {"liquid_sun", "staked_energy_sun", "staked_bandwidth_sun", "energy",
     "energy_per_trx", "unfreezing_sun", "withdrawable_sun",
     "delegated_out_sun", "energy_per_staked_trx"}
    """
    out = {"liquid_sun": 0, "staked_energy_sun": 0, "staked_bandwidth_sun": 0,
           "energy": 0, "energy_per_trx": 0.0, "unfreezing_sun": 0,
           "withdrawable_sun": 0, "delegated_out_sun": 0}
    acct = _tron_post(chain_key, "/wallet/getaccount",
                      {"address": address, "visible": True})
    if not isinstance(acct, dict):
        raise RuntimeError("Tron returned an unreadable account payload")
    out["liquid_sun"] = int(acct.get("balance") or 0)
    for item in (acct.get("frozenV2") or []):
        amount = int(item.get("amount") or 0)
        if not amount:
            continue
        if (item.get("type") or "BANDWIDTH") == "ENERGY":
            out["staked_energy_sun"] += amount
        else:
            out["staked_bandwidth_sun"] += amount
    now_ms = time.time() * 1000
    for item in (acct.get("unfrozenV2") or []):
        amount = int(item.get("unfreeze_amount") or 0)
        if not amount:
            continue
        out["unfreezing_sun"] += amount
        if float(item.get("unfreeze_expire_time") or 0) <= now_ms:
            out["withdrawable_sun"] += amount
    out["delegated_out_sun"] = int(
        acct.get("delegated_frozenV2_balance_for_energy") or 0)
    res = _tron_account_resources(chain_key, address)
    out["energy"] = res["energy"]
    out["energy_per_trx"] = res["energy_per_trx"]
    out["energy_per_staked_trx"] = res["energy_per_trx"]
    return out


def tron_energy_cost_sun(chain_key, energy):
    """TRX (in sun) burned to buy `energy` outright, at the current rate."""
    return int(energy) * int(_tron_chain_params(chain_key)["energy_fee"])


def tron_stake_for_energy_sun(chain_key, energy, address=None):
    """How much TRX (sun) must be frozen to produce `energy` continuously.

    Uses the live network rate, plus 15% so a small drift in the global
    staking weight does not leave the tank one transfer short.
    """
    rate = 0.0
    if address:
        try:
            rate = float(_tron_account_resources(chain_key,
                                                 address)["energy_per_trx"])
        except Exception:
            rate = 0.0
    if rate <= 0:
        try:
            res = _tron_post(chain_key, "/wallet/getaccountresource",
                             {"address": address, "visible": True}) if address else {}
            total_limit = int((res or {}).get("TotalEnergyLimit") or 0)
            total_weight = int((res or {}).get("TotalEnergyWeight") or 0)
            rate = (float(total_limit) / float(total_weight)) if total_weight else 0.0
        except Exception:
            rate = 0.0
    if rate <= 0:
        rate = 8.0        # conservative long-run fallback (energy per staked TRX)
    trx = (float(energy) / rate) * 1.15
    return max(1_000_000, int(trx * 1_000_000))


def tron_stake_advice(chain_key, address, transfers=1, token_key="usdt"):
    """Should this tank stake, and how much?

    `transfers` is transfers PER DAY, not in total: staked energy regenerates
    every 24 hours, so a stake sized for one transfer buys one free transfer a
    day forever, not one transfer ever. Getting that wrong is expensive in the
    literal sense — at ~9.6 energy per staked TRX a single USDT transfer needs
    roughly 7,800 TRX locked up, so sizing for "ten transfers" would advise
    locking tens of thousands of dollars to save a few.

    Also reports the break-even, because staking is not automatically the
    right answer: the stake is refundable but frozen for 14 days, while
    burning TRX costs a few dollars and keeps the funds liquid.

    Never raises — an unreadable network simply advises nothing.
    """
    advice = {"ok": False, "reason": "", "energy_per_transfer": 0,
              "burn_sun_per_transfer": 0, "burn_sun_total": 0,
              "stake_sun": 0, "liquid_sun": 0, "already_energy": 0,
              "covers_transfers": 0, "unstake_days": _TRON_UNSTAKE_DAYS,
              "full_stake_sun": 0, "breakeven_transfers": 0,
              "transfers_per_day": max(1, int(transfers))}
    try:
        status = tron_stake_status(chain_key, address)
    except Exception as e:
        advice["reason"] = str(e)[:200]
        return advice
    energy_each = _TRON_TRANSFER_ENERGY
    advice["energy_per_transfer"] = energy_each
    advice["already_energy"] = status["energy"]
    advice["liquid_sun"] = status["liquid_sun"]
    advice["burn_sun_per_transfer"] = tron_energy_cost_sun(chain_key, energy_each)
    advice["burn_sun_total"] = advice["burn_sun_per_transfer"] * max(1, transfers)
    need_energy = max(0, energy_each * max(1, transfers) - status["energy"])
    if need_energy <= 0:
        advice["reason"] = "already has enough energy staked"
        return advice
    want_sun = tron_stake_for_energy_sun(chain_key, need_energy, address)
    advice["full_stake_sun"] = want_sun
    # How many burned transfers the locked stake is "worth", so the screen can
    # say plainly whether freezing it actually pays for itself.
    if advice["burn_sun_per_transfer"] > 0:
        advice["breakeven_transfers"] = int(
            want_sun // advice["burn_sun_per_transfer"])
    # Never stake the whole balance: a Tron account with no liquid TRX cannot
    # pay bandwidth for the very transactions the energy is meant to serve.
    spare = max(0, status["liquid_sun"] - 5_000_000)
    advice["stake_sun"] = min(want_sun, spare)
    if advice["stake_sun"] <= 0:
        advice["reason"] = "no spare TRX to stake (keep ~5 TRX for bandwidth)"
        return advice
    rate = status.get("energy_per_trx") or 0.0
    if rate > 0:
        gained = (advice["stake_sun"] / 1_000_000.0) * rate
        advice["covers_transfers"] = int(
            (gained + status["energy"]) // energy_each)
    advice["ok"] = True
    return advice


def _tron_stake_call(client, name, *args, **kw):
    """Stake-2.0 builder, tolerant of tronpy's naming across versions."""
    fn = getattr(client.trx, name, None) or getattr(client.trx, name.replace("_v2", ""), None)
    if fn is None:
        raise RuntimeError("this tronpy build cannot %s" % name)
    return fn(*args, **kw)


def tron_stake(chain_key, secret_plain, sun, resource="ENERGY"):
    """Freeze `sun` of TRX for ENERGY (Stake 2.0). The TRX stays owned by the
    account and can be unfrozen later; only its availability is given up."""
    sun = int(sun)
    if sun < 1_000_000:
        # Checked before anything is imported or signed: an amount the chain
        # would reject should never get as far as touching a key.
        raise ValueError("Tron requires at least 1 TRX per stake")
    from tronpy.keys import PrivateKey
    client = _tron_client(chain_key)
    pk = PrivateKey(bytes.fromhex(secret_plain))
    owner = pk.public_key.to_base58check_address()
    txn = _tron_stake_call(client, "freeze_balance_v2", owner, sun,
                           resource=resource).build().sign(pk)
    res = txn.broadcast()
    return {"txid": res.get("txid") or res.get("id") or txn.txid,
            "staked_sun": sun, "resource": resource}


def tron_unstake(chain_key, secret_plain, sun, resource="ENERGY"):
    """Begin unfreezing. The TRX becomes withdrawable 14 days later, and
    tron_withdraw_expired() is what actually returns it to the balance."""
    from tronpy.keys import PrivateKey
    client = _tron_client(chain_key)
    pk = PrivateKey(bytes.fromhex(secret_plain))
    owner = pk.public_key.to_base58check_address()
    txn = _tron_stake_call(client, "unfreeze_balance_v2", owner, int(sun),
                           resource=resource).build().sign(pk)
    res = txn.broadcast()
    return {"txid": res.get("txid") or res.get("id") or txn.txid,
            "unstaked_sun": int(sun), "resource": resource,
            "available_in_days": _TRON_UNSTAKE_DAYS}


def tron_withdraw_expired(chain_key, secret_plain):
    """Move every already-matured unfrozen balance back into the spendable
    balance. No-op (raises) when nothing has matured yet."""
    from tronpy.keys import PrivateKey
    client = _tron_client(chain_key)
    pk = PrivateKey(bytes.fromhex(secret_plain))
    owner = pk.public_key.to_base58check_address()
    txn = _tron_stake_call(client, "withdraw_expire_unfreeze",
                           owner).build().sign(pk)
    res = txn.broadcast()
    return {"txid": res.get("txid") or res.get("id") or txn.txid}


# ===========================================================================
# Bitcoin family (P2WPKH / native SegWit) — embit + mempool.space REST
# ===========================================================================

def _btc_api(chain_key="bitcoin"):
    return CHAINS[chain_key]["api"]


# Litecoin shares the Bitcoin-family code paths but needs its own network
# params (bech32 hrp 'ltc', WIF prefix 0xb0) for address/WIF derivation.
_LTC_NET = None


def _btc_net(chain_key="bitcoin"):
    from embit.networks import NETWORKS
    if (CHAINS.get(chain_key) or {}).get("btc_network") == "litecoin":
        global _LTC_NET
        if _LTC_NET is None:
            import copy
            net = copy.deepcopy(NETWORKS["main"])
            net.update({"name": "Litecoin", "wif": b"\xb0",
                        "p2pkh": b"\x30", "p2sh": b"\x32", "bech32": "ltc"})
            _LTC_NET = net
        return _LTC_NET
    return NETWORKS["main"]


def _btc_get(path, chain_key="bitcoin", timeout=25):
    try:
        return _try_urls(_btc_api(chain_key), "btc-api",
                         lambda base: _http_text(base + path, timeout=timeout))
    except RuntimeError as e:
        raise RuntimeError("Bitcoin API did not respond: %s" % e)


def _btc_get_json(path, chain_key="bitcoin", timeout=25):
    return json.loads(_btc_get(path, chain_key, timeout=timeout))


def _btc_create(chain_key="bitcoin"):
    from embit import ec
    import os as _os
    from embit.script import p2wpkh
    net = _btc_net(chain_key)
    key = ec.PrivateKey(_os.urandom(32))
    addr = p2wpkh(key.get_public_key()).address(net)
    return {"address": addr, "secret_plain": key.wif(net),
            "family": "bitcoin"}


def _btc_spk(address, chain_key="bitcoin"):
    """The scriptPubKey that pays `address` ON THIS CHAIN — or a refusal.

    This replaces embit's `address_to_scriptpubkey`, which is network-BLIND: it
    walks its own built-in Bitcoin NETWORKS and knows nothing about Litecoin.
    That produced two failures from one cause.

    * A Litecoin legacy address (L… = 0x30) or P2SH address (M… = 0x32) matches
      none of them, so the function falls off the end and returns **None** —
      not an exception. `_btc_valid` called it and believed "no exception means
      valid", the None went into a TransactionOutput, and the send died on
      «'NoneType' object has no attribute 'serialize'».
    * Worse in the other direction: a BITCOIN 1…/3… address matches Bitcoin's
      prefixes even while we are spending LITECOIN, so a mis-pasted address
      would have been paid on the wrong chain — coins into a hash nobody has a
      Litecoin key for. A crash is recoverable; that is not.

    So the conversion is done here, from the same `_btc_net` params the wallet
    uses to derive its OWN addresses, and this is the single definition of "an
    address this chain can pay" — `_btc_valid` is now just this function
    answering yes or no, so nothing can be accepted that cannot be paid.
    """
    from embit import bech32, base58
    from embit.script import Script

    net = _btc_net(chain_key)
    name = (CHAINS.get(chain_key) or {}).get("name", chain_key)
    addr = (address or "").strip()
    if not addr:
        raise ValueError("No destination address was given")

    hrp = net.get("bech32") or ""
    is_bech32 = addr.lower().startswith(hrp + "1")
    if is_bech32:
        ver, data = bech32.decode(hrp, addr.lower())
        if ver is None:
            raise ValueError("This is not a valid %s address" % name)
        if ver == 0 and len(data) not in (20, 32):
            raise ValueError("This is not a valid %s address" % name)
        if ver == 1 and len(data) != 32:
            raise ValueError("This is not a valid %s address" % name)
        if ver > 1:
            raise ValueError(
                "This address uses a newer address format than this wallet "
                "supports — send to a %s or bech32 address instead." % hrp)
        opcode = (ver + 0x50) if ver else 0
        spk = Script(bytes([opcode, len(data)]) + bytes(data))
    else:
        try:
            payload = base58.decode_check(addr)
        except Exception:
            raise ValueError("This is not a valid %s address" % name)
        prefix, body = payload[:1], payload[1:]
        if len(body) != 20:
            raise ValueError("This is not a valid %s address" % name)
        if prefix == net["p2pkh"]:
            spk = Script(b"\x76\xa9\x14" + body + b"\x88\xac")
        elif prefix == net["p2sh"]:
            spk = Script(b"\xa9\x14" + body + b"\x87")
        else:
            raise ValueError(_btc_wrong_chain_hint(addr, chain_key, prefix))

    # The check that makes this class of bug impossible rather than merely
    # fixed: re-derive the address FROM the script we just built, with the same
    # network params, and demand it is the address we were handed. A None, a
    # wrong-chain prefix or a mangled hash cannot survive a round trip.
    try:
        back = spk.address(net)
    except Exception:
        raise ValueError("This is not a valid %s address" % name)
    same = (back.lower() == addr.lower()) if is_bech32 else (back == addr)
    if not same:
        raise ValueError(
            "Refusing to send: %s does not re-encode to the address given "
            "(%s) on %s" % (back, addr, name))
    return spk


def _btc_wrong_chain_hint(addr, chain_key, prefix):
    """Name the chain an address actually belongs to, when we can tell."""
    name = (CHAINS.get(chain_key) or {}).get("name", chain_key)
    for other, ch in CHAINS.items():
        if ch.get("family") != "bitcoin" or other == chain_key:
            continue
        onet = _btc_net(other)
        if prefix in (onet["p2pkh"], onet["p2sh"]):
            return ("This looks like a %s address, not a %s one. Sending %s "
                    "to it would lose the coins."
                    % (ch["name"], name, name))
    if chain_key == "litecoin" and prefix == b"\x05":
        # Litecoin's deprecated 3… P2SH form shares Bitcoin's prefix byte, so
        # there is no way to tell a real one from a mis-pasted Bitcoin address.
        # Refusing is recoverable; guessing is not.
        return ("A 3… address is ambiguous between Litecoin and Bitcoin, so "
                "this wallet will not send to it. Use the M… or ltc1… form of "
                "the same Litecoin address.")
    return "This is not a valid %s address" % name


def _btc_valid(address, chain_key="bitcoin"):
    """Valid == payable. One code path, so nothing can pass validation and then
    fail to build an output — which is exactly what used to happen."""
    _btc_spk(address, chain_key)
    return True


def _btc_balances(chain_key, address):
    ch = CHAINS[chain_key]
    stats = _btc_get_json("/address/" + address, chain_key, timeout=_READ_TIMEOUT)
    cs = stats.get("chain_stats", {})
    ms = stats.get("mempool_stats", {})
    funded = cs.get("funded_txo_sum", 0) + ms.get("funded_txo_sum", 0)
    spent = cs.get("spent_txo_sum", 0) + ms.get("spent_txo_sum", 0)
    raw = max(0, funded - spent)
    return [{"key": None, "symbol": ch["symbol"], "raw": raw, "decimals": ch["decimals"],
             "amount": fmt_amount(raw, ch["decimals"]), "is_native": True}]


# DUST_RELAY_TX_FEE, per kB. Litecoin Core sets it ten times Bitcoin's — which
# is why borrowing Bitcoin's dust number for Litecoin made withdrawals come
# back «HTTP Error 400: Bad Request»: any change between 547 and 2939 was
# written as an output the node then refused as dust.
_BTC_DUST_RELAY_FEE = {"bitcoin": 3000, "litecoin": 30000}


def _btc_is_witness_spk(data):
    """OP_0 or OP_1..OP_16, then a single 2-40 byte push, and nothing else."""
    if len(data) < 4 or data[1] != len(data) - 2 or not 2 <= data[1] <= 40:
        return False
    return data[0] == 0x00 or 0x51 <= data[0] <= 0x60


def _btc_output_vbytes(spk):
    """One output on the wire: 8-byte value, length prefix, script."""
    return 9 + len(spk.data)


def _btc_dust(chain_key, spk):
    """The smallest value this chain will relay in an output of THIS kind.

    Bitcoin Core's rule is (the output's bytes + what it will cost to spend it)
    × dustRelayFee, so it is not one number even within a chain: a witness
    output costs 67 vbytes to spend and a legacy one 107 bytes → 148, which is
    why P2WPKH dust is 294 while the famous 546 is the P2PKH figure. Litecoin
    multiplies the fee by ten, giving 2940 for P2WPKH — measured against a real
    node by bisection, 2939 «dust» and 2940 accepted, and the formula lands on
    exactly that.

    Computing it beats tabulating it: the wallet now pays legacy and P2SH
    addresses too, and a table would have quietly used the P2WPKH number for
    them and started the whole cycle again.
    """
    spend = 67 if _btc_is_witness_spk(spk.data) else 148
    return (_btc_output_vbytes(spk) + spend) \
        * _BTC_DUST_RELAY_FEE.get(chain_key, 3000) // 1000

# The floor under whatever the fee API recommends. litecoinspace reports 1
# lit/vB for an empty mempool, which sits exactly on the node's own minimum and
# leaves no room for a node configured even slightly above default to say «min
# relay fee not met». At Litecoin's price a 110-vbyte transaction at 10 lit/vB
# costs about a tenth of a cent, so buying that margin is free.
_BTC_MIN_FEERATE = {"bitcoin": 1, "litecoin": 10}


def _btc_feerate(chain_key):
    floor = _BTC_MIN_FEERATE.get(chain_key, 1)
    try:
        fees = _btc_get_json("/v1/fees/recommended", chain_key)
        return max(floor, int(fees.get("halfHourFee") or fees.get("hourFee") or 5))
    except Exception:
        return max(floor, 8)   # sat/vByte fallback


def _btc_assert_spends(raw_hex, utxos, outputs, fee, to=None, chain_key=None):
    """Read back the bytes we are about to broadcast and check they say what we
    meant. This is the only place in the wallet that hand-assembles a wire
    format, and it has now been wrong three times in a row — a witness that was
    a list, a dust limit borrowed from the wrong chain, and an outpoint written
    byte-reversed. Every one of those produced a transaction that looked fine
    in Python and was nonsense on the network.

    So the transaction is parsed back from its own hex (not inspected as the
    object we just built, which would only re-confirm our own assumptions) and
    compared against the UTXOs and outputs that were asked for. Microseconds,
    and it turns a silent wrong-money bug into a refusal to send.
    """
    from embit.transaction import Transaction

    tx = Transaction.parse(bytes.fromhex(raw_hex))
    spent = [(i.txid.hex(), i.vout) for i in tx.vin]
    meant = [(str(u["txid"]).lower(), int(u["vout"])) for u in utxos]
    if spent != meant:
        raise RuntimeError(
            "Refusing to broadcast: the transaction spends %r but was built to "
            "spend %r" % (spent[:3], meant[:3]))
    paid = [(o.script_pubkey.data.hex(), o.value) for o in tx.vout]
    wanted = [(spk.data.hex(), int(v)) for spk, v in outputs]
    if paid != wanted:
        raise RuntimeError(
            "Refusing to broadcast: the transaction pays %r but was built to "
            "pay %r" % (paid[:3], wanted[:3]))
    if fee < 0:
        raise RuntimeError("Refusing to broadcast: negative fee (%d)" % fee)
    # And the question that actually matters to him: does one of these outputs
    # pay the address he typed? Re-derived from the script on the wire, using
    # this chain's params — so a script built for the wrong chain, or an empty
    # one, cannot pass. This is the check that would have caught a Litecoin
    # withdrawal quietly paying a Bitcoin address hash.
    if to and chain_key:
        net = _btc_net(chain_key)
        paid_to = []
        for o in tx.vout:
            try:
                paid_to.append(o.script_pubkey.address(net))
            except Exception:
                raise RuntimeError(
                    "Refusing to broadcast: an output has no address on %s "
                    "(script %s)" % (chain_key, o.script_pubkey.data.hex()[:40]))
        if not any(a.lower() == str(to).lower() for a in paid_to):
            raise RuntimeError(
                "Refusing to broadcast: transaction pays %r, not %s"
                % (paid_to, to))


def _btc_send(chain_key, wif, to, amount, sweep):
    from embit import ec, script
    from embit.transaction import (Transaction, TransactionInput,
                                   TransactionOutput, Witness)

    ch = CHAINS[chain_key]
    net = _btc_net(chain_key)
    key = ec.PrivateKey.from_wif(wif)
    frm_spk = script.p2wpkh(key.get_public_key())
    frm = frm_spk.address(net)

    utxos = _btc_get_json("/address/%s/utxo" % frm, chain_key)
    utxos = [u for u in utxos if u.get("status", {}).get("confirmed", True)]
    if not utxos:
        raise ValueError("No confirmed inputs are available to spend")
    total_in = sum(int(u["value"]) for u in utxos)

    to_spk = _btc_spk(to, chain_key)
    feerate = _btc_feerate(chain_key)
    # vsize: ~10.5 of overhead, 68 per P2WPKH input we are spending, and each
    # output measured for real. The old flat "31 per output" was the P2WPKH
    # size, so paying a legacy (34) or P2WSH (43) address underpaid the fee —
    # another place this code assumed every script is the one shape it started
    # with. The change output IS always ours, so it really is P2WPKH.
    n_in = len(utxos)
    to_vb = _btc_output_vbytes(to_spk)
    change_vb = _btc_output_vbytes(frm_spk)
    # Dust depends on the output's kind, so the recipient and the change are
    # judged separately rather than against one borrowed number.
    dust = _btc_dust(chain_key, to_spk)
    change_dust = _btc_dust(chain_key, frm_spk)

    if sweep:
        vsize = 10.5 + 68 * n_in + to_vb      # single output
        fee = int(vsize * feerate) + 1
        send_value = total_in - fee
        if send_value < dust:
            # Either the fee eats the balance or what is left is below what the
            # network will relay. Both mean the same thing to him — this
            # balance cannot be moved — so say that rather than blaming the fee.
            raise ValueError(
                "This balance is too small to move: after the network fee it "
                "would leave less than %s, which %s will not relay."
                % (fmt_amount(dust, ch["decimals"], ch["symbol"]), ch["name"]))
        outputs = [(to_spk, send_value)]
        sent_raw = send_value
    else:
        send_value = to_base_units(amount, ch["decimals"])
        # An amount the network will not relay has to be refused HERE, with a
        # sentence that says so. Letting it through only buys a «400 Bad
        # Request» from the node several seconds later.
        if send_value < dust:
            raise ValueError(
                "%s does not relay amounts below %s — send more than that."
                % (ch["name"], fmt_amount(dust, ch["decimals"], ch["symbol"])))
        vsize = 10.5 + 68 * n_in + to_vb + change_vb
        fee = int(vsize * feerate) + 1
        change = total_in - send_value - fee
        if change < 0:
            raise ValueError("Insufficient balance for the amount plus network fee")
        outputs = [(to_spk, send_value)]
        if change >= change_dust:            # below it, fold into the fee
            outputs.append((frm_spk, change))
        sent_raw = send_value

    # NO byte reversal here. embit stores `TransactionInput.txid` in DISPLAY
    # order — the same order the API prints — and reverses it itself on the way
    # to the wire (`write_to` does `bytes(reversed(self.txid))`, `read_from`
    # reverses back). Reversing it first meant embit un-reversed it, so every
    # transaction we built pointed at the byte-mirror of the input we meant to
    # spend: an outpoint that has never existed. That is what the node was
    # saying with «bad-txns-inputs-missingorspent». Verified against real
    # on-chain transactions on both chains — see test-wallet-btc-signing.py.
    vin = [TransactionInput(bytes.fromhex(u["txid"]), u["vout"]) for u in utxos]
    vout = [TransactionOutput(v, spk) for spk, v in outputs]
    tx = Transaction(vin=vin, vout=vout)

    # Sign every P2WPKH input (BIP143).
    for i, u in enumerate(utxos):
        tx.vin[i].script_sig = script.Script(b"")
        h = tx.sighash_segwit(i, script.p2pkh(key.get_public_key()), int(u["value"]))
        sig = key.sign(h).serialize() + b"\x01"
        # A Witness object, NOT a bare list. embit's TransactionInput.is_segwit
        # asks `self.witness.serialize()`, so a plain list made every single
        # Bitcoin/Litecoin withdrawal die with «'list' object has no attribute
        # 'serialize'» the moment the signed transaction was serialized.
        tx.vin[i].witness = Witness([sig, key.get_public_key().serialize()])

    raw_hex = tx.serialize().hex()
    _btc_assert_spends(raw_hex, utxos, outputs,
                       total_in - sum(v for _s, v in outputs),
                       to=to, chain_key=chain_key)
    last = None
    for base in _btc_api(chain_key):
        try:
            txid = _http_text(base + "/tx", data=raw_hex, method="POST")
            return {"txid": txid, "sent_raw": sent_raw,
                    "decimals": ch["decimals"], "symbol": ch["symbol"]}
        except Exception as e:
            last = e
    raise RuntimeError("%s transaction broadcast failed: %s" % (ch["name"], last))


# ===========================================================================
# Solana family (ed25519) — solders + JSON-RPC
# ===========================================================================

def _sol_rpc(chain_key, method, params, timeout=25):
    return _try_urls(CHAINS[chain_key]["rpc"], "solana-rpc",
                     lambda url: _rpc(url, method, params, timeout=timeout))


def _sol_create():
    from solders.keypair import Keypair
    kp = Keypair()
    # bytes(kp) is the 64-byte secret||public array that from_bytes round-trips.
    return {"address": str(kp.pubkey()),
            "secret_plain": bytes(kp).hex(),
            "family": "solana"}


def _sol_keypair(secret):
    from solders.keypair import Keypair
    return Keypair.from_bytes(bytes.fromhex(secret))


def _sol_valid(address):
    from solders.pubkey import Pubkey
    Pubkey.from_string(address)
    return True


def _sol_balances(chain_key, address):
    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    # Fire native + every token account read at the same time.
    nat_fut = _pool().submit(_sol_rpc, chain_key, "getBalance", [address],
                             _READ_TIMEOUT)
    tok_futs = [(tk, meta,
                 _pool().submit(_sol_rpc, chain_key, "getTokenAccountsByOwner",
                                [address, {"mint": meta["address"]},
                                 {"encoding": "jsonParsed"}], _READ_TIMEOUT))
                for tk, meta in tokens]
    out = []
    res = nat_fut.result()
    raw = int((res or {}).get("value", 0)) if isinstance(res, dict) else int(res or 0)
    out.append({"key": None, "symbol": "SOL", "raw": raw, "decimals": ch["decimals"],
                "amount": fmt_amount(raw, ch["decimals"]), "is_native": True})
    for tk, meta, fut in tok_futs:
        try:
            res = fut.result()
            total = 0
            for acc in (res.get("value") or []):
                info = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
                total += int(info["amount"])
        except Exception as e:
            # Unknown ≠ zero: a swallowed failure here hid real SPL deposits.
            raise RuntimeError("Failed to read Solana %s balance: %s"
                               % (meta["symbol"], e))
        if total > 0:
            out.append({"key": tk, "symbol": meta["symbol"], "raw": total,
                        "decimals": meta["decimals"],
                        "amount": fmt_amount(total, meta["decimals"]),
                        "is_native": False})
    return out


def _sol_balances_many(chain_key, addresses):
    """Read many Solana owners with one native batch plus one token call each.

    The public mainnet gateways reject JSON-RPC *array* batches with HTTP 400.
    ``getMultipleAccounts`` is the chain-native multi-address primitive and
    returns every SOL balance in one request.  A single program-filtered token
    query per owner then replaces the old one-request-per-mint fan-out.
    """
    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    unique = list(dict.fromkeys(str(address) for address in addresses))
    output = {}
    try:
        response = _sol_rpc(
            chain_key,
            "getMultipleAccounts",
            [unique, {"encoding": "base64"}],
            _READ_TIMEOUT,
        )
        native_accounts = (response or {}).get("value")
        if not isinstance(native_accounts, list) or len(native_accounts) != len(unique):
            raise RuntimeError("incomplete Solana account batch")
    except Exception as exc:
        return {address: {"error": str(exc)[:240]} for address in unique}

    token_by_mint = {
        meta["address"]: (token_key, meta)
        for token_key, meta in tokens
    }
    token_program = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
    for address, account in zip(unique, native_accounts):
        native = int((account or {}).get("lamports") or 0)
        items = [{
            "key": None,
            "symbol": ch["symbol"],
            "raw": native,
            "decimals": ch["decimals"],
            "amount": fmt_amount(native, ch["decimals"]),
            "is_native": True,
        }]
        try:
            token_response = _sol_rpc(
                chain_key,
                "getTokenAccountsByOwner",
                [
                    address,
                    {"programId": token_program},
                    {"encoding": "jsonParsed"},
                ],
                _READ_TIMEOUT,
            )
            totals = {}
            for token_account in (token_response or {}).get("value") or []:
                info = token_account["account"]["data"]["parsed"]["info"]
                configured = token_by_mint.get(str(info.get("mint") or ""))
                if configured:
                    token_key, _meta = configured
                    totals[token_key] = totals.get(token_key, 0) + int(
                        info["tokenAmount"]["amount"]
                    )
        except Exception as exc:
            output[address] = {"error": str(exc)[:240]}
            continue
        for token_key, meta in tokens:
            raw = int(totals.get(token_key, 0) or 0)
            if raw > 0:
                items.append({
                    "key": token_key,
                    "symbol": meta["symbol"],
                    "raw": raw,
                    "decimals": meta["decimals"],
                    "amount": fmt_amount(raw, meta["decimals"]),
                    "is_native": False,
                })
        output[address] = {"items": items}
    return output


def _sol_submit(chain_key, signers, fee_payer, ixs):
    """Sign `ixs` with every keypair in `signers` (first one pays the fee) and
    broadcast. Solana lets the fee payer be somebody other than the account
    that owns the moving funds — that is what lets a disposable wallet spend
    its tokens while holding zero SOL."""
    from solders.message import Message
    from solders.transaction import Transaction as SolTx
    from solders.hash import Hash
    import base64 as _b64
    bh = _sol_rpc(chain_key, "getLatestBlockhash", [{"commitment": "finalized"}])
    blockhash = Hash.from_string(bh["value"]["blockhash"])
    msg = Message.new_with_blockhash(ixs, fee_payer, blockhash)
    tx = SolTx(signers, msg, blockhash)
    # Same read-back guard as the other families: prove every required
    # signature is present and valid before spending a request on it. A
    # transaction short one signer is otherwise a silent round trip and an
    # unhelpful RPC error.
    try:
        tx.verify()
    except Exception as exc:
        raise RuntimeError("Refusing to broadcast: Solana transaction did not "
                           "verify (%s)" % exc)
    return _sol_rpc(chain_key, "sendTransaction",
                    [_b64.b64encode(bytes(tx)).decode(),
                     {"encoding": "base64", "skipPreflight": False}])


def _sol_signers(secret, fee_payer_secret):
    """(ordered signer list, fee payer pubkey, wallet keypair). The fee payer
    must be first — solders derives the payer from the message, and the
    message is built with fee_payer as account 0."""
    kp = _sol_keypair(secret)
    if not fee_payer_secret:
        return [kp], kp.pubkey(), kp
    payer = _sol_keypair(fee_payer_secret)
    if payer.pubkey() == kp.pubkey():
        return [kp], kp.pubkey(), kp
    # Same order the message expects: payer first, then the owner signature.
    return [payer, kp], payer.pubkey(), kp


def _sol_send(chain_key, secret, to, token_key, amount, sweep,
              fee_payer_secret=None):
    if token_key:
        return _sol_send_spl(chain_key, secret, to, token_key, amount, sweep,
                             fee_payer_secret=fee_payer_secret)
    from solders.pubkey import Pubkey
    from solders.system_program import transfer, TransferParams
    ch = CHAINS[chain_key]
    signers, fee_payer, kp = _sol_signers(secret, fee_payer_secret)
    frm = kp.pubkey()
    sponsored = fee_payer != frm
    res = _sol_rpc(chain_key, "getBalance", [str(frm)])
    bal = int((res or {}).get("value", 0)) if isinstance(res, dict) else int(res or 0)
    # A sponsored transaction costs this wallet nothing, so a sweep can take
    # the balance all the way to zero instead of stranding one signature fee.
    fee = 0 if sponsored else 5000   # lamports; 1 signature
    if sweep:
        value = bal - fee
        if value <= 0:
            raise ValueError("Insufficient balance to cover the network fee")
    else:
        value = to_base_units(amount, ch["decimals"])
        if value + fee > bal:
            raise ValueError("Insufficient balance for the amount plus network fee")
    ix = transfer(TransferParams(from_pubkey=frm, to_pubkey=Pubkey.from_string(to),
                                 lamports=value))
    txid = _sol_submit(chain_key, signers, fee_payer, [ix])
    return {"txid": txid, "sent_raw": value, "decimals": ch["decimals"],
            "symbol": "SOL"}


def _sol_send_spl(chain_key, secret, to, token_key, amount, sweep,
                  fee_payer_secret=None, drain_to=None):
    """SPL transfer with automatic recipient ATA creation.

    fee_payer_secret: pays the network fee and the recipient's ATA rent, so the
    sending wallet needs no SOL of its own.
    drain_to: on a sweep, close the now-empty source token account and send the
    wallet's remaining SOL there too — the wallet ends at exactly zero on every
    asset, and the reclaimed account rent (~0.002 SOL) is not abandoned."""
    from solders.pubkey import Pubkey
    from solders.system_program import transfer, TransferParams
    from spl.token.instructions import (
        transfer_checked, close_account, create_associated_token_account,
        get_associated_token_address)
    # solana-py moved the parameter dataclasses out of `instructions` and into
    # `models` (they are gone from `instructions` in 0.40.x), which turned
    # every SPL withdrawal into an ImportError raised before a single RPC call.
    # Both locations are accepted so neither a pinned old wheel nor the next
    # reshuffle can break the send path again.
    try:
        from spl.token.models import TransferCheckedParams, CloseAccountParams
    except ImportError:      # solana-py < 0.36
        from spl.token.instructions import (      # noqa: F401
            TransferCheckedParams, CloseAccountParams)
    from spl.token.constants import TOKEN_PROGRAM_ID

    meta = chain_token(chain_key, token_key)
    signers, fee_payer, kp = _sol_signers(secret, fee_payer_secret)
    frm = kp.pubkey()
    sponsored = fee_payer != frm
    mint = Pubkey.from_string(meta["address"])
    to_pk = Pubkey.from_string(to)
    src_ata = get_associated_token_address(frm, mint)
    dst_ata = get_associated_token_address(to_pk, mint)

    # Source balance
    res = _sol_rpc(chain_key, "getTokenAccountBalance", [str(src_ata)])
    bal = int(res["value"]["amount"]) if res and res.get("value") else 0
    value = bal if sweep else to_base_units(amount, meta["decimals"])
    if value <= 0 or value > bal:
        raise ValueError("Insufficient token balance")

    ixs = []
    # Create the recipient ATA if it doesn't exist yet (payer = fee payer, so a
    # sponsored send does not need the sending wallet to hold the rent either).
    info = _sol_rpc(chain_key, "getAccountInfo", [str(dst_ata), {"encoding": "base64"}])
    if not (info and info.get("value")):
        ixs.append(create_associated_token_account(fee_payer, to_pk, mint))
    ixs.append(transfer_checked(TransferCheckedParams(
        program_id=TOKEN_PROGRAM_ID, source=src_ata, mint=mint, dest=dst_ata,
        owner=frm, amount=value, decimals=meta["decimals"], signers=[])))

    if sweep and drain_to:
        drain_pk = Pubkey.from_string(drain_to)
        # The token account is empty after a full sweep; closing it refunds its
        # rent deposit. Must come after the transfer in the same transaction.
        ixs.append(close_account(CloseAccountParams(
            program_id=TOKEN_PROGRAM_ID, account=src_ata, dest=drain_pk,
            owner=frm, signers=[])))
        res = _sol_rpc(chain_key, "getBalance", [str(frm)])
        lamports = int((res or {}).get("value", 0)) if isinstance(res, dict) else int(res or 0)
        # Only a sponsored transaction can move the LAST lamport out; when this
        # wallet pays its own fee it must keep enough to cover it.
        spare = lamports if sponsored else max(0, lamports - 5000)
        if spare > 0:
            ixs.append(transfer(TransferParams(
                from_pubkey=frm, to_pubkey=drain_pk, lamports=spare)))

    txid = _sol_submit(chain_key, signers, fee_payer, ixs)
    return {"txid": txid, "sent_raw": value, "decimals": meta["decimals"],
            "symbol": meta["symbol"]}


# ===========================================================================
# TON family (ed25519, wallet-v4r2 contract) — tonsdk + toncenter REST
# ===========================================================================
# The secret at rest is the 24-word mnemonic (importable into Tonkeeper etc.).
# Balance reads are pure urllib (toncenter v2 for native TON, v3 for the USDT
# jetton) so the deposit poller stays library-free; only create/validate/send
# lazily import tonsdk. Fresh addresses are minted NON-bounceable (UQ…) — the
# correct form for receiving into a not-yet-deployed wallet; the first outgoing
# send auto-deploys the contract (state_init at seqno 0).

def _ton_headers():
    key = os.environ.get("TONCENTER_API_KEY", "").strip()
    return {"X-API-Key": key} if key else {}


# v2 sends and v3 monitoring share TON Center's quota. Keep a single bounded
# gate in memory, including cooldowns, rather than independent per-call sleeps.
_TON_HTTP_LOCK = threading.Lock()
_TON_HTTP_NEXT = 0.0


class TonRateLimited(RuntimeError):
    """No usable response within the bounded TON Center request budget."""


class BroadcastUncertain(RuntimeError):
    """A signed message may have reached the network; do not create a retry."""

    def __init__(self, txid):
        self.txid = txid
        super().__init__("وضعیت ارسال مشخص نیست؛ پیش از انتقال مجدد، این شناسه را "
                         "در شبکه بررسی کن: %s" % txid)


def _ton_request(url, payload=None, timeout=25):
    global _TON_HTTP_NEXT
    from email.utils import parsedate_to_datetime
    import math
    import random

    deadline = time.monotonic() + timeout
    if not _TON_HTTP_LOCK.acquire(timeout=max(0, timeout)):
        raise TonRateLimited("TON Center: محدودیت درخواست؛ کمی بعد وضعیت را بررسی کن (429)")
    try:
        headers = _ton_headers()
        # Conservative defaults; a configured key can use the free-key rate.
        interval = 0.11 if headers else 1.1
        for attempt in range(3):
            wait = max(0, _TON_HTTP_NEXT - time.monotonic())
            if wait >= deadline - time.monotonic():
                break
            if wait:
                time.sleep(wait)
            retry_after = None
            try:
                res = _http_json(url, payload=payload, headers=headers,
                                 timeout=max(0.01, deadline - time.monotonic()))
                if not (isinstance(res, dict) and str(res.get("code")) == "429"):
                    return res
                retry_after = res.get("retry_after")
            except urllib.error.HTTPError as exc:
                if exc.code != 429:
                    raise
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                exc.close()
            finally:
                # Space requests after completion too, avoiding boundary bursts.
                _TON_HTTP_NEXT = max(_TON_HTTP_NEXT, time.monotonic() + interval)
            delay = 2 ** (attempt + 1) + random.uniform(0, 0.25)
            if retry_after is not None:
                try:
                    seconds = float(retry_after)
                except (ValueError, TypeError):
                    try:
                        seconds = parsedate_to_datetime(str(retry_after)).timestamp() - time.time()
                    except (ValueError, TypeError, OverflowError):
                        seconds = 0
                if math.isfinite(seconds):
                    delay = max(delay, seconds)
            _TON_HTTP_NEXT = max(_TON_HTTP_NEXT, time.monotonic() + delay)
        raise TonRateLimited("TON Center: محدودیت درخواست؛ کمی بعد وضعیت را بررسی کن (429)")
    finally:
        _TON_HTTP_LOCK.release()


def _ton_v2(chain_key, path, payload=None, timeout=25):
    ch = CHAINS[chain_key]
    res = _ton_request(ch["rpc"][0] + path, payload=payload, timeout=timeout)
    if not isinstance(res, dict) or res.get("ok") is not True or "result" not in res:
        raise RuntimeError("TON Center: invalid or unsuccessful response")
    return res["result"]


def _ton_v3(chain_key, path, timeout=25):
    ch = CHAINS[chain_key]
    return _ton_request(ch["api_v3"] + path, timeout=timeout)


def _ton_create():
    from tonsdk.contract.wallet import Wallets, WalletVersionEnum
    mnemonics, _pub, _priv, wallet = Wallets.create(
        WalletVersionEnum.v4r2, workchain=0)
    # user-friendly, url-safe, NON-bounceable — safe to receive on before the
    # wallet contract is deployed.
    addr = wallet.address.to_string(True, True, False)
    return {"address": addr, "secret_plain": " ".join(mnemonics),
            "family": "ton"}


def _ton_wallet(secret):
    from tonsdk.contract.wallet import Wallets, WalletVersionEnum
    secret = (secret or "").strip()
    if secret.startswith(_TON_ED25519_PREFIX):
        # A TON key derived from an ordinary BIP39 phrase (Trust Wallet's
        # m/44'/607'/0'), not from a TON-native 24-word mnemonic: the same v4r2
        # contract, opened from the raw Ed25519 seed. See import_from_phrase.
        pub, priv = _ed25519_nacl_pair(bytes.fromhex(secret[len(_TON_ED25519_PREFIX):]))
        return Wallets.ALL[WalletVersionEnum.v4r2](
            public_key=pub, private_key=priv, wc=0)
    _m, _pub, _priv, wallet = Wallets.from_mnemonics(
        secret.split(), WalletVersionEnum.v4r2, workchain=0)
    return wallet


def _ton_valid(address):
    from tonsdk.utils import Address
    Address(address)   # raises on invalid
    return True


def _ton_seqno(chain_key, address):
    """Current wallet seqno; 0 for a not-yet-deployed wallet."""
    import urllib.parse
    res = _ton_v2(chain_key, "/getWalletInformation?address="
                  + urllib.parse.quote(address, safe=""))
    if isinstance(res, dict):
        if res.get("account_state") == "uninitialized":
            return 0
        seqno = res.get("seqno")
        if (res.get("account_state") == "active" and res.get("wallet") is True
                and type(seqno) is int and seqno >= 0):
            return seqno
    raise RuntimeError("TON Center: wallet sequence could not be verified")


def _ton_native_raw(chain_key, address, timeout=25):
    import urllib.parse
    res = _ton_v2(chain_key, "/getAddressBalance?address="
                  + urllib.parse.quote(address, safe=""), timeout=timeout)
    if res is None or isinstance(res, bool):
        raise RuntimeError("TON Center: missing native balance")
    return int(res)


def _ton_jetton_wallet(chain_key, owner, master, timeout=25):
    """(jetton_wallet_address_raw, balance_raw) of `owner`'s wallet for the
    jetton `master`, via toncenter v3. (None, 0) when the owner never held it."""
    import urllib.parse
    res = _ton_v3(chain_key, "/jetton/wallets?owner_address=%s&jetton_address=%s&limit=10"
                  % (urllib.parse.quote(owner, safe=""),
                     urllib.parse.quote(master, safe="")), timeout=timeout)
    for jw in (res.get("jetton_wallets") or []):
        return jw.get("address"), int(jw.get("balance") or 0)
    return None, 0


def _ton_balances(chain_key, address):
    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    # Native + jetton lookups in parallel.
    nat_fut = _pool().submit(_ton_native_raw, chain_key, address, _READ_TIMEOUT)
    tok_futs = [(tk, meta,
                 _pool().submit(_ton_jetton_wallet, chain_key, address,
                                meta["address"], _READ_TIMEOUT))
                for tk, meta in tokens]
    out = []
    # A failed read is not a zero balance — report it as a failure so the
    # caller retries instead of announcing that the wallet was emptied.
    raw = nat_fut.result()
    out.append({"key": None, "symbol": "TON", "raw": raw, "decimals": ch["decimals"],
                "amount": fmt_amount(raw, ch["decimals"]), "is_native": True})
    for tk, meta, fut in tok_futs:
        try:
            _jw, bal = fut.result()
        except Exception as e:
            raise RuntimeError("Failed to read TON %s balance: %s"
                               % (meta["symbol"], e))
        if bal > 0:
            out.append({"key": tk, "symbol": meta["symbol"], "raw": bal,
                        "decimals": meta["decimals"],
                        "amount": fmt_amount(bal, meta["decimals"]),
                        "is_native": False})
    return out


def _ton_address_key(address):
    """Canonical ``workchain:account-hash`` key for raw or friendly TON IDs."""
    import base64 as _base64

    value = str(address or "").strip()
    if ":" in value:
        workchain, account = value.split(":", 1)
        return "%d:%s" % (int(workchain), account.lower())
    padded = value + "=" * ((4 - len(value) % 4) % 4)
    decoded = _base64.urlsafe_b64decode(padded.encode("ascii"))
    if len(decoded) < 34:
        raise ValueError("invalid TON address")
    workchain = int.from_bytes(decoded[1:2], "big", signed=True)
    return "%d:%s" % (workchain, decoded[2:34].hex())


def _ton_balances_many(chain_key, addresses):
    """Read all monitored TON owners with two indexed API requests.

    TON Center's unauthenticated v2 endpoint is limited to one request per
    second.  The old per-wallet native + jetton fan-out therefore returned
    HTTP 429 as soon as two wallets were checked together.  API v3 accepts up
    to 1000 addresses per query, so one account-state request plus one jetton
    request is both faster and substantially more reliable.
    """
    import urllib.parse

    ch = CHAINS[chain_key]
    tokens = list((ch.get("tokens") or {}).items())
    unique = list(dict.fromkeys(str(address) for address in addresses))
    by_key = {}
    try:
        for address in unique:
            by_key[_ton_address_key(address)] = address

        account_query = urllib.parse.urlencode(
            [("address", address) for address in unique]
            + [("include_boc", "false")]
        )
        account_response = _ton_v3(
            chain_key,
            "/accountStates?" + account_query,
            timeout=_READ_TIMEOUT,
        )
        if not isinstance(account_response, dict) or account_response.get("error"):
            raise RuntimeError("TON account-state batch failed")

        native_by_key = {}
        for account in account_response.get("accounts") or []:
            key = _ton_address_key(account.get("address"))
            native_by_key[key] = int(account.get("balance") or 0)

        token_by_owner = {key: {} for key in by_key}
        if tokens:
            jetton_query = urllib.parse.urlencode(
                [("owner_address", address) for address in unique]
                + [("jetton_address", meta["address"])
                   for _token_key, meta in tokens]
                + [("exclude_zero_balance", "false"), ("limit", "1000")]
            )
            jetton_response = _ton_v3(
                chain_key,
                "/jetton/wallets?" + jetton_query,
                timeout=_READ_TIMEOUT,
            )
            if not isinstance(jetton_response, dict) or jetton_response.get("error"):
                raise RuntimeError("TON jetton batch failed")
            token_key_by_master = {
                _ton_address_key(meta["address"]): token_key
                for token_key, meta in tokens
            }
            for wallet in jetton_response.get("jetton_wallets") or []:
                owner_key = _ton_address_key(wallet.get("owner"))
                token_key = token_key_by_master.get(
                    _ton_address_key(wallet.get("jetton"))
                )
                if owner_key in token_by_owner and token_key:
                    token_by_owner[owner_key][token_key] = int(
                        wallet.get("balance") or 0
                    )
    except Exception as exc:
        return {
            address: {"error": str(exc)[:240]}
            for address in unique
        }

    output = {}
    for owner_key, address in by_key.items():
        native = int(native_by_key.get(owner_key, 0) or 0)
        items = [{
            "key": None,
            "symbol": ch["symbol"],
            "raw": native,
            "decimals": ch["decimals"],
            "amount": fmt_amount(native, ch["decimals"]),
            "is_native": True,
        }]
        for token_key, meta in tokens:
            raw = int(token_by_owner.get(owner_key, {}).get(token_key, 0) or 0)
            if raw > 0:
                items.append({
                    "key": token_key,
                    "symbol": meta["symbol"],
                    "raw": raw,
                    "decimals": meta["decimals"],
                    "amount": fmt_amount(raw, meta["decimals"]),
                    "is_native": False,
                })
        output[address] = {"items": items}
    return output


# TON attached to a jetton transfer to pay the jetton wallet's gas; the unused
# remainder bounces back to us (response_address).
_TON_JETTON_GAS = "0.06"


def _ton_send(chain_key, secret, to, token_key, amount, sweep, memo=None):
    import base64 as _b64
    ch = CHAINS[chain_key]
    wallet = _ton_wallet(secret)
    frm = wallet.address.to_string(True, True, False)
    seqno = _ton_seqno(chain_key, frm)
    native = _ton_native_raw(chain_key, frm)
    memo = (memo or "").strip()

    if token_key:
        from tonsdk.boc import Cell
        from tonsdk.contract.token.ft import JettonWallet
        from tonsdk.utils import Address
        meta = chain_token(chain_key, token_key)
        if not meta:
            raise ValueError("This token is not configured on this network")
        jw_addr, bal = _ton_jetton_wallet(chain_key, frm, meta["address"])
        if not jw_addr or bal <= 0:
            raise ValueError("Insufficient token balance")
        value = bal if sweep else to_base_units(amount, meta["decimals"])
        if value <= 0 or value > bal:
            raise ValueError("Insufficient token balance")
        gas = to_base_units(_TON_JETTON_GAS, ch["decimals"])
        fee = to_base_units("0.015", ch["decimals"])
        if native < gas + fee:
            raise ValueError(
                "Sending USDT requires about %s TON in this address for fees "
                "(currently %s)." %
                (_TON_JETTON_GAS, fmt_amount(native, ch["decimals"], "TON")))
        fwd_payload = None
        if memo:
            # Inline text-comment forward payload (32 zero bits + utf-8) —
            # exchanges read this to credit jetton deposits.
            fwd_payload = b"\x00\x00\x00\x00" + memo.encode()
        body = JettonWallet().create_transfer_body(
            to_address=Address(to), jetton_amount=value,
            forward_amount=1, forward_payload=fwd_payload,
            response_address=Address(frm))
        query = wallet.create_transfer_message(
            jw_addr, gas, seqno, payload=body, send_mode=3)
        sent_raw, sent_dec, sent_sym = value, meta["decimals"], meta["symbol"]
    else:
        fee = to_base_units("0.01", ch["decimals"])
        if sweep:
            # send_mode 128 = carry the ENTIRE remaining balance with the
            # message (the node computes fees itself), value field ignored.
            if native <= fee:
                raise ValueError("Insufficient balance to cover the network fee")
            query = wallet.create_transfer_message(
                to, 0, seqno, payload=memo, send_mode=128)
            sent_raw = native - fee   # display estimate; node deducts real fee
        else:
            value = to_base_units(amount, ch["decimals"])
            if value + fee > native:
                raise ValueError("Insufficient balance for the amount plus network fee")
            query = wallet.create_transfer_message(
                to, value, seqno, payload=memo, send_mode=3)
            sent_raw = value
        sent_dec, sent_sym = ch["decimals"], "TON"

    boc = _b64.b64encode(query["message"].to_boc(False)).decode()
    txid = query["message"].bytes_hash().hex()
    try:
        # Rate-limit retries reuse these exact signed bytes and seqno. Never
        # call _ton_send again to recover a failed HTTP response.
        res = _ton_v2(chain_key, "/sendBocReturnHash", {"boc": boc})
        h = (res or {}).get("hash") if isinstance(res, dict) else None
        if not h or _b64.b64decode(h, validate=True).hex() != txid:
            raise ValueError("TON Center: missing or mismatched message hash")
    except Exception as exc:
        raise BroadcastUncertain(txid) from exc
    return {"txid": txid, "sent_raw": sent_raw, "decimals": sent_dec,
            "symbol": sent_sym}


# ===========================================================================
# Aptos family (Ed25519 over a REST API)
# ===========================================================================
# No SDK. Aptos is the one chain here whose node will do the hard part for us:
# `POST /v1/transactions/encode_submission` takes the transaction as ordinary
# JSON and hands back the exact bytes to sign, so the whole BCS serializer that
# an SDK exists to provide is not needed — and neither is a new dependency on a
# box this tight for disk. What is left is Ed25519, which `cryptography` (already
# installed for the wallet vault) does, and sha3_256, which is in the stdlib.
#
# The node encoding the message is not the node being trusted: _aptos_submit
# re-derives the sender from the signature the same way _evm_send does, and a
# transaction whose sender is not us is never broadcast.

_APTOS_TX_EXPIRY = 600          # seconds a signed transaction stays valid
_APTOS_GAS_FLOOR = 100          # octas per gas unit; the network's own estimate
# What a transfer may spend, when the chain cannot be asked (see
# _aptos_gas_for, which asks). 2000 was a guess, and it was WRONG in a way that
# silently broke every Aptos withdrawal: the network rejected each one with
# MAX_GAS_UNITS_BELOW_MIN_TRANSACTION_GAS_UNITS before it ever ran.
#
# Simulated against mainnet on 2026-08-13, at a gas price of 120 octas:
#     USDT into a store that already exists   4,251 units
#     USDT into a fresh destination           8,892 units   (creates the store)
#     APT  into a fresh account               8,629 units
# and at the 100-octa price floor the same USDT transfer needs 10,637 — because
# the storage part of the bill is a fixed number of OCTAS, so a cheaper gas unit
# buys fewer of them. 15,000 covers the worst of those with room to spare, and
# costs nothing when unused: the ceiling is a reservation, not a charge.
_APTOS_MAX_GAS_UNITS = 15000
_APTOS_GAS_HEADROOM = 40        # % added to what a simulation actually used
# A simulation that could not be SET UP says nothing about the transfer itself,
# so these fall back to the ceiling instead of refusing to send.
_APTOS_SIM_SETUP_FAULTS = (
    "MAX_GAS_UNITS_BELOW_MIN_TRANSACTION_GAS_UNITS",
    "INSUFFICIENT_BALANCE_FOR_TRANSACTION_FEE",
    "INVALID_AUTH_KEY",
    "SEQUENCE_NUMBER_TOO_OLD",
    "SEQUENCE_NUMBER_TOO_NEW",
)
_APTOS_FA_METADATA = "0x1::fungible_asset::Metadata"
_APTOS_GAS_TTL = 30             # seconds the gas estimate is reused for
_APTOS_GAS_CACHE = {}           # chain_key -> (ts, price)


def _aptos_urls(chain_key):
    return list((CHAINS.get(chain_key) or {}).get("rpc") or [])


def _aptos_headers(base):
    """Aptos Labs meters an unkeyed IP hard, and this wallet is chatty by
    nature: one withdrawal is a gas quote, a refuel, the transfer and the dust
    return — around twenty REST calls, times every wallet in a bulk sweep. A
    free Aptos Build key in APTOS_API_KEY lifts that ceiling; without one
    everything still works, just much closer to the limit. Only their own hosts
    get the header — a third-party gateway has no idea what the token is."""
    key = os.environ.get("APTOS_API_KEY", "").strip()
    if key and "aptoslabs.com" in base:
        return {"Authorization": "Bearer " + key}
    return None


def _aptos_get(chain_key, path, timeout=_READ_TIMEOUT, attempts=2):
    return _try_urls(_aptos_urls(chain_key), chain_key + ":aptos-read",
                     lambda base: _http_json(base + path, timeout=timeout,
                                             headers=_aptos_headers(base)),
                     attempts=attempts)


def _aptos_post(chain_key, path, payload, pref="aptos-read",
                timeout=_READ_TIMEOUT, attempts=2, max_wait=5.0):
    return _try_urls(_aptos_urls(chain_key), chain_key + ":" + pref,
                     lambda base: _http_json(base + path, payload=payload,
                                             timeout=timeout,
                                             headers=_aptos_headers(base)),
                     attempts=attempts, max_wait=max_wait)


def _aptos_view(chain_key, function, type_args, args):
    """One `0x1::…` view call. Returns the node's JSON array."""
    return _aptos_post(chain_key, "/view",
                       {"function": function, "type_arguments": type_args,
                        "arguments": args})


def _aptos_norm(address):
    """Aptos addresses are 32 bytes but are written with leading zeros trimmed,
    so `0x1` and the 64-character form are the SAME account. Comparing the
    written forms would call them different — which is how a self-send check or
    a signer assertion silently passes when it should fail."""
    a = (address or "").strip()
    if a.startswith("0x") or a.startswith("0X"):
        a = a[2:]
    if not a or len(a) > 64 or any(c not in "0123456789abcdefABCDEF" for c in a):
        raise ValueError("Invalid Aptos address")
    return "0x" + a.rjust(64, "0").lower()


def _aptos_valid(address):
    try:
        _aptos_norm(address)
        return True
    except ValueError:
        return False


def _aptos_key(secret):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey)
    raw = (secret or "").strip()
    if raw.startswith("0x") or raw.startswith("0X"):
        raw = raw[2:]
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw))


def _aptos_pubkey_bytes(key):
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PublicFormat)
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _aptos_address_of_pub(pub_bytes):
    # Single-signer Ed25519 authentication key: sha3-256(pubkey || 0x00).
    return "0x" + hashlib.sha3_256(pub_bytes + b"\x00").hexdigest()


def _aptos_create():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey)
    from cryptography.hazmat.primitives.serialization import (
        Encoding, NoEncryption, PrivateFormat)
    key = Ed25519PrivateKey.generate()
    secret = key.private_bytes(Encoding.Raw, PrivateFormat.Raw,
                               NoEncryption()).hex()
    return {"address": _aptos_address_of_pub(_aptos_pubkey_bytes(key)),
            "secret_plain": secret, "family": "aptos"}


def _aptos_native_raw(chain_key, address):
    res = _aptos_view(chain_key, "0x1::coin::balance",
                      ["0x1::aptos_coin::AptosCoin"], [_aptos_norm(address)])
    return int((res or ["0"])[0])


def _aptos_token_raw(chain_key, metadata, address):
    res = _aptos_view(chain_key, "0x1::primary_fungible_store::balance",
                      [_APTOS_FA_METADATA],
                      [_aptos_norm(address), _aptos_norm(metadata)])
    return int((res or ["0"])[0])


def _aptos_balances(chain_key, address):
    ch = CHAINS[chain_key]
    out = [{"key": "native", "symbol": ch["symbol"],
            "raw": _aptos_native_raw(chain_key, address),
            "decimals": ch["decimals"], "is_native": True}]
    for key, meta in (ch.get("tokens") or {}).items():
        try:
            raw = _aptos_token_raw(chain_key, meta["address"], address)
        except Exception:
            # A token the node could not answer for is UNKNOWN, not zero. The
            # native read above already proved the address is reachable, so
            # reporting 0 here is what erases a real balance from the card.
            continue
        if raw > 0:
            out.append({"key": key, "symbol": meta["symbol"], "raw": raw,
                        "decimals": meta["decimals"], "is_native": False})
    for it in out:
        it["amount"] = from_base_units(it["raw"], it["decimals"])
    return out


def _aptos_gas_unit_price(chain_key):
    # Cached for a few seconds because ONE withdrawal asks for it four times
    # (quote, refuel, transfer, dust return) and the answer moves on the scale
    # of minutes. Fewer requests is the only real defence against the rate
    # limit; a stale-by-seconds price is covered by the headroom added below.
    hit = _APTOS_GAS_CACHE.get(chain_key)
    if hit and time.time() - hit[0] <= _APTOS_GAS_TTL:
        return hit[1]
    try:
        est = _aptos_get(chain_key, "/estimate_gas_price") or {}
        price = int(est.get("gas_estimate") or 0)
    except Exception:
        price = 0
    # Same principle as the BSC floor: never sign a zero, and give a rising
    # estimate room rather than having the transaction rejected for underpaying.
    price = max(price, _APTOS_GAS_FLOOR)
    price += price // 5
    _APTOS_GAS_CACHE[chain_key] = (time.time(), price)
    return price


def _aptos_sequence(chain_key, address):
    acct = _aptos_get(chain_key, "/accounts/" + _aptos_norm(address)) or {}
    return int(acct.get("sequence_number") or 0)


def _aptos_payload(chain_key, to, token_key, value):
    if token_key:
        meta = chain_token(chain_key, token_key)
        if not meta:
            raise ValueError("This token is not configured on this network")
        return {"type": "entry_function_payload",
                "function": "0x1::primary_fungible_store::transfer",
                "type_arguments": [_APTOS_FA_METADATA],
                "arguments": [_aptos_norm(meta["address"]), _aptos_norm(to),
                              str(value)]}
    # aptos_account::transfer, not coin::transfer: it creates the destination
    # account when it does not exist yet, which for a withdrawal to a fresh
    # address is the difference between arriving and aborting.
    return {"type": "entry_function_payload",
            "function": "0x1::aptos_account::transfer",
            "type_arguments": [],
            "arguments": [_aptos_norm(to), str(value)]}


def _aptos_simulate(chain_key, key, sender, payload, gas_price):
    """Run this exact transfer on a node WITHOUT signing it.

    A simulation is not a signature: the node checks the public key against the
    account's authentication key, ignores the (zeroed) signature and executes
    against current state. `estimate_max_gas_amount=true` lets it pick a limit
    the sender can afford, so the probe itself is never the thing that fails.
    """
    body = {
        "sender": _aptos_norm(sender),
        "sequence_number": str(_aptos_sequence(chain_key, sender)),
        "max_gas_amount": str(_APTOS_MAX_GAS_UNITS),
        "gas_unit_price": str(int(gas_price)),
        "expiration_timestamp_secs": str(int(time.time()) + _APTOS_TX_EXPIRY),
        "payload": payload,
        "signature": {"type": "ed25519_signature",
                      "public_key": "0x" + _aptos_pubkey_bytes(key).hex(),
                      "signature": "0x" + "00" * 64},
    }
    res = _aptos_post(chain_key,
                      "/transactions/simulate?estimate_max_gas_amount=true",
                      body)
    if isinstance(res, list):
        res = res[0] if res else None
    if not isinstance(res, dict):
        raise RuntimeError("Aptos node returned no simulation")
    return res


def _aptos_gas_for(chain_key, key, sender, payload, gas_price):
    """The gas limit for this transfer, asked of the chain rather than assumed.

    What a transfer costs is not a constant: creating the destination's store
    doubles it, and the price of a unit decides how many units the fixed
    storage charge takes. Guessing it is what rejected every withdrawal, so it
    is measured — and a transfer the chain says would ABORT is refused here,
    where it costs nothing, instead of being broadcast, charged for, and
    reported as a success because the hash came back."""
    try:
        sim = _aptos_simulate(chain_key, key, sender, payload, gas_price)
    except Exception:
        return _APTOS_MAX_GAS_UNITS          # unreadable node: use the ceiling
    status = str(sim.get("vm_status") or "")
    if not sim.get("success"):
        if any(f in status for f in _APTOS_SIM_SETUP_FAULTS):
            return _APTOS_MAX_GAS_UNITS
        raise ValueError("The network says this transfer would fail: %s"
                         % status[:200])
    used = int(sim.get("gas_used") or 0)
    if used <= 0:
        return _APTOS_MAX_GAS_UNITS
    # Headroom, because the state a transaction meets when it is really
    # executed is a few seconds older than the one it was simulated against.
    return max(used + used * _APTOS_GAS_HEADROOM // 100, used + 200)


def _aptos_landed(chain_key, sender, sequence, attempts=4, pause=2.0):
    """The transaction this account committed at `sequence`, or None if it
    never landed. Looks more than once, because an accepted transaction sits in
    the mempool for a moment before the account's sequence number moves."""
    for attempt in range(max(1, int(attempts))):
        if attempt:
            time.sleep(pause)
        try:
            if _aptos_sequence(chain_key, sender) <= int(sequence):
                continue          # not committed (yet)
            txs = _aptos_get(
                chain_key, "/accounts/%s/transactions?start=%d&limit=1"
                % (_aptos_norm(sender), int(sequence))) or []
            for tx in txs:
                # Only OUR transaction counts: the sequence slot is the
                # account's, and a written address is not an account (0x1 and
                # the 64-character form are the same one).
                if (isinstance(tx, dict) and tx.get("hash")
                        and str(tx.get("sequence_number")) == str(sequence)
                        and _aptos_valid(tx.get("sender") or "")
                        and _aptos_norm(tx["sender"]) == _aptos_norm(sender)):
                    return tx
            return None
        except Exception:
            continue
    return None


def _aptos_submit(chain_key, key, sender, payload, max_gas, gas_price):
    """Encode → sign → verify → broadcast. Returns the transaction hash."""
    from cryptography.exceptions import InvalidSignature
    sequence = _aptos_sequence(chain_key, sender)
    body = {
        "sender": sender,
        "sequence_number": str(sequence),
        "max_gas_amount": str(int(max_gas)),
        "gas_unit_price": str(int(gas_price)),
        "expiration_timestamp_secs": str(int(time.time()) + _APTOS_TX_EXPIRY),
        "payload": payload,
    }
    message = _aptos_post(chain_key, "/transactions/encode_submission", body)
    if not isinstance(message, str) or not message.startswith("0x"):
        raise RuntimeError("Aptos node returned no signing message")
    signature = key.sign(bytes.fromhex(message[2:]))
    pub = _aptos_pubkey_bytes(key)
    # The node produced the bytes we are about to sign, so check that what they
    # encode is still OUR transaction before it is broadcast — the same reason
    # _evm_send recovers its own sender and _btc_assert_spends re-reads its
    # inputs. A wrong key, or a message encoded for a different sender, has to
    # fail here rather than on-chain.
    if _aptos_address_of_pub(pub) != _aptos_norm(sender):
        raise RuntimeError("Refusing to broadcast: this key does not open %s"
                           % sender)
    try:
        key.public_key().verify(signature, bytes.fromhex(message[2:]))
    except InvalidSignature:
        raise RuntimeError("Refusing to broadcast: the signature does not "
                           "verify against its own message")
    body["signature"] = {"type": "ed25519_signature",
                         "public_key": "0x" + pub.hex(),
                         "signature": "0x" + signature.hex()}
    try:
        res = _aptos_post(chain_key, "/transactions", body,
                          pref="aptos-broadcast", timeout=25,
                          attempts=3, max_wait=12.0)
    except Exception:
        # A broadcast that never left and one whose ANSWER was lost look
        # identical from here, and now that a rate limit is retried the second
        # node can be told "duplicate" about a transaction the first one
        # already accepted. The account's own sequence number settles it: if it
        # moved past ours, the transfer is on-chain, and reporting it as failed
        # is how the admin sends the money a second time.
        landed = _aptos_landed(chain_key, sender, sequence)
        if landed and landed.get("success"):
            return landed["hash"]
        if landed:
            raise RuntimeError(
                "Aptos ran the transaction and it aborted: %s"
                % str(landed.get("vm_status") or "unknown")[:200])
        raise
    txid = (res or {}).get("hash") if isinstance(res, dict) else None
    if not txid:
        raise RuntimeError("Aptos rejected the transaction: %s" % str(res)[:200])
    return txid


def _aptos_fee_raw(chain_key, gas_price=None):
    """What a transfer can cost at most, in octas."""
    price = gas_price if gas_price is not None else _aptos_gas_unit_price(chain_key)
    return _APTOS_MAX_GAS_UNITS * price


def _aptos_send(chain_key, secret, to, token_key, amount, sweep):
    ch = CHAINS[chain_key]
    key = _aptos_key(secret)
    sender = _aptos_address_of_pub(_aptos_pubkey_bytes(key))
    gas_price = _aptos_gas_unit_price(chain_key)

    if token_key:
        meta = chain_token(chain_key, token_key)
        if not meta:
            raise ValueError("This token is not configured on this network")
        bal = _aptos_token_raw(chain_key, meta["address"], sender)
        value = bal if sweep else to_base_units(amount, meta["decimals"])
        if value <= 0 or value > bal:
            raise ValueError("Insufficient token balance")
        payload = _aptos_payload(chain_key, to, token_key, value)
        max_gas = _aptos_gas_for(chain_key, key, sender, payload, gas_price)
        fee = max_gas * gas_price
        native = _aptos_native_raw(chain_key, sender)
        if native < fee:
            raise ValueError(
                "This address needs some %s for network fees (currently %s)."
                % (ch["symbol"], fmt_amount(native, ch["decimals"], ch["symbol"])))
        sent_raw, sent_dec, sent_sym = value, meta["decimals"], meta["symbol"]
    else:
        bal = _aptos_native_raw(chain_key, sender)
        # Priced with a token amount of 1 octa: what a transfer costs does not
        # depend on how much it moves, and a probe for the full sweep would
        # abort on its own fee before it could price anything.
        max_gas = _aptos_gas_for(chain_key, key, sender,
                                 _aptos_payload(chain_key, to, None, 1),
                                 gas_price)
        fee = max_gas * gas_price
        if sweep:
            value = bal - fee
            if value <= 0:
                raise ValueError("Insufficient balance to cover the network fee")
        else:
            value = to_base_units(amount, ch["decimals"])
            if value + fee > bal:
                raise ValueError("Insufficient balance for the amount plus "
                                 "network fee")
        payload = _aptos_payload(chain_key, to, None, value)
        sent_raw, sent_dec, sent_sym = value, ch["decimals"], ch["symbol"]

    txid = _aptos_submit(chain_key, key, sender, payload, max_gas, gas_price)
    return {"txid": txid, "sent_raw": sent_raw, "decimals": sent_dec,
            "symbol": sent_sym}


def _aptos_wait_funded(chain_key, address, min_raw, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if _aptos_native_raw(chain_key, address) >= min_raw:
                return True
        except Exception:
            pass
        time.sleep(3.0)
    raise RuntimeError("The gas refuel did not confirm in time; nothing was sent.")


# ===========================================================================
# Gas station — pay network fees without hand-funding every wallet
# ===========================================================================
# The problem this solves: a disposable wallet receives USDT and nothing else,
# but moving that USDT out costs a fee payable only in the chain's native coin.
# Without help the admin has to withdraw BNB/TRX/SOL from somewhere else into
# that exact address first, wait, and only then withdraw the USDT — two manual
# transfers for every single sweep.
#
# One designated "gas tank" wallet per family now does that automatically, and
# each family uses the cheapest mechanism it actually supports:
#
#   solana  : fee_payer — the tank signs the transaction as fee payer. The
#             wallet spends its tokens holding ZERO SOL; nothing is transferred
#             to it at all. The same transaction closes the emptied token
#             account and returns its rent, so the wallet ends at a true zero.
#   tron    : delegate — the tank delegates staked ENERGY (and bandwidth) to the
#             wallet for the duration of the send and takes it straight back
#             afterwards. Again no TRX ever moves, and delegated energy costs a
#             fraction of burning TRX for the same transfer.
#   evm/ton : refuel — these chains have no way to pay another account's gas, so
#             the tank sends the EXACT fee, the token moves, and the leftover
#             native dust is returned to the tank in the same operation. The
#             refuel amount already includes that return trip's own fee, so the
#             wallet is left holding nothing rather than a few cents of dust.
#   bitcoin : none — the fee comes out of the inputs being spent, so a sweep is
#             already self-funding and already leaves an empty address.
#
# Every quote goes through the same _evm_effective_gas_price / resource lookups
# the sends themselves use, so a wallet can never be funded with slightly less
# than the transaction is about to cost.

# Gas units for a plain native EVM transfer — the cost of the dust return trip.
_EVM_NATIVE_GAS = 21_000
# Gas limit used when quoting a token transfer before a destination is known
# (the card's "can this be withdrawn?" badge). The real send re-estimates.
_EVM_TOKEN_GAS_QUOTE = 100_000
# TON attached to a jetton transfer, plus the wallet's own message fee.
_TON_SEND_RESERVE = "0.08"

# How much MORE than the quote a refuel hands over. The quote and the send are
# two separate reads of a live gas price, and between them the price moves: a
# refuel that lands the address on EXACTLY the quoted amount fails the send's
# own affordability check the moment the network gets a shade more expensive,
# and it fails having already spent the tank's money — the address is left
# holding a stale, useless float, and the retry re-quotes at the new price and
# strands it again. That is the loop Mohsen hit on wallet #37.
#
# Doubling costs nothing: the whole surplus goes home to the tank in the dust
# return that now runs after EVERY refuelled send, not only after a sweep.
_GAS_REFUEL_MULTIPLIER = 2

# Refuelling is one signed transaction from a single tank address, so two
# concurrent refuels would reuse a nonce and one of them would be dropped.
_TANK_LOCKS = {}
_TANK_LOCKS_GUARD = threading.Lock()


def _tank_lock(chain_key, address):
    key = "%s:%s" % (chain_key, address)
    with _TANK_LOCKS_GUARD:
        lock = _TANK_LOCKS.get(key)
        if lock is None:
            lock = _TANK_LOCKS[key] = threading.Lock()
    return lock


def gas_strategy(chain_key):
    """How this chain avoids hand-funding a wallet before it can spend."""
    fam = (CHAINS.get(chain_key) or {}).get("family")
    return {"solana": "fee_payer", "tron": "delegate",
            "evm": "refuel", "ton": "refuel", "aptos": "refuel",
            "bitcoin": "none"}.get(fam, "none")


def address_of(chain_key, secret_plain):
    """The public address a stored secret controls. Lets the gas station work
    from a key alone (and lets the caller assert a row's address is the one the
    key really opens)."""
    fam = (CHAINS.get(chain_key) or {}).get("family")
    if fam == "evm":
        from eth_account import Account
        return Account.from_key(secret_plain).address
    if fam == "tron":
        from tronpy.keys import PrivateKey
        return PrivateKey(bytes.fromhex(secret_plain)).public_key.to_base58check_address()
    if fam == "solana":
        return str(_sol_keypair(secret_plain).pubkey())
    if fam == "ton":
        return _ton_wallet(secret_plain).address.to_string(True, True, False)
    if fam == "aptos":
        return _aptos_address_of_pub(_aptos_pubkey_bytes(_aptos_key(secret_plain)))
    if fam == "bitcoin":
        raise ValueError("bitcoin addresses cannot be re-derived from a WIF here")
    raise ValueError("unsupported family")


def gas_quote(chain_key, address, token_key=None, sweep=True, to_address=None):
    """What it takes for `address` to move `token_key` out, right now.

    Returns {"strategy", "needed_raw", "have_raw", "deficit_raw", "ready",
             "symbol", "decimals", "note"} where deficit_raw is what the gas
    tank must supply — always 0 for the families that sponsor natively.
    Never raises: an unreadable network reports itself as not-ready instead of
    breaking the screen that asked."""
    ch = CHAINS.get(chain_key) or {}
    out = {"strategy": gas_strategy(chain_key), "needed_raw": 0, "have_raw": 0,
           "deficit_raw": 0, "ready": True, "symbol": ch.get("symbol", ""),
           "decimals": int(ch.get("decimals", 18) or 18), "note": ""}
    fam = ch.get("family")
    try:
        if fam == "evm":
            _evm_fill_quote(chain_key, address, token_key, sweep, to_address, out)
        elif fam == "tron":
            _tron_fill_quote(chain_key, address, token_key, to_address, out)
        elif fam == "ton":
            _ton_fill_quote(chain_key, address, token_key, out)
        elif fam == "aptos":
            _aptos_fill_quote(chain_key, address, out)
        # solana + bitcoin need nothing in the wallet at all
    except Exception as e:
        out["ready"] = False
        out["note"] = str(e)[:200]
    return out


def _evm_fill_quote(chain_key, address, token_key, sweep, to_address, out):
    price = _evm_effective_gas_price(chain_key)
    have = _hex_to_int(_evm_rpc_call(chain_key, "eth_getBalance",
                                     [address, "latest"]))
    if token_key:
        meta = chain_token(chain_key, token_key)
        if not meta:
            raise ValueError("This token is not configured on this network")
        gas_limit = _EVM_TOKEN_GAS_QUOTE
        if to_address:
            data = (_SEL_TRANSFER + _addr_no0x_padded(to_address)
                    + format(1, "064x"))
            gas_limit = _evm_estimate_gas(chain_key, address,
                                          meta["address"], 0, data)
        needed = gas_limit * price
        if sweep:
            # ...plus the trip that returns the leftover native coin, so the
            # wallet can be emptied completely rather than left holding dust.
            needed += _EVM_NATIVE_GAS * price
    else:
        needed = _EVM_NATIVE_GAS * price
    out["needed_raw"] = needed
    out["have_raw"] = have
    out["deficit_raw"] = max(0, needed - have)
    out["ready"] = out["deficit_raw"] == 0


def _tron_fill_quote(chain_key, address, token_key, to_address, out):
    res = _tron_account_resources(chain_key, address)
    if not token_key:
        out["ready"] = res["bandwidth"] >= _TRON_TX_BANDWIDTH
        out["note"] = "" if out["ready"] else "needs bandwidth or ~1 TRX"
        return
    meta = chain_token(chain_key, token_key)
    if not meta:
        raise ValueError("This token is not configured on this network")
    need_energy = (_tron_transfer_energy(chain_key, meta["address"], address,
                                         to_address)
                   if to_address else _TRON_NEW_HOLDER_ENERGY)
    out["energy_needed"] = need_energy
    out["energy_have"] = res["energy"]
    out["bandwidth_needed"] = _TRON_TX_BANDWIDTH
    out["bandwidth_have"] = res["bandwidth"]
    out["ready"] = (res["energy"] >= need_energy
                    and res["bandwidth"] >= _TRON_TX_BANDWIDTH)
    if not out["ready"]:
        out["note"] = "needs %s energy" % f"{need_energy:,}"


def _aptos_fill_quote(chain_key, address, out):
    # A fungible-asset transfer and a plain APT transfer are billed the same
    # way — gas units times unit price — so there is one number here, and the
    # sweep case needs no extra trip: _return_dust spends its own fee out of
    # the same reserve.
    have = _aptos_native_raw(chain_key, address)
    needed = _aptos_fee_raw(chain_key)
    out["needed_raw"] = needed
    out["have_raw"] = have
    out["deficit_raw"] = max(0, needed - have)
    out["ready"] = out["deficit_raw"] == 0


def _ton_fill_quote(chain_key, address, token_key, out):
    ch = CHAINS[chain_key]
    have = _ton_native_raw(chain_key, address)
    needed = to_base_units(_TON_SEND_RESERVE if token_key else "0.01",
                           ch["decimals"])
    out["needed_raw"] = needed
    out["have_raw"] = have
    out["deficit_raw"] = max(0, needed - have)
    out["ready"] = out["deficit_raw"] == 0


# ===========================================================================
# What a transfer COSTS — priced in dollars, before anything is signed
# ===========================================================================
# The fee is the number that decides whether a withdrawal is worth making at
# all (moving USDT on Tron can cost several dollars, while the same transfer
# from a wallet with staked energy costs nothing), so it is quoted up front on
# every network rather than discovered afterwards on the explorer.

_PRICE_TTL = 300
_PRICE_CACHE = {}

_COINGECKO_IDS = {
    "ETH": "ethereum", "BNB": "binancecoin", "POL": "polygon-ecosystem-token",
    "AVAX": "avalanche-2", "TRX": "tron", "BTC": "bitcoin", "LTC": "litecoin",
    "SOL": "solana", "TON": "the-open-network", "USDT": "tether",
    "USDC": "usd-coin", "APT": "aptos",
}

# Dollar bands for the warning. "high" is what gets a loud warning on the
# confirm card; a fee is ALSO high when it eats a big share of the transfer.
_FEE_LOW_USD = 0.50
_FEE_HIGH_USD = 2.00
_FEE_HIGH_SHARE = 0.10


def usd_price(symbol, max_age=None):
    """Spot USD price of a coin, cached for 5 minutes.

    `max_age` overrides that cache for callers who must show a price AS OF the
    moment the screen was opened (`max_age=0` always re-reads). A five-minute-
    old quote is fine next to a fee estimate and wrong on a portfolio total
    somebody just asked for.

    Returns None when no source answers — the caller must then say "fee unknown"
    rather than show a made-up dollar figure next to a real transfer.
    """
    symbol = (symbol or "").upper()
    if not symbol:
        return None
    ttl = _PRICE_TTL if max_age is None else max(0.0, float(max_age))
    hit = _PRICE_CACHE.get(symbol)
    if hit and time.time() - hit[0] <= ttl:
        return hit[1]

    def _coinbase():
        res = _http_json("https://api.coinbase.com/v2/prices/%s-USD/spot" % symbol,
                         timeout=_READ_TIMEOUT)
        return float(((res or {}).get("data") or {})["amount"])

    def _coingecko():
        cid = _COINGECKO_IDS.get(symbol)
        if not cid:
            raise ValueError("no coingecko id")
        res = _http_json(
            "https://api.coingecko.com/api/v3/simple/price?ids=%s&vs_currencies=usd"
            % cid, timeout=_READ_TIMEOUT)
        return float((res or {})[cid]["usd"])

    def _binance():
        res = _http_json(
            "https://api.binance.com/api/v3/ticker/price?symbol=%sUSDT" % symbol,
            timeout=_READ_TIMEOUT)
        return float((res or {})["price"])

    for source in (_coinbase, _coingecko, _binance):
        try:
            price = source()
            if price > 0:
                _PRICE_CACHE[symbol] = (time.time(), price)
                return price
        except Exception:
            continue
    return None


def usd_prices(symbols, max_age=None):
    """{symbol: usd_price_or_None} for many coins at once.

    Fanned out in parallel because a portfolio screen needs eight or nine of
    these and three price sources each — done one after another that is a
    visibly slow screen. Measured at ~0.2s for five coins, which is why the
    portfolio screen can afford `max_age=0` on every open.
    """
    wanted = sorted({(s or "").upper() for s in symbols if s})
    futures = {s: _pool().submit(usd_price, s, max_age) for s in wanted}
    out = {}
    for symbol, fut in futures.items():
        try:
            out[symbol] = fut.result()
        except Exception:
            out[symbol] = None
    return out


def cached_usd_prices(symbols):
    """Return the last successful quotes without doing any network I/O.

    Wallet navigation calls this before it starts a live refresh in a worker.
    A stale quote is useful for that first paint; blocking Telegram's polling
    loop on a price provider is not. Missing symbols deliberately return None
    so the screen can say it is still loading instead of inventing a price.
    """
    wanted = sorted({(s or "").upper() for s in symbols if s})
    return {
        symbol: (_PRICE_CACHE[symbol][1]
                 if symbol in _PRICE_CACHE else None)
        for symbol in wanted
    }


# Toman per 1 USDT. The dollar figure people in Iran actually transact at is
# the exchange rate, not the official one, so it is read from a live Iranian
# order book rather than any FX feed.
_TOMAN_TTL = 300
_TOMAN_CACHE = {}

# OMPFinex market 9 is USDT/IRR. Its single-market endpoint is ~1KB, where the
# full market list is ~185KB — worth pinning the id rather than scanning it.
_OMPFINEX_USDT_MARKET = 9


def usdt_toman_rate(max_age=None):
    """Live USDT price in TOMAN, or None if no Iranian source answers.

    Iranian exchanges quote in rial (IRR) or toman inconsistently — OMPFinex
    returns rial, Wallex returns toman — so each source is normalised here.
    Returns None rather than guessing: a wrong rate silently misstates the
    whole portfolio in the currency he actually spends. `max_age=0` forces a
    re-read; the toman rate is the one people notice being stale.
    """
    ttl = _TOMAN_TTL if max_age is None else max(0.0, float(max_age))
    hit = _TOMAN_CACHE.get("usdt")
    if hit and time.time() - hit[0] <= ttl:
        return hit[1]

    def _ompfinex():
        res = _http_json("https://api.ompfinex.com/v1/market/%d"
                         % _OMPFINEX_USDT_MARKET, timeout=_READ_TIMEOUT)
        rial = float(((res or {}).get("data") or {})["last_price"])
        return rial / 10.0                      # IRR -> toman

    def _wallex():
        res = _http_json("https://api.wallex.ir/v1/markets", timeout=_READ_TIMEOUT)
        stats = (((res or {}).get("result") or {}).get("symbols") or {})
        return float((stats["USDTTMN"].get("stats") or {})["lastPrice"])

    for source in (_ompfinex, _wallex):
        try:
            rate = source()
            # Sanity band: catches a rial/toman mix-up or a broken payload
            # turning into a rate that is out by a factor of ten.
            if 10_000 < rate < 10_000_000:
                _TOMAN_CACHE["usdt"] = (time.time(), rate, source.__name__)
                return rate
        except Exception:
            continue
    return None


def cached_usdt_toman_rate():
    """Last successful toman quote, without contacting an exchange."""
    hit = _TOMAN_CACHE.get("usdt")
    return hit[1] if hit else None


def price_cache_age(symbol):
    """Seconds since this coin's USD price was last read, or None if it has
    never been read successfully.

    A screen that paints from cache has to be able to tell "priced a moment
    ago" from "never priced" — the first can be shown as-is, the second has to
    trigger a live read before the line means anything.
    """
    hit = _PRICE_CACHE.get((symbol or "").upper())
    return (time.time() - hit[0]) if hit else None


def toman_cache_age():
    """Seconds since the USDT/toman rate was last read, or None if never."""
    hit = _TOMAN_CACHE.get("usdt")
    return (time.time() - hit[0]) if hit else None


def usdt_rial_rate(max_age=None):
    """{'rial', 'source', 'age_seconds'} for 1 USDT, or None if nobody answers.

    Same order book as usdt_toman_rate(), one unit up and with its provenance
    attached — the assistant quotes rial, and a rate it cannot name the source
    or the age of is a rate it should not be quoting.
    """
    rate = usdt_toman_rate(max_age=max_age)
    if rate is None:
        return None
    hit = _TOMAN_CACHE.get("usdt") or ()
    return {"rial": rate * 10.0,
            "toman": rate,
            "source": (hit[2] if len(hit) > 2 else "").lstrip("_") or "unknown",
            "age_seconds": round(max(0.0, time.time() - hit[0]), 1) if hit else None}


_TRON_PARAM_CACHE = {}


def _tron_chain_params(chain_key):
    """Live Tron pricing constants: sun per unit of energy and per byte of
    bandwidth. Cached for an hour; falls back to the values in force on
    2026-08-04 if the node cannot be reached."""
    hit = _TRON_PARAM_CACHE.get(chain_key)
    if hit and time.time() - hit[0] <= 3600:
        return hit[1]
    params = {"energy_fee": 100, "bandwidth_fee": 1000}
    try:
        res = _tron_post(chain_key, "/wallet/getchainparameters", None)
        for item in ((res or {}).get("chainParameter") or []):
            if item.get("key") == "getEnergyFee":
                params["energy_fee"] = int(item.get("value") or 100)
            elif item.get("key") == "getTransactionFee":
                params["bandwidth_fee"] = int(item.get("value") or 1000)
    except Exception:
        pass
    _TRON_PARAM_CACHE[chain_key] = (time.time(), params)
    return params


def _fee_level(usd, value_usd=None):
    if usd is None:
        return "unknown"
    if usd <= 0:
        return "free"
    if value_usd and value_usd > 0 and usd >= value_usd * _FEE_HIGH_SHARE:
        return "high"
    if usd >= _FEE_HIGH_USD:
        return "high"
    if usd < _FEE_LOW_USD:
        return "low"
    return "normal"


def fee_quote(chain_key, address=None, token_key=None, sweep=True,
              to_address=None, amount_raw=None):
    """What the network will charge to move this asset, right now.

    Returns {"raw", "symbol", "decimals", "amount", "usd", "value_usd",
             "level", "sponsored", "note"} where `raw` is denominated in the
    chain's NATIVE coin and `level` is one of
    free / low / normal / high / unknown.

    `sponsored` marks a fee this wallet will not actually pay from its own
    balance — Tron energy that is already staked or delegated, for instance.

    Never raises: a network that cannot be quoted reports level "unknown" so
    the confirm card can say so, instead of blocking the withdrawal.
    """
    ch = CHAINS.get(chain_key) or {}
    out = {"raw": 0, "symbol": ch.get("symbol", ""),
           "decimals": int(ch.get("decimals", 18) or 18),
           "amount": "0", "usd": None, "value_usd": None,
           "level": "unknown", "sponsored": False, "note": ""}
    fam = ch.get("family")
    try:
        if fam == "evm":
            _evm_fee(chain_key, address, token_key, sweep, to_address, out)
        elif fam == "tron":
            _tron_fee(chain_key, address, token_key, to_address, out)
        elif fam == "bitcoin":
            _btc_fee(chain_key, sweep, out)
        elif fam == "solana":
            _sol_fee(chain_key, token_key, to_address, out)
        elif fam == "ton":
            out["raw"] = to_base_units(_TON_JETTON_GAS if token_key else "0.006",
                                       out["decimals"])
        elif fam == "aptos":
            # The CEILING, which is what the sender must be able to cover; the
            # network refunds whatever the transaction does not burn. Quoting
            # the typical cost instead would understate what has to be on hand.
            out["raw"] = _aptos_fee_raw(chain_key)
        else:
            return out
    except Exception as e:
        out["note"] = str(e)[:200]
        return out

    out["amount"] = fmt_amount(out["raw"], out["decimals"])
    price = usd_price(out["symbol"])
    if price is not None:
        out["usd"] = float(from_base_units(out["raw"], out["decimals"])) * price
    # Value of what is being moved, so a $3 fee on a $5 transfer reads as
    # expensive even though $3 alone would not.
    if amount_raw:
        meta = asset_meta(chain_key, token_key) or {}
        moved_price = usd_price(meta.get("symbol") or out["symbol"])
        if moved_price is not None:
            out["value_usd"] = float(from_base_units(
                amount_raw, int(meta.get("decimals") or 0))) * moved_price
    out["level"] = _fee_level(out["usd"], out["value_usd"])
    return out


def _evm_fee(chain_key, address, token_key, sweep, to_address, out):
    price = _evm_effective_gas_price(chain_key)
    if token_key:
        meta = chain_token(chain_key, token_key)
        if not meta:
            raise ValueError("This token is not configured on this network")
        gas_limit = _EVM_TOKEN_GAS_QUOTE
        if address and to_address:
            data = (_SEL_TRANSFER + _addr_no0x_padded(to_address)
                    + format(1, "064x"))
            gas_limit = _evm_estimate_gas(chain_key, address, meta["address"],
                                          0, data)
    else:
        gas_limit = _EVM_NATIVE_GAS
    out["raw"] = gas_limit * price


def _tron_fee(chain_key, address, token_key, to_address, out):
    """Tron bills resources, not gas: a transfer burns TRX only for the energy
    and bandwidth the account does not already hold. A wallet with staked or
    delegated energy therefore pays literally nothing, which is the whole
    reason staking is worth doing."""
    params = _tron_chain_params(chain_key)
    res = (_tron_account_resources(chain_key, address)
           if address else {"energy": 0, "bandwidth": 0})
    need_energy = 0
    if token_key:
        meta = chain_token(chain_key, token_key)
        if not meta:
            raise ValueError("This token is not configured on this network")
        need_energy = (_tron_transfer_energy(chain_key, meta["address"],
                                             address, to_address)
                       if address and to_address else _TRON_NEW_HOLDER_ENERGY)
    energy_short = max(0, need_energy - int(res.get("energy") or 0))
    bandwidth_short = max(0, _TRON_TX_BANDWIDTH - int(res.get("bandwidth") or 0))
    out["raw"] = (energy_short * params["energy_fee"]
                  + bandwidth_short * params["bandwidth_fee"])
    out["energy_needed"] = need_energy
    out["energy_have"] = int(res.get("energy") or 0)
    out["sponsored"] = need_energy > 0 and energy_short == 0
    if out["sponsored"] and out["raw"] == 0:
        out["note"] = "covered by staked/delegated energy"


def _btc_fee(chain_key, sweep, out):
    # P2WPKH: ~68 vB per input, ~31 vB per output, ~11 vB overhead. A sweep is
    # one output, a partial send needs a change output too.
    vbytes = 11 + 68 + (31 if sweep else 62)
    out["raw"] = vbytes * _btc_feerate(chain_key)


def _sol_fee(chain_key, token_key, to_address, out):
    fee = 5_000                       # one signature
    if token_key and to_address:
        # Creating the destination's token account is rent, not fee, but it is
        # money that leaves the wallet — quote it or the number is a fiction.
        try:
            meta = chain_token(chain_key, token_key)
            res = _sol_rpc(chain_key, "getTokenAccountsByOwner",
                           [to_address, {"mint": meta["address"]},
                            {"encoding": "jsonParsed"}], _READ_TIMEOUT)
            if not (res.get("value") or []):
                fee += 2_039_280
        except Exception:
            pass
    out["raw"] = fee


# ---------------------------------------------------------------------------
# Refuelling (EVM / TON) — send the exact fee, then take the change back
# ---------------------------------------------------------------------------

def _evm_fund(chain_key, tank_secret, to, value_raw):
    """Native transfer of exactly `value_raw` from the tank."""
    from eth_account import Account
    ch = CHAINS[chain_key]
    acct = Account.from_key(tank_secret)
    frm = acct.address
    with _tank_lock(chain_key, frm):
        price = _evm_effective_gas_price(chain_key)
        bal = _hex_to_int(_evm_rpc_call(chain_key, "eth_getBalance",
                                        [frm, "latest"]))
        cost = value_raw + _EVM_NATIVE_GAS * price
        if bal < cost:
            raise ValueError(
                "The %s gas tank is empty: it holds %s but this refuel needs %s."
                % (ch["name"], fmt_amount(bal, ch["decimals"], ch["symbol"]),
                   fmt_amount(cost, ch["decimals"], ch["symbol"])))
        nonce = _hex_to_int(_evm_rpc_call(chain_key, "eth_getTransactionCount",
                                          [frm, "pending"]))
        tx = {"to": _evm_checksum(to), "value": value_raw, "data": "0x",
              "nonce": nonce, "gas": _EVM_NATIVE_GAS, "gasPrice": price,
              "chainId": ch["chain_id"]}
        signed = Account.sign_transaction(tx, tank_secret)
        raw = (signed.raw_transaction if hasattr(signed, "raw_transaction")
               else signed.rawTransaction)
        h = signed.hash.hex()
        return _evm_broadcast(chain_key, "0x" + raw.hex(),
                              h if h.startswith("0x") else "0x" + h)


def _evm_wait_funded(chain_key, address, min_raw, timeout=180):
    """Block until the refuel is visible on-chain. Signing the token transfer
    before the funding transaction lands would just burn the tank's gas on a
    transaction the network rejects for insufficient funds."""
    deadline = time.time() + timeout
    delay = 2.0
    while time.time() < deadline:
        try:
            bal = _hex_to_int(_evm_rpc_call(chain_key, "eth_getBalance",
                                            [address, "latest"]))
            if bal >= min_raw:
                return bal
        except Exception:
            pass
        time.sleep(delay)
        delay = min(6.0, delay * 1.3)
    raise RuntimeError("The gas refuel did not confirm in time; nothing was sent.")


def _ton_wait_funded(chain_key, address, min_raw, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if _ton_native_raw(chain_key, address) >= min_raw:
                return True
        except Exception:
            pass
        time.sleep(3.0)
    raise RuntimeError("The gas refuel did not confirm in time; nothing was sent.")


def _refuel(chain_key, tank_secret, address, deficit_raw, target_raw):
    """Top `address` up to `target_raw` and wait for it to land."""
    fam = CHAINS[chain_key]["family"]
    if fam == "evm":
        txid = _evm_fund(chain_key, tank_secret, address, deficit_raw)
        _evm_wait_funded(chain_key, address, target_raw)
        return txid
    if fam == "ton":
        ch = CHAINS[chain_key]
        tank_addr = address_of(chain_key, tank_secret)
        with _tank_lock(chain_key, tank_addr):
            res = _ton_send(chain_key, tank_secret, address, None,
                            fmt_amount(deficit_raw, ch["decimals"]), False, None)
        _ton_wait_funded(chain_key, address, target_raw)
        return res["txid"]
    if fam == "aptos":
        ch = CHAINS[chain_key]
        tank_addr = address_of(chain_key, tank_secret)
        with _tank_lock(chain_key, tank_addr):
            res = _aptos_send(chain_key, tank_secret, address, None,
                              fmt_amount(deficit_raw, ch["decimals"]), False)
        _aptos_wait_funded(chain_key, address, target_raw)
        return res["txid"]
    raise ValueError("%s wallets are not refuelled" % chain_key)


# ---------------------------------------------------------------------------
# Choosing WHO pays the fee — without anyone having been appointed
# ---------------------------------------------------------------------------
# Marking one wallet per family as "the gas tank" was a manual step that could
# only ever be right for one network at a time: the same EVM key holds BNB on
# BSC and nothing at all on Avalanche, so an Avalanche withdrawal asked a tank
# that was, on that chain, empty — while another wallet sat there holding
# 2.4 AVAX. Fee-paying is now a question about the CHAIN, answered from what
# the wallets actually hold, and nobody has to appoint anything.

# Errors that mean "this particular wallet cannot pay", as opposed to "this
# transfer is wrong". Only the first kind is worth trying the next wallet for.
_DONOR_BROKE_MARKERS = (
    "gas tank is empty", "insufficient funds", "insufficient balance",
    "insufficient lamports", "for network fees", "attempt to debit an account",
)


def _donor_is_broke(exc):
    low = str(exc or "").lower()
    return any(m in low for m in _DONOR_BROKE_MARKERS)


def native_balance_raw(chain_key, address):
    """The chain's own coin held by `address`, in base units.

    Raises when the network cannot be read — a failed read is not a zero
    balance, and a caller shopping for a wallet to pay a fee must not be told
    that a funded wallet is empty (nor pick one that only LOOKS funded).
    """
    fam = (CHAINS.get(chain_key) or {}).get("family")
    if fam == "evm":
        return _hex_to_int(_evm_rpc_call(chain_key, "eth_getBalance",
                                         [address, "latest"]))
    if fam == "ton":
        return _ton_native_raw(chain_key, address)
    if fam == "aptos":
        return _aptos_native_raw(chain_key, address)
    if fam == "solana":
        return int(_sol_rpc(chain_key, "getBalance", [address],
                            _READ_TIMEOUT)["value"])
    if fam == "tron":
        return to_base_units(_tron_client(chain_key).get_account_balance(address),
                             CHAINS[chain_key]["decimals"])
    raise ValueError("%s has no lendable native balance" % chain_key)


def gas_donor_pick(chain_key, candidates, need_raw, exclude_address=None):
    """Which of these wallets will actually pay, asked of the NETWORK.

    `candidates` is [{"secret", "address"}, …] in preference order — every
    wallet we hold a key for that might have this chain's coin. The first one
    the chain confirms holds `need_raw` (plus its own send fee) wins; a wallet
    whose balance cannot be read is skipped rather than trusted.

    Returns the winning candidate dict, or None when nobody on the list can
    cover it — which is a real answer, not a failure: the caller then attempts
    the withdrawal unfunded and reports the honest shortfall.
    """
    if need_raw <= 0:
        return None
    skip = (exclude_address or "").strip().lower()
    # The donor pays its own transfer fee on top of what it lends.
    try:
        overhead = _EVM_NATIVE_GAS * _evm_effective_gas_price(chain_key) \
            if (CHAINS.get(chain_key) or {}).get("family") == "evm" else 0
    except Exception:
        overhead = 0
    for cand in candidates or []:
        addr = str((cand or {}).get("address") or "").strip()
        if not addr or not cand.get("secret") or addr.lower() == skip:
            continue
        try:
            if native_balance_raw(chain_key, addr) >= need_raw + overhead:
                return cand
        except Exception:
            continue          # unreadable — never assumed rich, never assumed poor
    return None


def _return_dust(chain_key, secret, tank_address):
    """Send whatever native coin the wallet still holds back to the tank, so a
    fully-withdrawn wallet is left holding exactly nothing. Returns a txid, or
    None when there was nothing worth moving. Never raises: the withdrawal it
    follows has already succeeded and must not be reported as failed."""
    try:
        fam = CHAINS[chain_key]["family"]
        if fam == "evm":
            from eth_account import Account
            ch = CHAINS[chain_key]
            acct = Account.from_key(secret)
            frm = acct.address
            price = _evm_effective_gas_price(chain_key)
            bal = _hex_to_int(_evm_rpc_call(chain_key, "eth_getBalance",
                                            [frm, "latest"]))
            value = bal - _EVM_NATIVE_GAS * price
            if value <= 0:
                return None
            nonce = _hex_to_int(_evm_rpc_call(chain_key, "eth_getTransactionCount",
                                              [frm, "pending"]))
            tx = {"to": _evm_checksum(tank_address), "value": value,
                  "data": "0x", "nonce": nonce, "gas": _EVM_NATIVE_GAS,
                  "gasPrice": price, "chainId": ch["chain_id"]}
            signed = Account.sign_transaction(tx, secret)
            raw = (signed.raw_transaction if hasattr(signed, "raw_transaction")
                   else signed.rawTransaction)
            h = signed.hash.hex()
            return _evm_broadcast(chain_key, "0x" + raw.hex(),
                                  h if h.startswith("0x") else "0x" + h)
        if fam == "ton":
            # send_mode 128 hands the node the entire remaining balance and
            # lets it subtract the real fee — the exact-zero sweep.
            return _ton_send(chain_key, secret, tank_address, None, None,
                             True, None)["txid"]
        if fam == "tron":
            return _tron_send(chain_key, secret, tank_address, None, None,
                              True)["txid"]
        if fam == "aptos":
            # sweep=True already subtracts the fee reserve, so this is the
            # exact-zero sweep on Aptos too.
            return _aptos_send(chain_key, secret, tank_address, None, None,
                               True)["txid"]
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# Tron resource delegation — lend energy instead of sending TRX
# ---------------------------------------------------------------------------

def _tron_delegate(chain_key, tank_secret, receiver, energy, bandwidth=0):
    """Delegate staked ENERGY (and bandwidth if asked) from the tank to
    `receiver`. Returns the delegation record needed to undo it, or None when
    the tank has nothing staked to lend."""
    from tronpy.keys import PrivateKey
    client = _tron_client(chain_key)
    pk = PrivateKey(bytes.fromhex(tank_secret))
    owner = pk.public_key.to_base58check_address()
    res = _tron_account_resources(chain_key, owner)
    if energy > 0:
        if res["energy_per_trx"] <= 0 or res["energy"] < energy:
            return None      # tank has not staked (enough) — caller falls back
        # Stake weight that produces this much energy, +10% for rate drift.
        trx = energy / res["energy_per_trx"] * 1.1
        sun = max(1_000_000, int(trx * 1_000_000))
    else:
        sun = 0
    done = []
    try:
        if sun:
            txn = (client.trx.delegate_resource(owner, receiver, sun,
                                                resource="ENERGY", lock=False)
                   .build().sign(pk))
            txn.broadcast()
            done.append(("ENERGY", sun))
        if bandwidth > 0:
            # Bandwidth is far cheaper per unit; 1 TRX of weight covers a
            # transaction many times over.
            bw_sun = 1_000_000
            txn = (client.trx.delegate_resource(owner, receiver, bw_sun,
                                                resource="BANDWIDTH", lock=False)
                   .build().sign(pk))
            txn.broadcast()
            done.append(("BANDWIDTH", bw_sun))
    except Exception:
        if not done:
            return None
    if not done:
        return None
    # Delegation is asynchronous only in the sense of block inclusion; wait for
    # the receiver to actually show the resource before spending it.
    deadline = time.time() + 60
    while time.time() < deadline:
        got = _tron_account_resources(chain_key, receiver)
        if got["energy"] >= energy:
            break
        time.sleep(3.0)
    return {"owner": owner, "receiver": receiver, "parts": done}


def _tron_undelegate(chain_key, tank_secret, record):
    """Take the lent resources back. Best-effort: the withdrawal already
    happened, and an un-reclaimed delegation costs the tank nothing but
    availability (it can always be reclaimed later by hand)."""
    if not record:
        return
    from tronpy.keys import PrivateKey
    try:
        client = _tron_client(chain_key)
        pk = PrivateKey(bytes.fromhex(tank_secret))
        for resource, sun in record["parts"]:
            try:
                txn = (client.trx.undelegate_resource(
                    record["owner"], record["receiver"], sun, resource=resource)
                    .build().sign(pk))
                txn.broadcast()
            except Exception:
                continue
    except Exception:
        return


# ---------------------------------------------------------------------------
# The one entry point the bot calls
# ---------------------------------------------------------------------------

def smart_withdraw(chain_key, secret_plain, to_address, token_key=None,
                   amount=None, sweep=False, memo=None, address=None,
                   tank_secret=None, tank_address=None, on_step=None,
                   tank_candidates=None):
    """Move funds out, paying the fee the cheapest way this chain allows.

    Falls back to a plain send() whenever no wallet on this chain can lend a
    fee, or the wallet can already afford its own, so nothing here is on the
    critical path of a wallet that is already funded.

    `tank_candidates` is every wallet that MIGHT be able to pay, in preference
    order: [{"secret", "address"}, …]. Whichever one the chain confirms is
    actually funded gets used, and if it fails for lack of money the next is
    tried. Nobody has to have been appointed the gas tank — `tank_secret` /
    `tank_address` remain as a one-wallet shorthand for the same thing.

    on_step(stage, detail) is called with "refuel"/"delegate"/"send"/"dust" so
    the caller can narrate a live progress message.

    Returns the send() result plus a "gas" block describing what was done,
    including "source_address": the wallet that ended up paying.
    """
    ch = CHAINS.get(chain_key)
    if not ch:
        raise ValueError("unknown chain")
    address = address or address_of(chain_key, secret_plain)
    strategy = gas_strategy(chain_key)
    gas = {"strategy": strategy, "refuel_txid": None, "dust_txid": None,
           "delegated": False, "sponsored": False, "source_address": None}

    donors = [d for d in (tank_candidates or [])
              if d and d.get("secret") and d.get("address")]
    if tank_secret and not donors:
        donors = [{"secret": tank_secret,
                   "address": tank_address or address_of(chain_key, tank_secret)}]
    # A wallet is never its own fee source: it would be signing twice on Solana
    # and returning its own change to itself everywhere else.
    donors = [d for d in donors
              if str(d["address"]).strip().lower() != str(address).strip().lower()]

    def step(stage, detail=""):
        if on_step:
            try:
                on_step(stage, detail)
            except Exception:
                pass

    # --- Solana: nothing to move, the tank simply co-signs -------------------
    if strategy == "fee_payer" and donors:
        for cand in donors:
            try:
                step("send")
                res = send(chain_key, secret_plain, to_address,
                           token_key=token_key, amount=amount, sweep=sweep,
                           memo=memo, fee_payer_secret=cand["secret"],
                           drain_to=(cand["address"]
                                     if (sweep and token_key) else None))
                gas["sponsored"] = True
                gas["source_address"] = cand["address"]
                res["gas"] = gas
                return res
            except Exception as exc:
                # Only a broke co-signer is worth replacing. Anything else is a
                # problem with the transfer itself and must be reported, not
                # retried against every key we own.
                if not _donor_is_broke(exc):
                    raise
        # Nobody could co-sign — fall through and let the wallet try alone, so
        # the failure the admin sees is about HIS wallet, not about ours.

    # --- Tron: lend energy for the duration of the send ----------------------
    delegation = None
    lender = None                 # the wallet that ended up paying, if any
    if strategy == "delegate" and token_key and donors:
        quote = gas_quote(chain_key, address, token_key, sweep=sweep,
                          to_address=to_address)
        if not quote.get("ready"):
            step("delegate")
            energy = int(quote.get("energy_needed") or _TRON_NEW_HOLDER_ENERGY)
            bandwidth = (0 if quote.get("bandwidth_have", 0) >= _TRON_TX_BANDWIDTH
                         else _TRON_TX_BANDWIDTH)
            # Staked energy is free, so every wallet gets asked for it before
            # anybody is asked for actual TRX.
            for cand in donors:
                delegation = _tron_delegate(chain_key, cand["secret"], address,
                                            energy, bandwidth=bandwidth)
                if delegation:
                    lender = cand
                    gas["delegated"] = True
                    break
            if not delegation:
                # Nothing staked anywhere — fall back to lending actual TRX,
                # which the dust return at the end takes back again.
                need = to_base_units("6", ch["decimals"])
                have = 0
                try:
                    have = to_base_units(
                        _tron_client(chain_key).get_account_balance(address),
                        ch["decimals"])
                except Exception:
                    pass
                if have < need:
                    cand = gas_donor_pick(chain_key, donors, need - have,
                                          exclude_address=address)
                    if cand:
                        lender = cand
                        step("refuel")
                        with _tank_lock(chain_key, cand["address"]):
                            r = _tron_send(chain_key, cand["secret"], address,
                                           None,
                                           fmt_amount(need - have, ch["decimals"]),
                                           False)
                        gas["refuel_txid"] = r["txid"]
                        deadline = time.time() + 120
                        while time.time() < deadline:
                            try:
                                if to_base_units(
                                        _tron_client(chain_key).get_account_balance(address),
                                        ch["decimals"]) >= need:
                                    break
                            except Exception:
                                pass
                            time.sleep(3.0)

    # --- EVM / TON: send the fee across, with room for it to move -----------
    if strategy == "refuel" and donors:
        quote = gas_quote(chain_key, address, token_key, sweep=sweep,
                          to_address=to_address)
        needed = int(quote.get("needed_raw") or 0)
        have = int(quote.get("have_raw") or 0)
        # Top up to a MULTIPLE of the quote rather than to the quote itself.
        # The trigger is the multiple too: an address sitting on exactly the
        # quoted fee is not funded, it is one gas-price tick from stranded, and
        # that near-miss is invisible on the card that says «آماده».
        target = needed * _GAS_REFUEL_MULTIPLIER
        if needed > 0 and target > have:
            deficit = target - have
            # Ask the chain who can actually afford this, rather than trusting
            # an appointment made when a different network was in mind. Failing
            # that, still TRY the preferred wallet: an unreadable balance is not
            # proof of an empty one, and its own error is the honest report.
            cand = gas_donor_pick(chain_key, donors, deficit,
                                  exclude_address=address) or donors[0]
            step("refuel", fmt_amount(deficit, quote["decimals"],
                                      quote["symbol"]))
            last = None
            for pick in [cand] + [d for d in donors if d is not cand]:
                try:
                    gas["refuel_txid"] = _refuel(chain_key, pick["secret"],
                                                 address, deficit, target)
                    lender = pick
                    break
                except Exception as exc:
                    if not _donor_is_broke(exc):
                        raise
                    last = exc
            if not gas["refuel_txid"] and last is not None:
                raise last

    gas["source_address"] = (lender or {}).get("address")
    # Change goes back to whoever actually lent it. When nothing was lent, a
    # SWEEP still wants the wallet left at a true zero, so the leftover follows
    # the same preference order the fee would have come from.
    tank_address = ((lender or {}).get("address")
                    or (donors[0]["address"] if donors else None))

    try:
        step("send")
        res = send(chain_key, secret_plain, to_address, token_key=token_key,
                   amount=amount, sweep=sweep, memo=memo)
    finally:
        if delegation and lender:
            _tron_undelegate(chain_key, lender["secret"], delegation)

    # --- give the tank its change back --------------------------------------
    # Any native coin left in a TOKEN wallet after a token transfer is fee
    # money, and if we just refuelled it, it is the tank's fee money — so it
    # goes home whether or not this was a full sweep. Before, only a sweep
    # returned it, which meant every partial withdrawal quietly left a float
    # behind (and every Tron fallback left the 6 TRX it had lent).
    #
    # A native withdrawal is never touched: there the coin being moved and the
    # coin paying the fee are the same thing, and sweeping the remainder to the
    # tank would take money he asked to keep.
    if tank_address and token_key and (sweep or gas.get("refuel_txid")):
        step("dust")
        gas["dust_txid"] = _return_dust(chain_key, secret_plain, tank_address)
        if gas["dust_txid"]:
            gas["dust_address"] = tank_address
    res["gas"] = gas
    return res
