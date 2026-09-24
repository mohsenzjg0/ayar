#!/usr/bin/env python3
"""«خرید عیار پرو» — the bot-side worker, offline.

A fake bot (wallet insert, Telegram, the model router) and a fake wallet
library stand in for the real ones, so minting an address, the two chain
readings, reading a receipt, Mohsen's cards and his buttons are all driven
without a network or a key.

    python3 scripts/test-ayar-billing-worker.py
"""
import io
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = tempfile.mkdtemp(prefix="ayar-billing-worker-")
os.environ.update({"MOHSEN_BASE_DIR": TMP, "AYAR_PREVIEW_ALL": "1",
                   "GOLD_RATE_ONLINE": "0", "GOLD_REMINDER_OFF": "1"})
sys.path.insert(0, str(ROOT))

import gold_shop  # noqa: E402
import ayar_billing as B  # noqa: E402
import ayar_billing_worker as W  # noqa: E402
import crypto_wallet as real_cw  # noqa: E402

assert B.db_path().startswith(TMP)
FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  → %s" % (detail,)), flush=True)
    if not ok:
        FAILS.append(name)


class FakeCW:
    CHAINS = real_cw.CHAINS
    _SEL_BALANCEOF = real_cw._SEL_BALANCEOF
    _addr_no0x_padded = staticmethod(real_cw._addr_no0x_padded)
    _hex_to_int = staticmethod(real_cw._hex_to_int)
    asset_meta = staticmethod(real_cw.asset_meta)

    def __init__(self):
        self.rate = 150000.0
        self.prices = {"LTC": 80.0, "SOL": 150.0, "TON": 3.0, "TRX": 0.3, "BNB": 600.0}
        self.latest = {}          # address -> list of items
        self.depth_evm = {}       # address -> {"native","usdt","usdc"}
        self.tip = 1000
        self.ltc_txs = {}
        self.ltc_tip = 500
        self.counter = 0
        self.fail_rate = False

    def usdt_toman_rate(self, max_age=None):
        return None if self.fail_rate else self.rate

    def usd_price(self, symbol, max_age=None):
        return self.prices.get(symbol)

    def usd_prices(self, symbols, max_age=None):
        return {s: self.prices.get(s) for s in symbols}

    def create_wallet(self, chain):
        self.counter += 1
        return {"address": "%s-addr-%d" % (chain, self.counter), "secret_plain": "SECRET-%d" % self.counter,
                "family": chain}

    def get_balances_detailed(self, chain, address, cache_age=0):
        return {"items": list(self.latest.get(address, [])), "read": [chain], "failed": []}

    def _evm_rpc_batch(self, chain, calls, timeout=None):
        if calls[0][0] == "eth_blockNumber":
            return [hex(self.tip)]
        address = calls[0][1][0]
        d = self.depth_evm.get(address, {})
        out = [hex(d.get("native", 0))]
        for _m, params in calls[1:]:
            token = [k for k, v in self.CHAINS["bsc"]["tokens"].items()
                     if v["address"] == params[0]["to"]][0]
            out.append(hex(d.get(token, 0)))
        return out

    def _btc_get(self, path, chain):
        assert path == "/blocks/tip/height"
        return str(self.ltc_tip)

    def _btc_get_json(self, path, chain):
        address = path.split("/")[2]
        return self.ltc_txs.get(address, [])

    def _sol_rpc(self, chain, method, params):
        self.sol_commitments = getattr(self, "sol_commitments", [])
        self.sol_commitments.append((params[-1] or {}).get("commitment"))
        return {"value": getattr(self, "sol_raw", 0)} if method == "getBalance" else {"value": []}

    def _tron_post(self, chain, path, payload):
        return {"balance": 0}


class FakeTB:
    ADMIN_ID = 42
    TOKEN = "test"

    def __init__(self):
        self.cw = FakeCW()
        self.sent = []
        self.edits = []
        self.answers = []
        self.inserted = []
        self.model_text = "{}"
        self.model_error = None
        self.wallet_db = os.path.join(TMP, "tg.sqlite")
        c = sqlite3.connect(self.wallet_db)
        c.execute("CREATE TABLE tg_wallets (id INTEGER PRIMARY KEY, known_json TEXT, monitor_enabled INTEGER)")
        c.commit()
        c.close()

    def _cw(self):
        return self.cw

    def log_event(self, kind, detail):
        pass

    def _wallet_insert_created(self, chain, wallet, label="", group_name="", tags=None, note=""):
        self.inserted.append({"chain": chain, "wallet": dict(wallet), "label": label,
                              "group": group_name, "tags": tags, "note": note})
        c = sqlite3.connect(self.wallet_db)
        cur = c.execute("INSERT INTO tg_wallets(known_json, monitor_enabled) VALUES('{}', 1)")
        c.commit()
        wid = cur.lastrowid
        c.close()
        return wid

    def db(self):
        c = sqlite3.connect(self.wallet_db)
        c.row_factory = sqlite3.Row
        return c

    def send_message(self, chat_id, text, kb=None):
        self.sent.append((chat_id, text, kb))
        return {"ok": True, "result": {"message_id": len(self.sent)}}

    def edit_message(self, chat_id, msg_id, text, kb=None):
        self.edits.append((chat_id, msg_id, text, kb))

    def answer_cq(self, cq_id, text=None, alert=False):
        self.answers.append((cq_id, text, alert))

    def _gemini_generate(self, body, timeout=10, purpose="qa", **kw):
        self.last_purpose = purpose
        self.last_body = json.loads(body)
        if self.model_error:
            raise RuntimeError(self.model_error)
        return {"fake": True}, "gemini-test"

    def _gemini_response_parts(self, data):
        return [{"text": self.model_text}]


N = [0]


def user(plan="pro", days=25):
    N[0] += 1
    return gold_shop.admin_create_user({"username": "wshop%d" % N[0], "email": "w%d@x.com" % N[0],
                                        "phone": "0913%07d" % N[0], "password": "Passw0rd!long",
                                        "plan": plan, "days": days, "display": "طلافروشی %d" % N[0]})


def sess(uid):
    return {"owner": uid, "kind": "user", "admin": False, "viewing": None}


def main():
    tb = FakeTB()
    W._STATE["tb"] = tb
    W._send_photo = lambda _tb, chat, blob, mime: tb.sent.append((chat, "<photo %d bytes>" % len(blob), None)) or True
    B.set_prices({"monthly": "1200000", "yearly": "12000000"})
    B.set_card({"number": "6037997599423515", "holder": "محسن", "bank": "ملی"})

    # ── minting ─────────────────────────────────────────────────────────
    u = user()
    inv = B.create_invoice(sess(u), {"plan": "monthly", "method": "crypto", "asset": "usdt_bep20"})
    W.tick()
    row = B.db().execute("SELECT * FROM bl_invoice WHERE id=?", (inv["id"],)).fetchone()
    check("a waiting invoice gets an address from the bot's own wallet", row["status"] == "open"
          and row["address"] == "evm-addr-1" and row["wallet_id"] == 1, dict(row))
    ins = tb.inserted[0]
    check("…filed in «پرداخت‌های عیار» with the invoice and shop in its label",
          ins["group"] == "پرداخت‌های عیار" and "#%d" % inv["id"] in ins["label"]
          and "طلافروشی" in ins["label"] and "ayar" in ins["tags"], ins)
    check("the private key goes to the bot's vault and never into the billing file",
          tb.inserted[0]["wallet"].get("secret_plain") == "SECRET-1"
          and b"SECRET" not in pathlib.Path(B.db_path()).read_bytes()
          and not any(b"SECRET" in pathlib.Path(B.db_path() + x).read_bytes()
                      for x in ("-wal",) if os.path.exists(B.db_path() + x)))
    check("8.00 USDT at 150,000", row["due_amount"] == "8", row["due_amount"])

    tb.cw.fail_rate = True
    bad = B.create_invoice(sess(u), {"plan": "monthly", "method": "crypto", "asset": "ltc"})
    W.tick()
    tb.cw.fail_rate = False
    rb = B.db().execute("SELECT status, error FROM bl_invoice WHERE id=?", (bad["id"],)).fetchone()
    check("no toman rate → the invoice fails with a sentence, no wallet is made",
          rb["status"] == "failed" and "کارت و شبا" in rb["error"] and len(tb.inserted) == 1, dict(rb))

    # ── one confirmation is enough (Mohsen, 2026-09-13) ────────────────
    addr = row["address"]
    tb.cw.latest[addr] = [{"chain": "bsc", "key": "usdt", "raw": 8 * 10**18}]
    latest, confirmed, meta = W.read_address(B.db().execute("SELECT * FROM bl_invoice WHERE id=?", (inv["id"],)).fetchone())
    check("BSC: a balance in the latest block is one confirmation — counted at once",
          latest.get("bsc:usdt") == 8 * 10**18 and confirmed.get("bsc:usdt") == 8 * 10**18, (latest, confirmed))
    with B._tx() as c:
        c.execute("UPDATE bl_invoice SET next_scan_ts=0 WHERE id=?", (inv["id"],))
    W.tick()
    check("one confirmation → paid, 25 + 30 = 55 days",
          B.invoice_view(sess(u), inv["id"])["status"] == "paid"
          and gold_shop.plan_state(gold_shop.user_row(u))["days_left"] == 55)
    msgs = [t for _c, t, _k in tb.sent if "پرداخت عیار (رمزارز)" in t]
    check("Mohsen gets one «💎 پرداخت عیار» card with the shop and the plan",
          len(msgs) == 1 and "طلافروشی" in msgs[0] and "ماهانه" in msgs[0], msgs)
    check("every line of that card starts right-to-left",
          all(line.startswith(W.RLM) for line in msgs[0].split("\n") if line))
    W.tick()
    check("…and not twice", len([t for _c, t, _k in tb.sent if "پرداخت عیار (رمزارز)" in t]) == 1)

    tb.cw.latest[addr] = [{"chain": "bsc", "key": "usdt", "raw": 12 * 10**18}]
    latest, confirmed, _m = W.read_address(B.db().execute("SELECT * FROM bl_invoice WHERE id=?", (inv["id"],)).fetchone())
    check("the confirmed reading never exceeds the tip", confirmed["bsc:usdt"] <= latest["bsc:usdt"])

    # ── Solana: read at «confirmed», not «finalized» ────────────────────
    su = user("demo", 10)
    si = B.create_invoice(sess(su), {"plan": "monthly", "method": "crypto", "asset": "sol"})
    W.tick()
    srow = B.db().execute("SELECT * FROM bl_invoice WHERE id=?", (si["id"],)).fetchone()
    tb.cw.sol_raw = 5 * 10**9
    tb.cw.sol_commitments = []
    tb.cw.latest[srow["address"]] = []
    sl, sc, _m = W.read_address(srow)
    tb.cw.sol_raw = 0
    check("SOL: one confirmation (`confirmed` commitment) counts, even before the finalized tip shows it",
          sc.get("solana:native") == 5 * 10**9 and sl.get("solana:native") == 5 * 10**9
          and tb.cw.sol_commitments and all(x == "confirmed" for x in tb.cw.sol_commitments),
          (sl, sc, tb.cw.sol_commitments))

    # ── Litecoin: one confirmation ──────────────────────────────────────
    lu = user("demo", 10)
    li = B.create_invoice(sess(lu), {"plan": "monthly", "method": "crypto", "asset": "ltc"})
    W.tick()
    lrow = B.db().execute("SELECT * FROM bl_invoice WHERE id=?", (li["id"],)).fetchone()
    la = lrow["address"]
    tb.cw.ltc_txs[la] = [
        {"status": {"confirmed": True, "block_height": 500}, "vout": [{"scriptpubkey_address": la, "value": 6_000_000}], "vin": []},
        {"status": {"confirmed": True, "block_height": 499}, "vout": [{"scriptpubkey_address": la, "value": 2_000_000}], "vin": []},
        {"status": {"confirmed": False}, "vout": [{"scriptpubkey_address": la, "value": 9_000_000}], "vin": []}]
    tb.cw.latest[la] = [{"chain": "litecoin", "key": None, "raw": 17_000_000}]
    _l, conf, _m = W.read_address(lrow)
    check("LTC: every output in a block counts (0.06 + 0.02), the mempool one does not",
          conf["litecoin:native"] == 8_000_000, conf)

    # ── receipts ────────────────────────────────────────────────────────
    cu = user("demo", 5)
    ci = B.create_invoice(sess(cu), {"plan": "monthly", "method": "card"})
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (600, 900), (240, 240, 240)).save(buf, "JPEG")
    B.upload_receipt(sess(cu), ci["id"], buf.getvalue())
    jd = B.jalali_text(gold_shop.today()).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
    tb.model_text = json.dumps({"is_bank_receipt": True, "transaction_success": True,
                                "amount": str(ci["pay_toman"] * 10), "amount_unit": "rial",
                                "destination_card": "603799******3515", "tracking_numbers": ["556677889900"],
                                "date_jalali": jd, "time": "23:58", "tamper_signs": [],
                                "ai_generated_signs": [], "confidence": 95, "summary": "رسید"})
    W.tick()
    check("the model is asked through the «چک رسید عیار» route", tb.last_purpose == "ayar_receipt")
    prompt = json.dumps(tb.last_body, ensure_ascii=False)
    check("…and is never told the amount or card to expect",
          str(ci["pay_toman"]) not in prompt and "3515" not in prompt)
    check("…and is taught that a tracked IBAN order can await final bank settlement",
          "destination_iban" in prompt and "settlement_status" in prompt
          and "پایا" in prompt and "THIS IS A NORMAL, VALID" in prompt
          and "رسید نهایی نیست" in prompt,
          prompt[:800])
    asked = tb.last_body["contents"][0]["parts"][0]["text"]
    check("…but IS told today, in both calendars (a real ۱۴۰۵ receipt was called «future»)",
          gold_shop.today() in asked and jd in asked, asked)
    gen = tb.last_body["generationConfig"]
    check("…and is told a clock a minute off is never a sign of editing",
          "status-bar clock" in prompt and "NEVER report as a sign" in prompt)
    check("thinking cannot eat the answer: low thinking, room for the JSON",
          gen.get("thinkingConfig", {}).get("thinkingLevel") == "low"
          and gen.get("maxOutputTokens", 0) >= 4000, gen)
    check("an exact receipt activates the shop", B.invoice_view(sess(cu), ci["id"])["status"] == "paid")
    auto = [(t, k) for _c, t, k in tb.sent if "خودکار تأیید شد" in t]
    check("Mohsen gets the photo and a card with «ابطال»",
          auto and any("ayb:rv:" in b["callback_data"] for row_ in auto[0][1] for b in row_)
          and any("<photo" in t for _c, t, _k in tb.sent), auto)
    rid = B.db().execute("SELECT id FROM bl_receipt WHERE invoice_id=?", (ci["id"],)).fetchone()["id"]
    W.handle_callback(tb, "ayb:rv:%d" % rid, 999, 999, "cq1", 7)
    check("somebody else's tap is refused", tb.answers[-1][2] is True
          and B.invoice_view(sess(cu), ci["id"])["status"] == "paid")
    W.handle_callback(tb, "ayb:rv:%d" % rid, 42, 42, "cq2", 7)
    check("Mohsen's «ابطال» takes the purchase back and edits his card",
          B.invoice_view(sess(cu), ci["id"])["status"] == "revoked"
          and gold_shop.user_row(cu)["plan"] == "demo" and "باطل" in tb.edits[-1][2])

    # an edited photo → queue → approve from Telegram
    eu = user("demo", 5)
    ei = B.create_invoice(sess(eu), {"plan": "monthly", "method": "card"})
    img = Image.new("RGB", (600, 900), (230, 230, 230))
    exif = img.getexif()
    exif[0x0131] = "Adobe Photoshop 25.0"
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    B.upload_receipt(sess(eu), ei["id"], buf.getvalue())
    tb.model_text = json.dumps({"is_bank_receipt": True, "transaction_success": True,
                                "amount": str(ei["pay_toman"]), "amount_unit": "toman",
                                "destination_card": "6037-99**-****-3515", "tracking_numbers": ["112233445566"],
                                "date_jalali": jd, "time": "23:58", "tamper_signs": [],
                                "ai_generated_signs": [], "confidence": 92})
    W.tick()
    rv = B.db().execute("SELECT * FROM bl_receipt WHERE invoice_id=?", (ei["id"],)).fetchone()
    check("a file saved by Photoshop goes to Mohsen even when the reading is clean",
          rv["status"] == "queued" and "Photoshop" in rv["reason"], dict(rv))
    queued = [(t, k) for _c, t, k in tb.sent if "نگاه تو را لازم دارد" in t]
    check("…with «تأیید» and «رد» buttons", queued and {b["callback_data"] for r_ in queued[-1][1] for b in r_}
          == {"ayb:ok:%d" % rv["id"], "ayb:no:%d" % rv["id"]}, queued)
    W.handle_callback(tb, "ayb:ok:%d" % rv["id"], 42, 42, "cq3", 9)
    check("«تأیید» activates the shop and leaves «ابطال» on the card",
          B.invoice_view(sess(eu), ei["id"])["status"] == "paid"
          and any("ayb:rv:" in b["callback_data"] for r_ in (tb.edits[-1][3] or []) for b in r_))

    # model down → retries, never paid key
    du = user("demo", 5)
    di = B.create_invoice(sess(du), {"plan": "monthly", "method": "card"})
    buf = io.BytesIO(); Image.new("RGB", (500, 800), (200, 210, 220)).save(buf, "PNG")
    B.upload_receipt(sess(du), di["id"], buf.getvalue())
    tb.model_error = "503 busy"
    W.tick()
    dr = B.db().execute("SELECT * FROM bl_receipt WHERE invoice_id=?", (di["id"],)).fetchone()
    check("a busy model is retried later", dr["status"] == "pending_ai" and dr["ai_attempts"] == 1
          and dr["ai_next_ts"] > time.time())
    tb.model_error = None
    check("the worker never asks for the prepaid key",
          "allow_paid" not in pathlib.Path(W.__file__).read_text())

    # ── retiring watched wallets ────────────────────────────────────────
    with B._tx() as c:
        c.execute("UPDATE bl_invoice SET watch_until_ts=1 WHERE method='crypto'")
    W._retire_watched_wallets(time.time())
    conn = tb.db()
    mons = [r["monitor_enabled"] for r in conn.execute("SELECT monitor_enabled FROM tg_wallets ORDER BY id")]
    conn.close()
    check("a week on, an address nobody funded stops being watched", mons and all(m == 0 for m in mons), mons)

    check("the worker beats", (B.meta_get("worker_beat", {}) or {}).get("at", 0) > time.time() - 60)
    print("\n%d failed" % len(FAILS) if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
