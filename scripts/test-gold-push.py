#!/usr/bin/env python3
"""«عیار» — اعلان روی گوشی (Web Push) and the nightly reminder.

FOUR THINGS ARE WORTH TESTING HERE AND THE REST IS DECORATION:

  1. **The bytes.** A push that is encrypted wrongly is not an error anywhere:
     the push service accepts it, the phone drops it, and nothing on either
     side says a word. So the encryption is checked against the RFC 8291 §5
     test vector — the same input must produce the same 155 bytes — and the
     VAPID signature is verified with the public key it claims.
  2. **The switches.** «در حالت پیشفرض باید برای همه فعال باشه» is a promise
     about accounts that have no row in the preferences table at all.
  3. **The clock.** The reminder is a Tehran clock, a catch-up window and a
     once-a-night mark. Every one of those has a way of being wrong that only
     shows up at 3 a.m. once.
  4. **What must never leave the server.** A push endpoint is a capability:
     anyone holding it can buzz that phone. It is never in an API answer.

Run: python3 scripts/test-gold-push.py
"""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def fake_browser():
    """A subscription exactly as a browser hands it over."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    import gold_push as gp
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = gp.b64e(priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint))
    return priv, {"p256dh": pub, "auth": gp.b64e(os.urandom(16))}


# ══════════════════════════════════════════════════════════════════════════
# Part 1 — the protocol, straight against gold_push
# ══════════════════════════════════════════════════════════════════════════
def test_protocol():
    print("\n── رمزنگاری و امضا ──────────────────────────────────────────")
    import gold_push as gp
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    check("این نصب می‌تواند اعلان رمز کند", gp.available())

    # RFC 8291 §5. Fixed inputs, fixed output — the one assertion that can
    # tell «encrypted» from «encrypted the way a browser can read».
    ua_priv = ec.derive_private_key(
        int.from_bytes(gp.b64d("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"),
                       "big"), ec.SECP256R1())
    as_priv = ec.derive_private_key(
        int.from_bytes(gp.b64d("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
                       "big"), ec.SECP256R1())
    ua_pub = gp.b64e(ua_priv.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint))
    expect = ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
              "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
              "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")
    got = gp.b64e(gp.encrypt(b"When I grow up, I want to be a watermelon",
                             ua_pub, "BTBZMqHH6r4Tts7J_aSIgg",
                             salt=gp.b64d("DGv6ra1nlYgDCS1FRnbzlw"),
                             server_key=as_priv))
    check("خروجی aes128gcm دقیقاً برابر نمونهٔ رسمی RFC 8291 است",
          got == expect, got[:60])

    # And the same thing said the other way: whatever we produce, a browser
    # holding the private half gets the original back.
    priv, keys = fake_browser()
    msg = json.dumps({"title": "دفتر امروز", "body": "تراکنش‌ها را ثبت کن"},
                     ensure_ascii=False)
    body = gp.encrypt(msg, keys["p256dh"], keys["auth"])
    check("پیام فارسی رمز و دوباره باز می‌شود",
          gp.decrypt(body, priv, keys["auth"]).decode("utf-8") == msg)
    check("هدر رکورد ۸۶ بایت است",
          len(body) == 86 + len(msg.encode("utf-8")) + 1 + 16, len(body))

    check("متن بلندتر از ظرفیت یک رکورد رد می‌شود",
          _raises(gp.PushError, gp.encrypt, "x" * (gp.MAX_PAYLOAD + 1),
                  keys["p256dh"], keys["auth"]))
    check("کلید ناقص دستگاه رد می‌شود",
          _raises(gp.PushError, gp.encrypt, "x", "AAAA", keys["auth"]))

    # VAPID: the audience is the ORIGIN, and the signature verifies.
    vk = gp.generate_keys()
    head = gp.vapid_header("https://fcm.googleapis.com/fcm/send/abc?k=1",
                           vk["private"], vk["public"], "mailto:a@b.c")
    token = head.split("t=", 1)[1].split(",")[0].strip()
    kpart = head.split("k=", 1)[1].strip()
    h, c, sig = token.split(".")
    claims = json.loads(gp.b64d(c))
    check("مخاطب امضا فقط دامنهٔ سرویس است",
          claims["aud"] == "https://fcm.googleapis.com", claims["aud"])
    check("کلید عمومی همان چیزی است که ذخیره شده", kpart == vk["public"])
    check("انقضا کمتر از ۲۴ ساعت است",
          0 < claims["exp"] - int(__import__("time").time()) <= 24 * 3600)
    raw = gp.b64d(sig)
    check("امضا ۶۴ بایت خام است (نه DER)", len(raw) == 64, len(raw))
    pub = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), gp.b64d(vk["public"]))
    der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"),
                                     int.from_bytes(raw[32:], "big"))
    ok = True
    try:
        pub.verify(der, (h + "." + c).encode(), ec.ECDSA(hashes.SHA256()))
    except Exception as e:
        ok = e
    check("امضای ES256 با کلید عمومی تأیید می‌شود", ok is True, ok)
    check("آدرس بی‌معنی امضا نمی‌شود",
          _raises(gp.PushError, gp.vapid_header, "not-a-url",
                  vk["private"], vk["public"], ""))


def _raises(exc, fn, *a, **kw):
    try:
        fn(*a, **kw)
        return False
    except exc:
        return True
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════════════════
# Part 2 — the module: devices, switches, fan-out
# ══════════════════════════════════════════════════════════════════════════
class Recorder(object):
    """Stands in for every push service on earth."""

    def __init__(self):
        self.calls = []
        self.status = 201

    def __call__(self, url, body, headers, timeout):
        self.calls.append({"url": url, "body": body, "headers": headers})
        if callable(self.status):
            return self.status(url), b""
        return self.status, b""


def test_module():
    print("\n── دستگاه‌ها، کلیدها و پخش ───────────────────────────────────")
    os.environ["MOHSEN_BASE_DIR"] = tempfile.mkdtemp(prefix="gold-push-mod-")
    for mod in ("gold_shop", "gold_push"):
        sys.modules.pop(mod, None)
    import gold_shop as g
    import gold_push as gp
    g.db()

    rec = Recorder()
    gp.TRANSPORT = rec

    keys = g._vapid_keys()
    check("کلید VAPID یک بار ساخته می‌شود و همان می‌ماند",
          g._vapid_keys()["public"] == keys["public"])
    check("کلید عمومی ۶۵ بایت است", len(gp.b64d(g.vapid_public_key())) == 65)

    uid = g.admin_create_user({"username": "shopa", "password": "x" * 10})
    uid2 = g.admin_create_user({"username": "shopb", "password": "x" * 10})

    check("پیش‌فرض هر دو کلید روشن است",
          g.push_prefs(uid) == {"push_on": True, "daily_on": True})
    check("حساب بدون هیچ ردیفی هم روشن است",
          g.push_prefs(99999) == {"push_on": True, "daily_on": True})

    _, k1 = fake_browser()
    _, k2 = fake_browser()
    g.save_push_subscription(uid, {"endpoint": "https://push.example.com/a",
                                   "keys": k1}, "Pixel")
    g.save_push_subscription(uid, {"endpoint": "https://push.example.com/b",
                                   "keys": k2}, "Laptop")
    check("دو دستگاه برای یک نفر ثبت می‌شود",
          g.push_status(uid)["devices"] == 2)
    g.save_push_subscription(uid, {"endpoint": "https://push.example.com/a",
                                   "keys": k1}, "Pixel 9")
    check("همان آدرس دوباره، ردیف تازه نمی‌سازد",
          g.push_status(uid)["devices"] == 2)
    check("آدرس اشتراک هرگز در جواب API نیست",
          all(d["endpoint"] == "" for d in g.push_status(uid)["device_list"]))
    check("هر دستگاه یک شناسهٔ کوتاه دارد",
          len({d["ref"] for d in g.push_status(uid)["device_list"]}) == 2)

    for bad in ("http://push.example.com/x", "https://127.0.0.1/x",
                "https://localhost/x", "file:///etc/passwd",
                "https://[::1]/x", "https://10.0.0.5/x", ""):
        if not check("آدرس نامعتبر رد می‌شود: " + (bad or "(خالی)"),
                     _raises(g.GoldError, g.save_push_subscription, uid,
                             {"endpoint": bad, "keys": k1})):
            break

    # The device ceiling, and WHICH one it drops.
    for i in range(20):
        g.save_push_subscription(
            uid2, {"endpoint": "https://push.example.com/n%d" % i,
                   "keys": k1}, "d%d" % i)
    check("سقف دستگاه هر نفر رعایت می‌شود",
          g.push_status(uid2)["devices"] == g._PUSH_MAX_DEVICES,
          g.push_status(uid2)["devices"])

    # ── fan-out through send_notification ─────────────────────────────────
    admin = {"owner": g.ADMIN_OWNER, "admin": True, "kind": "admin"}
    rec.calls = []
    out = g.send_notification(admin, {"title": "بی‌صدا", "body": "متن",
                                      "mode": "silent"})
    g.push_settled(5)
    check("اعلان بی‌صدا هیچ پوشی نمی‌فرستد",
          out["push_devices"] == 0 and not rec.calls, len(rec.calls))

    rec.calls = []
    out = g.send_notification(admin, {"title": "روی گوشی", "body": "متن",
                                      "mode": "push"})
    g.push_settled(5)
    check("اعلان «نوتیف گوشی» به همهٔ دستگاه‌ها می‌رود",
          out["push_devices"] == len(rec.calls) == 2 + g._PUSH_MAX_DEVICES,
          (out["push_devices"], len(rec.calls)))
    check("هر درخواست هدر VAPID و aes128gcm دارد",
          all(c["headers"]["Authorization"].startswith("vapid t=")
              and c["headers"]["Content-Encoding"] == "aes128gcm"
              for c in rec.calls))
    check("اعلان push در مرکز اعلانات هم ثبت شده است",
          any(n["title"] == "روی گوشی" for n in g.get_notifications(uid)))
    check("اعلان push جلوی کاربر باز نمی‌شود",
          not any(n["title"] == "روی گوشی"
                  for n in g.get_prominent_unread_notifications(uid)))

    rec.calls = []
    g.send_notification(admin, {"title": "هردو", "body": "متن",
                                "mode": "push_loud"})
    g.push_settled(5)
    check("حالت «گوشی + نمایشی» هم پوش می‌فرستد هم نمایشی است",
          len(rec.calls) > 0 and any(
              n["title"] == "هردو"
              for n in g.get_prominent_unread_notifications(uid)))

    long = "الف " * 200
    cut = g._push_payload("t", long)
    check("متن بلند برای صفحهٔ قفل کوتاه می‌شود و «…» می‌گیرد",
          len(cut["body"]) == g._PUSH_BODY_MAX and cut["body"].endswith("…"),
          len(cut["body"]))
    check("ولی متن کوتاه دست‌نخورده می‌ماند",
          g._push_payload("t", "سلام")["body"] == "سلام")
    check("و بستهٔ اعلان زیر سقف یک رکورد می‌ماند",
          len(json.dumps(cut, ensure_ascii=False).encode("utf-8"))
          < gp.MAX_PAYLOAD,
          len(json.dumps(cut, ensure_ascii=False).encode("utf-8")))

    check("حالت ناشناخته به بی‌صداترین حالت می‌افتد",
          g._notif_mode("خرگوش") == "silent"
          and g._notif_mode("PUSH") == "push"
          and g._notif_mode("prominent") == "prominent")

    # ── the switches actually silence ─────────────────────────────────────
    g.set_push_prefs(uid, {"push_on": False})
    rec.calls = []
    g.send_notification(admin, {"title": "ساکت", "body": "متن", "mode": "push",
                                "audience": "selected", "recipients": [uid]})
    g.push_settled(5)
    check("کسی که اعلان گوشی را خاموش کرده پوش نمی‌گیرد", not rec.calls,
          len(rec.calls))
    check("ولی همان اعلان در مرکز اعلاناتش هست",
          any(n["title"] == "ساکت" for n in g.get_notifications(uid)))
    g.set_push_prefs(uid, {"push_on": True})

    # ── a dead endpoint is forgotten, a broken one is not ────────────────
    before = g.push_status(uid)["devices"]
    rec.status = lambda url: 410 if url.endswith("/a") else 201
    g.push_to_users([uid], g._push_payload("x", "y"))
    g.push_settled(5)
    check("آدرس مرده (۴۱۰) پاک می‌شود",
          g.push_status(uid)["devices"] == before - 1,
          g.push_status(uid)["devices"])
    rec.status = lambda url: 500
    g.push_to_users([uid], g._push_payload("x", "y"))
    g.push_settled(5)
    st = g.push_status(uid)
    check("خطای گذرا (۵۰۰) دستگاه را پاک نمی‌کند", st["devices"] == before - 1)
    check("ولی خطا روی همان ردیف نوشته می‌شود",
          any(d["fails"] > 0 and d["last_error"] for d in st["device_list"]))
    rec.status = 201

    # ── the endpoint survives being handed to another account ─────────────
    g.save_push_subscription(uid2, {"endpoint": "https://push.example.com/b",
                                    "keys": k2}, "Laptop")
    owners = {d["ref"] for d in g.push_status(uid)["device_list"]}
    check("یک دستگاه فقط برای یک حساب می‌ماند",
          len(owners) == g.push_status(uid)["devices"])
    return g, gp, rec, uid, uid2


# ══════════════════════════════════════════════════════════════════════════
# Part 3 — the nightly reminder
# ══════════════════════════════════════════════════════════════════════════
def test_reminder(g, gp, rec, uid, uid2):
    print("\n── یادآوری شبانه ─────────────────────────────────────────────")
    admin = {"owner": g.ADMIN_OWNER, "admin": True, "kind": "admin"}
    # The fan-out section above deliberately kills endpoints (a 410, a device
    # handed to another account), so this section starts by putting a phone
    # back in each hand rather than inheriting whatever survived.
    _, kr = fake_browser()
    g.save_push_subscription(uid, {"endpoint": "https://push.example.com/r1",
                                   "keys": kr}, "Pixel")
    g.save_push_subscription(uid2, {"endpoint": "https://push.example.com/r2",
                                    "keys": kr}, "Pixel")
    g.set_push_prefs(uid, {"push_on": True, "daily_on": True})
    g.set_push_prefs(uid2, {"push_on": True, "daily_on": True})

    cfg = g.reminder_config()
    check("پیش‌فرض روشن است و ساعت ۲۲:۰۰", cfg["enabled"] and cfg["at"] == "22:00",
          cfg["at"])
    check("متن پیش‌فرض دربارهٔ ثبت تراکنش امروز است",
          "تراکنش" in cfg["body"] and "امروز" in cfg["body"])

    tz = g.TEHRAN_TZ
    day = datetime(2026, 9, 5, tzinfo=tz)
    fresh = dict(cfg, last_day="")
    check("قبل از ساعت مقرر، موعد نیست",
          not g._reminder_due(fresh, day.replace(hour=21, minute=59)))
    check("سرِ ساعت، موعد است",
          g._reminder_due(fresh, day.replace(hour=22, minute=0)))
    check("تا دو ساعت بعد هم جبران می‌شود",
          g._reminder_due(fresh, day.replace(hour=23, minute=59)))
    check("نیمه‌شب دیگر نه — کسی را از خواب بیدار نمی‌کند",
          not g._reminder_due(fresh, day.replace(hour=0, minute=30)))
    check("همان شب دو بار فرستاده نمی‌شود",
          not g._reminder_due(dict(cfg, last_day="2026-09-05"),
                              day.replace(hour=22, minute=30)))
    check("خاموش یعنی خاموش",
          not g._reminder_due(dict(fresh, enabled=False),
                              day.replace(hour=22, minute=1)))

    # settings validation
    check("ساعت بی‌معنی رد می‌شود",
          _raises(g.GoldError, g.set_reminder_config, admin, {"at": "99:99"}))
    check("ساعت بدون رقم رد می‌شود",
          _raises(g.GoldError, g.set_reminder_config, admin, {"at": "شب:صبح"}))
    check("متن خالی رد می‌شود",
          _raises(g.GoldError, g.set_reminder_config, admin, {"body": "  "}))
    saved = g.set_reminder_config(admin, {"at": "۲۱:۳۰", "title": "دفترت"})
    check("ساعت با رقم فارسی هم ذخیره می‌شود",
          saved["at"] == "21:30" and saved["title"] == "دفترت", saved["at"])
    check("ویرایش ساعت متن را دست نمی‌زند", saved["body"] == cfg["body"])
    g.set_reminder_config(admin, {"at": "22:00"})

    check("کاربر عادی نمی‌تواند یادآوری همه را عوض کند",
          _raises(g.GoldError, g.set_reminder_config,
                  {"owner": uid2, "admin": False, "username": "shopb"},
                  {"enabled": False}))
    # The console is granted by NAME. Being row 1 of gs_user is not a name —
    # on a fresh ledger it is simply the first shop that signed up.
    check("حساب شمارهٔ ۱ به‌خاطر شماره‌اش کنسول اعلان ندارد",
          uid == 1 and not g.can_send_notifications(
              {"owner": uid, "admin": False, "username": "shopa"}), uid)
    check("alibros با نامش کنسول اعلان را دارد",
          g.can_send_notifications({"owner": uid2, "admin": False,
                                    "username": "alibros"}))

    # the run itself
    rec.calls = []
    g.set_push_prefs(uid2, {"daily_on": False})
    reached = {int(r["user_id"])
               for r in g._push_rows_for(g.reminder_audience(), daily=True)}
    check("کسی که یادآوری شبانه را خاموش کرده در گیرنده‌ها نیست",
          uid in reached and uid2 not in reached, sorted(reached))
    out = g.run_daily_reminder(now=datetime(2026, 9, 6, 22, 5, tzinfo=tz))
    g.push_settled(5)
    check("سرِ ساعت واقعاً می‌رود", out["sent"] and out["devices"] > 0, out)
    sent_users = out["users"]
    again = g.run_daily_reminder(now=datetime(2026, 9, 6, 22, 40, tzinfo=tz))
    check("بار دوم همان شب کاری نمی‌کند", not again["sent"]
          and again["reason"] == "not-due", again)
    # The title is whatever the admin last saved, not the factory one — the
    # settings section above deliberately changed it.
    title_now = g.reminder_config()["title"]
    check("یادآوری در مرکز اعلانات هم ثبت شده",
          any(n["title"] == title_now for n in g.get_notifications(uid)),
          (title_now, sent_users))
    check("و فرستنده‌اش «یادآوری خودکار» است، نه یک آدم",
          any(n["sender_name"] == "یادآوری خودکار"
              for n in g.get_notifications(uid)))
    cfg2 = g.reminder_config()
    check("آخرین اجرا ثبت شده است",
          cfg2["last_day"] == "2026-09-06" and cfg2["last_devices"] > 0, cfg2)

    # nobody subscribed → nothing written at all
    rows_before = len(g.get_notifications(uid))
    g.set_push_prefs(uid, {"push_on": False})
    g.set_push_prefs(g.ADMIN_OWNER, {"push_on": False})
    out3 = g.run_daily_reminder(now=datetime(2026, 9, 7, 22, 5, tzinfo=tz))
    check("وقتی هیچ دستگاهی نیست، هیچ ردیفی هم نوشته نمی‌شود",
          not out3["sent"] and out3["reason"] == "no-devices"
          and len(g.get_notifications(uid)) == rows_before, out3)
    check("و آن شب «انجام‌شده» علامت نمی‌خورد",
          g.reminder_config()["last_day"] == "2026-09-06")
    g.set_push_prefs(uid, {"push_on": True})
    g.set_push_prefs(g.ADMIN_OWNER, {"push_on": True})

    # «فقط برای خودم» ignores both the clock and the switches
    g.set_push_prefs(uid, {"daily_on": False})
    rec.calls = []
    out4 = g.run_daily_reminder(now=datetime(2026, 9, 8, 9, 0, tzinfo=tz),
                                force=True, only=uid)
    g.push_settled(5)
    check("«فقط برای خودم» ساعت و کلیدها را نادیده می‌گیرد",
          out4["sent"] and out4["users"] == 1, out4)
    check("و آن شب را مصرف نمی‌کند",
          g.reminder_config()["last_day"] == "2026-09-06")
    g.set_push_prefs(uid, {"daily_on": True})

    # ── one live reminder at a time ───────────────────────────────────────
    g.run_daily_reminder(force=True)
    g.run_daily_reminder(force=True)
    g.push_settled(5)
    live = [n for n in g.get_notifications(uid)
            if n["sender_name"] == "یادآوری خودکار"]
    check("چند شب پشت سر هم فقط یک کارت زنده می‌گذارند", len(live) == 1,
          len(live))
    check("و همان کارت خوانده‌نشده است", live and not live[0]["read_at"])
    check("یادآوری خودکار در گزارش ارسال‌های مدیر نمی‌آید",
          not any(x["sender_name"] == "یادآوری خودکار"
                  for x in g.admin_notifications(admin)))
    check("ولی اعلان‌های واقعی مدیر همچنان در گزارش هستند",
          any(x["title"] == "روی گوشی" for x in g.admin_notifications(admin)))

    # ── the thread that carries it ────────────────────────────────────────
    os.environ["GOLD_REMINDER_OFF"] = "1"
    check("با کلید خاموشِ محیط، زمان‌بند اصلاً بالا نمی‌آید",
          g.start_reminder_scheduler() is False)
    os.environ.pop("GOLD_REMINDER_OFF", None)
    check("وگرنه یک ریسمان پس‌زمینه می‌سازد", g.start_reminder_scheduler())
    check("و ریسمان زنده است و daemon", g._REMINDER_THREAD.is_alive()
          and g._REMINDER_THREAD.daemon)
    check("صدا زدن دوباره، ریسمان دوم نمی‌سازد",
          g.start_reminder_scheduler() is False)

    # skip_active
    g.set_reminder_config(admin, {"skip_active": True})
    cust = g.save_customer(uid, {"name": "مشتری"})
    # دریافت و پرداخت پول name the account they went through now.
    g.add_txn(uid, {"kind": "money_in", "customer_id": cust,
                    "bank_id": g.ensure_cash_box(uid),
                    "total": 1000, "day": g.today()})
    audience = g.reminder_audience()
    wrote = g._wrote_today(audience, g.today())
    check("کسی که امروز کار کرده شناخته می‌شود", uid in wrote, sorted(wrote))
    check("و کسی که کار نکرده در فهرست نیست", uid2 not in wrote)
    g.set_reminder_config(admin, {"skip_active": False})


# ══════════════════════════════════════════════════════════════════════════
# Part 4 — the HTTP surface
# ══════════════════════════════════════════════════════════════════════════
def test_http():
    print("\n── مسیرهای HTTP ──────────────────────────────────────────────")
    from _test_server_harness import IsolatedServer, post_as
    import urllib.request
    import http.cookiejar

    with IsolatedServer() as srv:
        srv.login()
        base = srv.base_url

        # A shop of its own, with its own jar — the admin's CSRF token is
        # worthless in it (see GOLD-SHOP CSRF, gold-csrf-broke-the-harness).
        # Account #1 once got the notification console for its row number
        # alone; it no longer does, but an «ordinary user» fixture that is
        # not account #1 keeps this test honest either way.
        srv.post("/api/gold/admin/user/create",
                 {"username": "first", "password": "abcdefgh12",
                  "email": "first@shop.example", "phone": "09120000031"})
        r = srv.post("/api/gold/admin/user/create",
                     {"username": "sara", "password": "abcdefgh12",
                      "email": "sara@shop.example", "phone": "09120000032"})
        uid = r.get("id")
        check("حساب تست ساخته شد", bool(uid) and uid != 1, r)

        jar = http.cookiejar.CookieJar()
        user = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))
        # By address, not by name: only a GOLD_ADMINS name still signs in as
        # one, so an account with no email had no way in at all.
        r = post_as(user, base, "/api/gold/auth/login",
                    {"username": "sara@shop.example", "password": "abcdefgh12"})
        check("کاربر وارد شد", r.get("ok"), r)

        def user_state():
            with user.open(base + "/api/gold/state") as resp:
                return json.loads(resp.read()).get("state") or {}

        st = user_state()
        push = (st.get("notifications") or {}).get("push") or {}
        check("کلید عمومی در state هست", len(push.get("vapid") or "") > 80)
        check("پیش‌فرض هر دو کلید روشن است",
              push.get("prefs") == {"push_on": True, "daily_on": True}, push)
        check("هنوز هیچ دستگاهی ثبت نشده", push.get("devices") == 0)

        _, keys = fake_browser()
        sub = {"endpoint": "https://push.invalid/one", "keys": keys}
        r = post_as(user, base, "/api/gold/push/subscribe", sub)
        check("ثبت دستگاه جواب می‌دهد",
              r.get("ok") and r["push"]["devices"] == 1, r)
        check("جواب هیچ آدرس اشتراکی ندارد",
              all(d["endpoint"] == "" for d in r["push"]["device_list"]))

        r = post_as(user, base, "/api/gold/push/subscribe",
                    {"endpoint": "http://push.invalid/x", "keys": keys})
        check("سرور آدرس غیر HTTPS را رد می‌کند", not r.get("ok"), r)

        r = post_as(user, base, "/api/gold/push/prefs", {"daily_on": False})
        check("کلید یادآوری ذخیره می‌شود",
              r.get("ok") and r["push"]["prefs"]["daily_on"] is False, r)

        r = post_as(user, base, "/api/gold/push/test", {})
        check("اعلان آزمایشی برای خود کاربر می‌رود",
              r.get("ok") and r.get("devices") == 1, r)

        r = post_as(user, base, "/api/gold/notifications/reminder",
                    {"enabled": False})
        check("کاربر عادی به تنظیم یادآوری همگانی دسترسی ندارد",
              not r.get("ok"), r)

        r = srv.post("/api/gold/notifications/reminder",
                     {"at": "21:15", "title": "شب به خیر"})
        check("مدیر ساعت و متن یادآوری را عوض می‌کند",
              r.get("ok") and r["reminder"]["at"] == "21:15", r)
        st = srv.get("/api/gold/state").get("state") or {}
        check("تنظیم یادآوری در state مدیر دیده می‌شود",
              (st.get("reminder") or {}).get("at") == "21:15",
              st.get("reminder"))
        check("و در state کاربر عادی نیست", "reminder" not in user_state())

        # mode=push through the real route
        r = srv.post("/api/gold/notifications/send",
                     {"title": "خبر", "body": "متن", "mode": "push"})
        check("ارسال با حالت push پذیرفته می‌شود",
              r.get("ok") and r["notification"]["mode"] == "push", r)
        check("و تعداد دستگاه‌ها گزارش می‌شود",
              r["notification"]["push_devices"] >= 1, r)

        # «حذف این دستگاه» from the list — by row id, and only my own row.
        r = post_as(user, base, "/api/gold/push/subscribe",
                    {"endpoint": "https://push.invalid/two", "keys": keys})
        ids = [d["id"] for d in r["push"]["device_list"]]
        check("دستگاه دوم هم ثبت شد", len(ids) == 2, r["push"]["devices"])
        r = srv.post("/api/gold/push/subscribe",
                     {"endpoint": "https://push.invalid/admin", "keys": keys})
        admin_id = r["push"]["device_list"][0]["id"]
        r = post_as(user, base, "/api/gold/push/forget", {"id": admin_id})
        check("کاربر نمی‌تواند دستگاه یک نفر دیگر را حذف کند",
              r.get("ok") and r["push"]["devices"] == 2, r)
        check("و آن دستگاه هنوز مالِ صاحبش است",
              (srv.get("/api/gold/state")["state"]["notifications"]["push"]
               ["devices"]) == 1)
        r = post_as(user, base, "/api/gold/push/forget", {"id": ids[0]})
        check("ولی دستگاه خودش را حذف می‌کند",
              r.get("ok") and r["push"]["devices"] == 1, r)

        r = post_as(user, base, "/api/gold/push/unsubscribe",
                    {"endpoint": "https://push.invalid/one"})
        check("حذف با آدرس اشتراک هم کار می‌کند",
              r.get("ok") and r["push"]["devices"] == 0, r)

        # anonymous
        anon = urllib.request.build_opener()
        r = post_as(anon, base, "/api/gold/push/subscribe", sub)
        check("بدون ورود، ثبت دستگاه ممکن نیست", not r.get("ok"), r)

        # isolation: the module's tables stay in its own file
        main = sqlite3.connect("file:%s?mode=ro" % srv.db_path, uri=True)
        names = {r[0] for r in main.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        main.close()
        check("هیچ جدول push در پایگاه‌دادهٔ اصلی ساخته نمی‌شود",
              not any(n.startswith("gs_") for n in names),
              [n for n in names if n.startswith("gs_")])


def main():
    test_protocol()
    ctx = test_module()
    test_reminder(*ctx)
    test_http()
    print("\n" + "═" * 62)
    print("  ✓ %d   ✗ %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for name in FAIL:
            print("    ✗ " + name)
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
