"""The half of «خرید عیار پرو» that needs keys: runs ONLY beside the bot.

`ayar_billing` records requests; this worker fulfils them, because it is the
only process with a wallet key store, a Secure Vault, the model router and a
Telegram token:

  • an invoice waiting for an address gets a brand-new wallet from the bot,
    filed in the «پرداخت‌های عیار» group, and a price frozen for 30 minutes;
  • every watched address is read at the chain tip and at ONE confirmation
    (Mohsen: «یک تایید بلاکچین برای همهٔ ارزها کافی است») and the two
    readings go to `crypto_observe`, which does all the arithmetic;
  • a receipt photo is READ by the model (never judged by it — the rules in
    `ayar_billing.judge_receipt` decide);
  • everything Mohsen must hear about is sent to him in the bot, with buttons.

Nothing here ever sends crypto anywhere. Money only arrives.
"""
import base64
import html
import io
import json
import os
import re
import threading
import time
import traceback

import ayar_billing as billing

#: The bot's wallet group every invoice address is filed under.
WALLET_GROUP = "پرداخت‌های عیار"
#: The AI route Mohsen orders in «بررسی هوش مصنوعی».
AI_PURPOSE = "ayar_receipt"

TICK = 5.0
SCAN_OPEN = 12
SCAN_CONFIRMING = 20
SCAN_RECENT = 120
SCAN_LATE = 600
#: One block-confirmation is enough, for every asset (Mohsen, 2026-09-13).
#: BSC, Tron and TON balances as their APIs report them are already inside a
#: block, so the tip IS the first confirmation there; Litecoin's tip includes
#: the mempool, so it is counted from confirmed transactions; Solana is read at
#: `confirmed` (voted on) instead of the RPC default `finalized` (~32 blocks).
LTC_CONFIRMATIONS = 1
SOL_COMMITMENT = "confirmed"

_STATE = {"thread": None, "receipts": None, "tb": None, "stable": {}, "last_hk": 0.0,
          "last_error": ""}
RECEIPT_WAKE = threading.Event()
_LOCK = threading.Lock()
RLM = "‏"


def _rtl(text):
    return "\n".join(RLM + line if line else line for line in str(text).split("\n"))


def _e(value):
    return html.escape(str(value if value is not None else ""), quote=False)


def _cw():
    return _STATE["tb"]._cw()


def _log(msg):
    tb = _STATE["tb"]
    try:
        tb.log_event("admin", "ayar billing: %s" % msg)
    except Exception:
        print("ayar billing:", msg, flush=True)


# ── lifecycle ───────────────────────────────────────────────────────────────


def start(tb):
    """Called once from `telegram_bot.start`. Never raises into the bot."""
    with _LOCK:
        _STATE["tb"] = tb
        if _STATE["thread"] and _STATE["thread"].is_alive():
            return False
        thread = threading.Thread(target=_loop, name="ayar-billing", daemon=True)
        _STATE["thread"] = thread
        thread.start()
        # A model call can take a minute; it must never hold up the chain
        # scans of an invoice whose thirty minutes are running.
        readers = threading.Thread(target=_receipt_loop, name="ayar-billing-receipts",
                                   daemon=True)
        _STATE["receipts"] = readers
        readers.start()
    return True


def _receipt_loop():
    time.sleep(4)
    while True:
        try:
            read_receipts()
        except Exception as exc:
            _log("receipt loop failed: %s" % str(exc)[:300])
        RECEIPT_WAKE.wait(TICK)
        RECEIPT_WAKE.clear()


def read_receipts(now=None):
    now = now or time.time()
    for r in billing.db().execute(
            "SELECT * FROM bl_receipt WHERE status='pending_ai' AND ai_next_ts <= ? "
            "ORDER BY id LIMIT 3", (now,)).fetchall():
        _read_receipt(r)


def _loop():
    time.sleep(3)
    while True:
        try:
            tick()
        except Exception as exc:
            _STATE["last_error"] = "%s: %s" % (type(exc).__name__, exc)
            _log("tick failed: %s" % _STATE["last_error"][:300])
        billing.WAKE.wait(TICK)
        billing.WAKE.clear()


def tick(now=None):
    now = now or time.time()
    billing.worker_beat(_STATE["last_error"][:100])
    for inv in billing.db().execute(
            "SELECT * FROM bl_invoice WHERE status='creating' ORDER BY id").fetchall():
        _mint(inv)
    for inv in billing.db().execute(
            "SELECT * FROM bl_invoice WHERE method='crypto' AND address<>'' "
            "AND watch_until_ts > ? AND next_scan_ts <= ? ORDER BY next_scan_ts LIMIT 20",
            (now, now)).fetchall():
        _scan(inv, now)
    if _STATE.get("receipts") is None:
        # Driven by hand (tests, a one-off): no separate reader thread exists.
        read_receipts(now)
    else:
        RECEIPT_WAKE.set()
    _deliver_events()
    if now - _STATE["last_hk"] > 60:
        _STATE["last_hk"] = now
        billing.sweep()
        _retire_watched_wallets(now)
        if len(_STATE["stable"]) > 5000:
            _STATE["stable"].clear()


# ── minting an address ──────────────────────────────────────────────────────


def _mint(inv):
    tb = _STATE["tb"]
    asset = billing.ASSET.get(inv["asset"])
    if not asset:
        billing.fail_invoice(inv["id"], "unknown asset")
        return
    if not billing.claim_invoice(inv["id"]):
        return
    try:
        cw = _cw()
        rate = cw.usdt_toman_rate(max_age=60)
        if not rate or not (10_000 < rate < 10_000_000):
            raise RuntimeError("no usable USDT/toman rate")
        price = 1.0
        if not asset["stable"]:
            price = cw.usd_price(asset["symbol"], max_age=60)
            if not price or price <= 0:
                raise RuntimeError("no USD price for %s" % asset["symbol"])
        user = billing.gold_shop.user_row(inv["user_id"])
        who = (user["display"] or user["username"]) if user else "#%s" % inv["user_id"]
        wallet = cw.create_wallet(asset["wallet_chain"])
        try:
            wallet_id = tb._wallet_insert_created(
                asset["wallet_chain"], wallet,
                label=("عیار #%d · %s" % (inv["id"], who))[:80],
                group_name=WALLET_GROUP,
                tags=["ayar", "invoice-%d" % inv["id"], asset["key"]],
                note="فاکتور خرید عیار پرو #%d — پلن %s — %s"
                     % (inv["id"], billing.PLAN_FA.get(inv["plan"], ""), asset["network"]))
        finally:
            wallet.pop("secret_plain", None)
        billing.quote_invoice(inv["id"], wallet["address"], wallet_id, rate, price)
    except Exception as exc:
        billing.fail_invoice(inv["id"], "%s: %s" % (type(exc).__name__, str(exc)[:200]))
        _log("invoice %s could not get an address: %s" % (inv["id"], exc))


# ── reading an address ──────────────────────────────────────────────────────


def _meta(aid):
    chain, _, token = aid.partition(":")
    m = _cw().asset_meta(chain, None if token in ("", "native") else token)
    return {"symbol": m.get("symbol", ""), "decimals": int(m.get("decimals", 0))} if m else None


def _ltc_depth(address):
    cw = _cw()
    tip = int(cw._btc_get("/blocks/tip/height", "litecoin").strip())
    funded = 0
    spent = 0
    for tx in cw._btc_get_json("/address/%s/txs" % address, "litecoin"):
        status = tx.get("status") or {}
        if not status.get("confirmed"):
            continue
        if tip - int(status.get("block_height") or tip) + 1 < LTC_CONFIRMATIONS:
            continue
        for vout in tx.get("vout") or []:
            if vout.get("scriptpubkey_address") == address:
                funded += int(vout.get("value") or 0)
        for vin in tx.get("vin") or []:
            prev = vin.get("prevout") or {}
            if prev.get("scriptpubkey_address") == address:
                spent += int(prev.get("value") or 0)
    return {"litecoin:native": max(0, funded - spent)}


def _sol_depth(address):
    cw = _cw()
    res = cw._sol_rpc("solana", "getBalance", [address, {"commitment": SOL_COMMITMENT}])
    raw = int((res or {}).get("value", 0)) if isinstance(res, dict) else int(res or 0)
    out = {"solana:native": raw}
    for key, meta in (cw.CHAINS["solana"].get("tokens") or {}).items():
        res = cw._sol_rpc("solana", "getTokenAccountsByOwner",
                          [address, {"mint": meta["address"]},
                           {"encoding": "jsonParsed", "commitment": SOL_COMMITMENT}])
        total = 0
        for acc in (res or {}).get("value") or []:
            total += int(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
        out["solana:%s" % key] = total
    return out


def read_address(inv, now=None):
    """(latest, confirmed, meta) for one invoice address. Raises when unreadable.

    A failed read is never a zero: an exception here skips this scan, and the
    invoice is simply read again on the next one."""
    now = now or time.time()
    cw = _cw()
    asset = billing.ASSET[inv["asset"]]
    address = inv["address"]
    scan = cw.get_balances_detailed(asset["wallet_chain"], address)
    if scan.get("failed") and asset["chain"] in scan["failed"]:
        raise RuntimeError("%s unreadable" % asset["chain"])
    latest = {}
    for item in scan.get("items") or []:
        latest["%s:%s" % (item.get("chain"), item.get("key") or "native")] = int(item.get("raw") or 0)
    meta = {}
    for aid in list(latest) + billing._primary_ids(asset):
        m = _meta(aid)
        if m:
            meta[aid] = m
    confirmed = {}
    chain = asset["chain"]
    if chain == "litecoin":
        confirmed.update(_ltc_depth(address))
    elif chain == "solana":
        voted = _sol_depth(address)
        # The wallet's own tip read uses the RPC default (`finalized`), which
        # would hold a `confirmed` balance back; the voted reading is the tip.
        for aid, raw in voted.items():
            latest[aid] = max(int(latest.get(aid, 0)), int(raw))
        confirmed.update(voted)
    else:
        # bsc («latest» block), tron, ton: already one confirmation deep.
        confirmed.update(latest)
    # Nothing counts as confirmed that the tip does not also show.
    for aid in list(confirmed):
        confirmed[aid] = min(int(confirmed[aid]), int(latest.get(aid, 0)))
    return latest, confirmed, meta


def _scan(inv, now):
    status = inv["status"]
    if status == "open":
        gap = SCAN_OPEN
    elif status == "confirming":
        gap = SCAN_CONFIRMING
    elif inv["closed_at"] and now - _closed_ts(inv) < 3600:
        gap = SCAN_RECENT
    else:
        gap = SCAN_LATE
    try:
        latest, confirmed, meta = read_address(inv, now)
        cw = _cw()
        symbols = sorted({m["symbol"] for m in meta.values()
                          if m["symbol"] not in billing.STABLE_SYMBOLS})
        prices = cw.usd_prices(symbols) if symbols else {}
        rate = cw.usdt_toman_rate()
        billing.crypto_observe(inv["id"], latest, confirmed, meta, prices, rate, now)
    except Exception as exc:
        gap = min(gap * 2, 300)
        _log("scan of invoice %s failed: %s" % (inv["id"], str(exc)[:200]))
    with billing._tx() as c:
        c.execute("UPDATE bl_invoice SET next_scan_ts=? WHERE id=?", (now + gap, inv["id"]))


def _closed_ts(inv):
    try:
        from datetime import datetime
        return datetime.fromisoformat(inv["closed_at"]).timestamp()
    except Exception:
        return 0


def _retire_watched_wallets(now):
    """Q7: a week after its invoice, an address nobody paid stops being watched."""
    tb = _STATE["tb"]
    rows = billing.db().execute(
        "SELECT id, wallet_id FROM bl_invoice WHERE method='crypto' AND wallet_id IS NOT NULL "
        "AND watch_until_ts < ? AND note NOT LIKE '%[retired]%'", (now,)).fetchall()
    for inv in rows:
        try:
            conn = tb.db()
            try:
                row = conn.execute("SELECT known_json FROM tg_wallets WHERE id=?",
                                   (inv["wallet_id"],)).fetchone()
                funded = False
                if row:
                    known = json.loads(row["known_json"] or "{}")
                    funded = any(int(v or 0) > 0 for v in known.values())
                if row and not funded:
                    conn.execute("UPDATE tg_wallets SET monitor_enabled=0 WHERE id=?",
                                 (inv["wallet_id"],))
                    conn.commit()
            finally:
                conn.close()
            with billing._tx() as c:
                c.execute("UPDATE bl_invoice SET note=note || ' [retired]' WHERE id=?",
                          (inv["id"],))
        except Exception as exc:
            _log("retire wallet %s: %s" % (inv["wallet_id"], exc))


# ── reading a receipt ───────────────────────────────────────────────────────

_RECEIPT_PROMPT = (
    "You are the reading desk of a small Iranian software company that sells "
    "monthly/yearly subscriptions. A customer paid by card-to-card or by IBAN "
    "(شبا) and uploaded a photo or screenshot of the bank's receipt. You READ "
    "it — you do not decide anything, and you have not been told the amount, "
    "card, IBAN or date to expect, so never guess or «correct» one. Fixed rules "
    "decide from what you report; your job is to report it EXACTLY.\n\n"

    "## Iranian transfers you will see\n"
    "- کارت به کارت (Shetab): instant. A result screen says «موفق»، «انتقال "
    "با موفقیت انجام شد»، «تراکنش موفق», or shows a green check; it prints a "
    "شماره پیگیری / شماره مرجع (RRN, usually 12 digits) and often a 6-digit "
    "STAN. Destination is a 16-digit card, usually masked (6219-86**-****-7677) "
    "and the owner's name as the bank registered it.\n"
    "- شبا through پایا (PAYA): a batch system. The bank ACCEPTS the order at "
    "once and settles it in its next cycle — hours later or the next working "
    "day. Its receipt honestly says so: «ثبت شد»، «درخواست شما ثبت شد»، «در "
    "انتظار انجام»، «در صف پایا»، «در حال پردازش»، «رسید نهایی نیست»، «وضعیت "
    "نهایی پس از تسویه اعلام می‌شود», and may print a settlement date (تاریخ "
    "تسویه/انجام) that is later than the order date. THIS IS A NORMAL, VALID "
    "RECEIPT OF A PAYMENT. It is NOT a failure, NOT a preview and NOT a sign "
    "of fraud. Report transfer_type=iban, settlement_status=submitted (or "
    "pending), transaction_success=null, stage=result.\n"
    "- ساتنا (SATNA): for large amounts, same shape as PAYA but settles within "
    "the day. - پل (Pol) and انتقال داخلی/حساب به حساب in the same bank: "
    "usually instant; success wording like card-to-card.\n"
    "- An IBAN is IR + 24 digits (IR27 0560 6118 2800 5118 6706 01). It goes "
    "ONLY in destination_iban — never in destination_card, even if the app "
    "labels it «مقصد» or «شماره کارت». A bare account number (شماره حساب, "
    "often with dashes) goes in destination_account. A 16-digit card goes in "
    "destination_card. The payer's own card/IBAN/account goes in source_card.\n"
    "- A PREVIEW is the screen BEFORE sending: it asks to confirm («تأیید»، "
    "«ادامه»، «پرداخت»، «انتقال» buttons, a field for رمز دوم/رمز پویا/OTP) and "
    "has no tracking number. stage=preview for that, and only for that.\n"
    "- Amounts: most apps print ریال; some print تومان. Copy the digits as "
    "printed (no separators) and say which unit is printed next to them.\n"
    "- Common apps: بلوبانک، سامان (موبایلت)، ملت (همراه/بله)، ملی (بام)، "
    "تجارت، صادرات، پاسارگاد، رسالت، آپ، سکه، ۷۲۴، تاپ، ایوا، بانکینو… "
    "Their receipts mix Persian and Latin digits, several font weights, logos, "
    "watermarks, gradients and share buttons. That is how they look.\n\n"

    "## Tamper and AI signs — be strict, a false alarm hurts a real customer\n"
    "Report a sign ONLY when you can point at it on a field that matters "
    "(amount, destination, name, date, time, tracking number, status) and say "
    "what is wrong: a digit whose font/size/weight/colour/baseline differs "
    "from the other digits OF THE SAME NUMBER; a background patch or blur "
    "exactly behind one value; text sitting off the app's grid while its "
    "siblings line up; a value that overlaps or is cut by its own label; two "
    "fields that contradict each other on the receipt itself (amount in words "
    "vs digits, a date that does not exist); garbled or melted Persian, "
    "impossible logos (AI images). strength=strong only for such a concrete, "
    "visible defect in one of those fields; anything vaguer is weak.\n"
    "NEVER report as a sign: the phone's status-bar clock differing from the "
    "receipt time by a few minutes (bank servers and phones keep different "
    "clocks, and a screenshot is often taken later); the screenshot being "
    "taken on another day; a status bar from another phone/OS or language; "
    "dark mode; JPEG noise, low resolution, a photo of a screen, a crop, a "
    "screenshot of a screenshot; masked card digits; names cut, glued or "
    "misspelt by the bank («محسن مظفرفدافن»); Persian and Latin digits mixed; "
    "labels and values in different fonts; a round amount; an IBAN transfer "
    "saying it is not final or not settled yet; a settlement date after the "
    "order date. An empty list is the normal answer for a normal receipt.\n\n"

    "## Output\n"
    "Return JSON only, exactly these keys:\n"
    "{\"is_bank_receipt\": bool, \"stage\": \"result\"|\"preview\"|\"other\", "
    "\"transfer_type\": \"card\"|\"iban\"|\"internal\"|\"unknown\", "
    "\"settlement_status\": \"completed\"|\"submitted\"|\"pending\"|\"failed\"|\"unknown\", "
    "\"transaction_success\": true (a card/internal/Pol result that says it "
    "succeeded) | false (says failed/unsuccessful/reversed) | null (IBAN not "
    "settled yet, or you cannot tell), "
    "\"amount\": \"digits only, as printed\", \"amount_unit\": "
    "\"rial\"|\"toman\"|\"unknown\", \"destination_card\": \"16 digits/mask as printed or empty\", "
    "\"destination_iban\": \"IR… as printed or empty\", "
    "\"destination_account\": \"account number as printed or empty\", "
    "\"destination_name\": string, \"source_card\": \"as printed\", "
    "\"tracking_numbers\": [every شماره پیگیری/کد رهگیری/شماره مرجع/شماره سند/"
    "شماره تراکنش/RRN/STAN/trace printed], \"date_jalali\": \"YYYY/MM/DD\" (the "
    "order date) or \"\", \"time\": \"HH:MM\" or \"\", \"bank\": string, \"capture\": "
    "\"screenshot\"|\"photo_of_screen\"|\"photo_of_paper\"|\"other\", "
    "\"tamper_signs\": [{\"field\": string, \"sign\": \"short Persian phrase\", "
    "\"strength\": \"strong\"|\"weak\"}], \"ai_generated_signs\": [same shape], "
    "\"confidence\": 0-100 (how sure you are of the amount, destination, date "
    "and tracking number you read), \"summary\": \"one Persian sentence\"}")


_FORENSIC_PROMPT = (
    "You are the second, forensic look of an Iranian payment desk. A first "
    "reader read the receipt image (IMAGE A) and something about it raised a "
    "doubt; the doubts are listed. Settle them by looking closely.\n\n"
    "What is at stake, so you weigh it right: calling a REAL receipt fake makes "
    "a paying customer wait or turns them away — the worst outcome. Letting a "
    "fake through costs one month of a subscription that the owner can revoke "
    "later with one tap. So say «edited» or «generated» only with concrete, "
    "visible evidence you can point at; otherwise «genuine» or «unsure».\n\n"
    "If REFERENCE images (B, C) are given, they are EARLIER receipts from this "
    "desk that A resembles. The fraud to catch is an OLD receipt with a few "
    "characters changed: compare A with each reference field by field. An "
    "edited copy keeps everything nobody bothered to change — identical time "
    "to the second, identical status bar, battery and notification icons, "
    "identical payer card and the same pixel noise — while the amount, date "
    "or tracking number differ, often with a digit that does not sit exactly "
    "like its neighbours. Two genuine receipts from the same bank app share "
    "the LAYOUT, logo, fonts and colours; that alone is normal and is not "
    "evidence. Different status bars, different times, different payer cards "
    "or different names mean different payments.\n\n"
    "Iranian IBAN (شبا/پایا/ساتنا) receipts that say «ثبت شد»، «در انتظار»، "
    "«رسید نهایی نیست» are genuine receipts of an accepted payment "
    "(verdict genuine, stage result). A preview/confirm screen before sending "
    "(buttons to confirm, an OTP field, no tracking number) is «not_final». "
    "Status-bar clock vs receipt time differences of minutes, JPEG noise, "
    "crops, dark mode, masked digits and names cut by the bank are never "
    "evidence.\n\n"
    "Also re-read the key fields of A yourself (reread), copying digits exactly.\n"
    "Return JSON only: {\"verdict\": \"genuine\"|\"edited\"|\"generated\"|"
    "\"not_final\"|\"unsure\", \"copy_of\": \"B\"|\"C\"|null, \"evidence\": "
    "[{\"field\": string, \"what\": \"short Persian phrase naming what you see "
    "and where\"}], \"confidence\": 0-100, \"summary\": \"one Persian sentence\", "
    "\"reread\": {\"stage\": \"result\"|\"preview\"|\"other\", "
    "\"transaction_success\": true|false|null, \"settlement_status\": "
    "\"completed\"|\"submitted\"|\"pending\"|\"failed\"|\"unknown\", \"amount\": "
    "\"digits\", \"amount_unit\": \"rial\"|\"toman\"|\"unknown\", "
    "\"destination_card\": string, \"destination_iban\": string, "
    "\"destination_account\": string, \"destination_name\": string, "
    "\"tracking_numbers\": [string], \"date_jalali\": string, \"time\": string}}")


def _prepare_image(blob, mime):
    """Downsize huge photos for the model; pull EXIF software/camera if any."""
    exif = {}
    try:
        from PIL import Image, ExifTags
        img = Image.open(io.BytesIO(blob))
        raw = img.getexif() or {}
        names = {v: k for k, v in ExifTags.TAGS.items()}
        for tag in ("Software", "Make", "Model", "DateTime"):
            value = raw.get(names.get(tag))
            if value:
                exif[tag] = str(value)[:80]
        if len(blob) > 4 * 1024 * 1024 or max(img.size) > 3000:
            img = img.convert("RGB")
            img.thumbnail((2400, 2400))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=92)
            return out.getvalue(), "image/jpeg", exif
    except Exception:
        pass
    return blob, mime, exif


_EDITORS = re.compile(r"photoshop|gimp|snapseed|picsart|canva|lightroom|pixlr|"
                      r"remini|facetune|midjourney|dall|stable.?diffusion|firefly",
                      re.I)


def _ask(system, parts, purpose_note=""):
    """One JSON answer from the receipt route. Raises when there is none."""
    tb = _STATE["tb"]
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": parts}],
        # Thinking tokens are billed against maxOutputTokens: at 1600 with
        # the model's default thinking, gemini-3.6-flash twice spent the
        # whole budget thinking and answered with no JSON at all (receipt
        # #1, 2026-09-13). `low` keeps a careful read of the digits; the
        # ceiling leaves the answer room either way.
        "generationConfig": {"temperature": 0.05, "maxOutputTokens": 6144,
                             "thinkingConfig": {"thinkingLevel": "low"},
                             "responseMimeType": "application/json"},
    }
    data, model = tb._gemini_generate(
        json.dumps(body, ensure_ascii=False).encode("utf-8"),
        timeout=75, purpose=AI_PURPOSE)
    parts_out = tb._gemini_response_parts(data)
    text = "".join(p.get("text", "") for p in parts_out
                   if isinstance(p, dict) and not p.get("thought")).strip()
    answer = _parse_json(text)
    if not isinstance(answer, dict):
        finish = ""
        try:
            finish = tb._gemini_finish_reason(data)
        except Exception:
            pass
        raise RuntimeError("model returned no %s" % (purpose_note or "answer")
                           + (" (%s)" % finish if finish else ""))
    return answer, model or ""


def _image_part(blob, mime):
    image, image_mime, _exif = _prepare_image(blob, mime)
    return {"inline_data": {"mime_type": image_mime,
                            "data": base64.b64encode(image).decode("ascii")}}


def _read_receipt(r):
    blob, mime = billing.receipt_file(r["id"])
    if not blob:
        billing.receipt_ai_failed(r["id"], "receipt file missing")
        return
    image, image_mime, exif = _prepare_image(blob, mime)
    try:
        reading, model = _ask(_RECEIPT_PROMPT, [
            {"text": _today_line() + " Read this receipt."},
            {"inline_data": {"mime_type": image_mime,
                             "data": base64.b64encode(image).decode("ascii")}}], "reading")
        if "is_bank_receipt" not in reading:
            raise RuntimeError("model returned no reading")
    except Exception as exc:
        billing.receipt_ai_failed(r["id"], "%s: %s" % (type(exc).__name__, str(exc)[:160]))
        return
    if exif.get("Software") and _EDITORS.search(exif["Software"]):
        reading["exif_editor"] = exif["Software"][:60]
    reading["exif"] = exif
    first = billing.judge_receipt(r["id"], reading, model)
    forensic = None
    if first.get("needs_forensic"):
        forensic = _forensic(r, image, image_mime, reading, first) or {"verdict": "unavailable"}
    billing.record_receipt_verdict(r["id"], reading, model, forensic=forensic)


def _forensic(r, image, image_mime, reading, first):
    """The second look: this receipt beside the earlier ones it resembles.

    Two tries; None when the model cannot answer — the verdict then falls
    back to its own rule (weak doubts pass, real ones wait for Mohsen)."""
    parts = [{"text": _today_line() + "\nIMAGE A — the receipt to judge."},
             {"inline_data": {"mime_type": image_mime,
                              "data": base64.b64encode(image).decode("ascii")}}]
    labels = []
    for label, rid in zip(("B", "C"), first.get("forensic_refs") or []):
        blob, mime = billing.receipt_file(rid)
        if not blob:
            continue
        parts += [{"text": "REFERENCE %s — an earlier receipt (#%d) that A resembles." % (label, rid)},
                  _image_part(blob, mime)]
        labels.append(label)
    shown = {k: reading.get(k) for k in (
        "stage", "transfer_type", "settlement_status", "transaction_success", "amount",
        "amount_unit", "destination_card", "destination_iban", "destination_account",
        "destination_name", "source_card", "tracking_numbers", "date_jalali", "time",
        "bank", "tamper_signs", "ai_generated_signs")}
    parts.append({"text": "The first reader reported:\n%s\n\nThe doubts to settle:\n%s\n%s"
                  % (json.dumps(shown, ensure_ascii=False),
                     "\n".join("- " + d for d in first.get("doubts") or []),
                     ("References given: %s." % ", ".join(labels)) if labels
                     else "No reference images.")})
    for attempt in (1, 2):
        try:
            answer, model = _ask(_FORENSIC_PROMPT, parts, "forensic verdict")
            if "verdict" not in answer:
                raise RuntimeError("no verdict")
            answer["model"] = model
            return answer
        except Exception as exc:
            _log("forensic look at receipt %s failed (%d): %s" % (r["id"], attempt, str(exc)[:200]))
    return None


def _today_line():
    """Today, in the calendar the receipt is printed in. Without it the model
    guesses its own «now» and called a real ۱۴۰۵ receipt «a date in the
    future». This is not an expectation about THE payment — no amount, card
    or invoice date reaches the model."""
    today = billing.tehran_today()
    try:
        jy, jm, jd = billing.gold_shop._g2j(today.year, today.month, today.day)
        jalali = "%04d/%02d/%02d" % (jy, jm, jd)
    except Exception:
        jalali = ""
    return ("Today is %s%s (Tehran)." % (today.isoformat(),
                                         (" = %s Jalali" % jalali) if jalali else ""))


def _parse_json(text):
    cleaned = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        a, b = cleaned.find("{"), cleaned.rfind("}")
        if a >= 0 and b > a:
            try:
                return json.loads(cleaned[a:b + 1])
            except ValueError:
                return None
    return None


# ── telling Mohsen ──────────────────────────────────────────────────────────


def _fa(n):
    return billing._fa(n)


def _who(user_id):
    row = billing.gold_shop.user_row(user_id) if user_id else None
    if not row:
        return "#%s" % user_id
    name = row["display"] or row["username"]
    extra = row["phone"] or row["email"] or row["username"]
    return "%s (%s)" % (name, extra) if extra and extra != name else name


def _invoice_lines(inv):
    lines = ["فروشگاه: <b>%s</b>" % _e(_who(inv["user_id"])),
             "پلن: <b>%s</b> — %s تومان" % (_e(billing.PLAN_FA.get(inv["plan"], "")),
                                          _fa(inv["price_toman"]))]
    offer = billing._j(inv["offer_json"], {}) if "offer_json" in inv.keys() else {}
    if offer.get("was"):
        # A sale the offer made is worth knowing as one.
        lines.append("🔥 با آفر ویژه%s: %s٪ تخفیف از %s تومان"
                     % ((" «%s»" % _e(offer["title"])) if offer.get("title") else "",
                        _fa(offer.get("pct") or 0), _fa(offer["was"])))
    if inv["credit_used"]:
        lines.append("اعتبار استفاده‌شده: %s تومان" % _fa(inv["credit_used"]))
    return lines


def _message_for(ev):
    """(text, keyboard rows, receipt id to attach as a photo) for one event."""
    kind = ev["kind"]
    detail = billing._j(ev["detail"], {})
    inv = billing.db().execute("SELECT * FROM bl_invoice WHERE id=?",
                               (ev["invoice_id"],)).fetchone() if ev["invoice_id"] else None
    lines, kb, photo = [], None, None
    if kind == "crypto_paid" and inv:
        asset = billing.ASSET.get(inv["asset"], {})
        chain = billing._j(inv["chain_json"], {})
        lines = ["💎 <b>پرداخت عیار (رمزارز)</b>", ""] + _invoice_lines(inv) + [
            "مبلغ فاکتور: <code>%s %s</code> روی %s"
            % (_e(inv["due_amount"]), _e(asset.get("symbol", "")), _e(asset.get("network", ""))),
            "نرخ قفل‌شده: %s تومان برای هر تتر" % _fa(inv["rate_toman"]),
            "اعتبار تا: <b>%s</b>" % (_e(billing.jalali_text(detail["new_until"]))
                                     if detail.get("new_until") else "دائمی"),
            "فاکتور #%s · کیف پول #%s" % (_fa(inv["id"]), _fa(inv["wallet_id"] or 0))]
        if detail.get("second_for_plan"):
            lines.append("⚠️ پرداخت دوم برای همان پلن")
    elif kind == "receipt_auto" and inv:
        verdict = (detail.get("verdict") or {})
        rid = ev["receipt_id"]
        iban = verdict.get("transfer_type") == "iban"
        lines = ["🧾 <b>رسید %s خودکار تأیید شد</b>" % ("شبا" if iban else "کارت به کارت"),
                 ""] + _invoice_lines(inv) + [
            "مبلغ فاکتور: <b>%s تومان</b>" % _fa(inv["pay_toman"]),
            "خوانش رسید: %s تومان%s" % (_fa(verdict.get("amount_toman") or 0),
                                         " ✅" if verdict.get("exact_amount") else ""),
            "شمارهٔ پیگیری: <code>%s</code>" % _e("، ".join(verdict.get("trackings") or []) or "—")]
        notes = verdict.get("notes") or []
        if notes:
            lines += ["", "<b>یادداشت‌ها:</b>"] + ["• %s" % _e(x) for x in notes[:6]]
        lines += ["", ("واریز شبا ممکن است دیرتر به حسابت بنشیند؛ اگر تا یک روز کاری نرسید، «ابطال» را بزن."
                       if iban else "اگر این پول به حسابت نرسیده، «ابطال» را بزن.")]
        kb = [[{"text": "↩️ ابطال این خرید", "callback_data": "ayb:rv:%d" % rid}]]
        extra = int(verdict.get("amount_toman") or 0) - int(inv["pay_toman"] or 0)
        if extra > 0:
            kb.append([{"text": "➕ ثبت %s تومان اعتبار" % _fa(extra),
                        "callback_data": "ayb:cr:%d" % rid}])
        photo = rid
    elif kind == "receipt_queued" and inv:
        verdict = (detail.get("verdict") or {})
        rid = ev["receipt_id"]
        rec = billing.db().execute("SELECT * FROM bl_receipt WHERE id=?", (rid,)).fetchone()
        forensic = verdict.get("forensic") or {}
        fake = forensic.get("verdict") in ("edited", "generated")
        head = ("🚨 <b>رسید احتمالاً جعلی — تصمیم با توست</b>" if fake
                else "🔍 <b>این رسید نگاه تو را لازم دارد</b>")
        lines = [head, ""] + _invoice_lines(inv) + [
            "مبلغ فاکتور: <b>%s تومان</b>" % _fa(inv["pay_toman"]),
            "خوانش رسید: %s تومان" % _fa((rec["amount_seen"] if rec else 0) or 0),
            "", "<b>چرا به تو سپرده شد:</b>"] + [
            "• %s" % _e(x) for x in (verdict.get("soft") or ["—"])]
        if forensic.get("summary"):
            lines += ["", "🔬 <b>بررسی دقیق:</b> %s" % _e(forensic["summary"])]
        notes = verdict.get("notes") or []
        if notes:
            lines += ["", "<b>یادداشت‌ها:</b>"] + ["• %s" % _e(x) for x in notes[:5]]
        kb = [[{"text": "✅ تأیید", "callback_data": "ayb:ok:%d" % rid},
               {"text": "❌ رد", "callback_data": "ayb:no:%d" % rid}]]
        photo = rid
    elif kind == "receipt_rejected" and inv:
        verdict = (detail.get("verdict") or {})
        reason = verdict.get("hard") or (["عکس تکراری"] if detail.get("reason") == "duplicate_file" else ["—"])
        lines = ["🚫 <b>رسید رد شد</b>", ""] + _invoice_lines(inv) + [
            "مبلغ فاکتور: %s تومان" % _fa(inv["pay_toman"]), "", "<b>دلیل:</b>"] + [
            "• %s" % _e(x) for x in reason]
        rec = billing.db().execute("SELECT file, image_gone, decided_by FROM bl_receipt WHERE id=?",
                                   (ev["receipt_id"],)).fetchone()
        if rec and rec["file"] and not rec["image_gone"]:
            photo = ev["receipt_id"]
            if rec["decided_by"] in ("ai", "system") and inv["status"] != "paid":
                # A rule can be wrong about a real receipt; the photo is right
                # there, so the way back is one tap, not a support thread.
                lines += ["", "اگر پول واقعاً رسیده، «تأیید به‌هرحال» اشتراک را فعال می‌کند."]
                kb = [[{"text": "✅ تأیید به‌هرحال", "callback_data": "ayb:ok:%d" % ev["receipt_id"]}]]
    elif kind in ("wrong_asset", "late_credit") and inv:
        lines = ["🪙 <b>%s روی آدرس فاکتور عیار</b>"
                 % ("دارایی دیگر" if kind == "wrong_asset" else "واریز بعد از مهلت"), ""] + [
            "فروشگاه: <b>%s</b>" % _e(_who(inv["user_id"])),
            "دارایی: <code>%s %s</code>" % (_e(detail.get("units")), _e(detail.get("symbol"))),
            "به اعتبار تومانی تبدیل شد: <b>%s تومان</b>" % _fa(detail.get("amount") or 0),
            "فاکتور #%s · کیف پول #%s" % (_fa(inv["id"]), _fa(inv["wallet_id"] or 0))]
    elif kind == "lifetime_extra" and inv:
        lines = ["⚠️ <b>پرداخت روی حسابی که از قبل دائمی بود</b>", ""] + _invoice_lines(inv) + [
            "این پرداخت به اشتراک اضافه نشد و اعتبار هم نشد؛ تصمیمش با توست.",
            "فاکتور #%s" % _fa(inv["id"])]
    elif kind == "invoice_failed" and inv:
        lines = ["❗️ <b>ساخت آدرس پرداخت عیار ناموفق بود</b>", ""] + _invoice_lines(inv) + [
            "علت: <code>%s</code>" % _e(detail.get("reason", ""))[:300]]
    elif kind == "auto_activated" and inv:
        lines = ["✨ <b>عیار پرو با اعتبار خودکار فعال شد</b>", ""] + _invoice_lines(inv) + [
            "اعتبار از واریزهای فاکتور #%s جمع شد." % _fa(detail.get("source_invoice") or 0),
            "اعتبار تا: <b>%s</b>" % (_e(billing.jalali_text(detail["new_until"]))
                                     if detail.get("new_until") else "دائمی")]
    else:
        return None
    return _rtl("\n".join(lines)), kb, photo


def _deliver_events():
    tb = _STATE["tb"]
    if not getattr(tb, "ADMIN_ID", 0):
        return
    rows = billing.db().execute(
        "SELECT * FROM bl_event WHERE tg='pending' ORDER BY id LIMIT 10").fetchall()
    for ev in rows:
        try:
            built = _message_for(ev)
        except Exception as exc:
            built = None
            _log("event %s could not be described: %s" % (ev["id"], exc))
        message_id = None
        if built:
            text, kb, photo = built
            if photo:
                blob, mime = billing.receipt_file(photo)
                if blob:
                    _send_photo(tb, tb.ADMIN_ID, blob, mime)
            res = tb.send_message(tb.ADMIN_ID, text, kb)
            try:
                message_id = ((res or {}).get("result") or {}).get("message_id")
            except Exception:
                message_id = None
        with billing._tx() as c:
            c.execute("UPDATE bl_event SET tg=?, tg_message=? WHERE id=?",
                      ("sent" if built else "skip", message_id, ev["id"]))


def _send_photo(tb, chat_id, blob, mime):
    """sendPhoto from memory. A failure costs the picture, never the message."""
    import http.client
    import uuid
    boundary = uuid.uuid4().hex
    if len(blob) > 9 * 1024 * 1024 or mime not in ("image/jpeg", "image/png", "image/webp"):
        blob, mime, _ = _prepare_image(blob, mime)
        if len(blob) > 9 * 1024 * 1024:
            return False
    head = ("--%s\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n%s\r\n"
            "--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"receipt.%s\"\r\n"
            "Content-Type: %s\r\n\r\n" % (boundary, chat_id, boundary,
                                           mime.split("/")[-1], mime)).encode()
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    try:
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=60)
        conn.request("POST", "/bot%s/sendPhoto" % tb.TOKEN, body=head + blob + tail,
                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
        ok = conn.getresponse().status == 200
        conn.close()
        return ok
    except Exception:
        return False


# ── Mohsen's buttons ────────────────────────────────────────────────────────


def handle_callback(tb, data, chat_id, uid, cq_id, msg_id):
    if not tb.ADMIN_ID or uid != tb.ADMIN_ID:
        tb.answer_cq(cq_id, "فقط مدیر.", alert=True)
        return
    try:
        _, action, raw = data.split(":", 2)
        rid = int(raw)
    except ValueError:
        tb.answer_cq(cq_id)
        return
    verbs = {"ok": "approve", "no": "reject", "rv": "revoke", "cr": "credit"}
    if action not in verbs:
        tb.answer_cq(cq_id)
        return
    try:
        billing.decide_receipt(rid, verbs[action], actor="telegram:%s" % uid)
    except billing.GoldError as exc:
        tb.answer_cq(cq_id, str(exc)[:190], alert=True)
        return
    except Exception as exc:
        tb.answer_cq(cq_id, "خطا: %s" % type(exc).__name__, alert=True)
        _log("callback %s failed: %s\n%s" % (data, exc, traceback.format_exc()[-600:]))
        return
    rec = billing.db().execute("SELECT * FROM bl_receipt WHERE id=?", (rid,)).fetchone()
    inv = billing.db().execute("SELECT * FROM bl_invoice WHERE id=?",
                               (rec["invoice_id"],)).fetchone()
    done = {"approve": "✅ تأیید شد و عیار پرو فعال شد.",
            "reject": "❌ رد شد؛ خریدار باخبر شد.",
            "revoke": "↩️ خرید باطل شد و روزهایش برداشته شد.",
            "credit": "➕ اعتبار اضافه ثبت شد."}[verbs[action]]
    lines = ["🧾 <b>رسید #%s — فاکتور #%s</b>" % (_fa(rid), _fa(inv["id"])), ""] + \
        _invoice_lines(inv) + ["", done, "وضعیت فاکتور: %s" % billing.STATUS_FA.get(inv["status"], inv["status"])]
    flags = billing._user_flags(inv["user_id"])
    if verbs[action] == "revoke" and flags["card_blocked"]:
        lines.append("⛔️ این دومین ابطال بود؛ پرداخت کارت و شبا برای این حساب بسته شد.")
    kb = []
    if rec["status"] in ("approved", "auto_approved"):
        kb.append([{"text": "↩️ ابطال این خرید", "callback_data": "ayb:rv:%d" % rid}])
        extra = int(rec["amount_seen"] or 0) - int(inv["pay_toman"] or 0)
        if extra > 0 and not rec["credit_done"]:
            kb.append([{"text": "➕ ثبت %s تومان اعتبار" % _fa(extra),
                        "callback_data": "ayb:cr:%d" % rid}])
    tb.answer_cq(cq_id, done[:190])
    tb.edit_message(chat_id, msg_id, _rtl("\n".join(lines)), kb or None)
