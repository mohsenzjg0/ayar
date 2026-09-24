"""«عیار» — Web Push, from the protocol up.

Part of the removable GOLD-SHOP-MODULE. One file, no third-party package, and
nothing here is imported by the rest of the system.

WHY THIS IS HAND-WRITTEN. `pywebpush` would be four lines, and it would drag
`http_ece`, `py-vapid`, `requests` and their transitive tree into an image that
is already carrying two crypto stacks. What it actually does is about eighty
lines of HMAC and one AES-GCM call, all of it on `cryptography`, which the
wallet already ships. So it lives here, in the module that can be deleted.

WHAT A BROWSER DEMANDS, in the order it checks it:

  1. **VAPID** (RFC 8292) — an ES256 JWT saying who is pushing, whose audience
     is the ORIGIN of the endpoint and nothing more of it. Sent beside the
     public key the browser was told to expect at subscribe time. Mismatch is
     a 403 with no useful body, which is why `public_key()` and the key that
     signs are read from the same row and never regenerated on a whim: a new
     keypair silently invalidates every subscription on earth.
  2. **aes128gcm** (RFC 8188 + RFC 8291) — the payload is encrypted TO the
     browser, with a key derived from its subscription keys and an ephemeral
     one of ours. The push service is a relay that cannot read the message,
     which is the entire reason a notification may carry a customer's name.
  3. **A user-visible notification.** `userVisibleOnly` is not advisory:
     Chrome shows «this site has been updated in the background» if a push
     arrives and no notification is displayed, and repeated offences cost the
     permission. The service worker must always show something.

Failure is not uniform and the difference matters:
  • 404/410 — the subscription is DEAD. Delete the row; a retry is a lie.
  • 400/403 — VAPID is wrong (clock skew, wrong key, bad audience). Keep it.
  • 413 — the payload is over the record size. Ours are short by construction.
  • 429 — slow down; the row is fine.
"""
import base64
import json
import os
import struct
import time
import urllib.error
import urllib.request

from urllib.parse import urlparse

import ayar_outbox

# `cryptography` ships in the image for the wallet stack; imported lazily so a
# machine without it still runs the shop with push simply unavailable rather
# than failing to import gold_shop at all.
_CRYPTO = None


def _crypto():
    global _CRYPTO
    if _CRYPTO is None:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        _CRYPTO = {"hashes": hashes, "serialization": serialization,
                   "ec": ec, "utils": utils, "AESGCM": AESGCM, "HKDF": HKDF}
    return _CRYPTO


def available():
    """True when this process can actually encrypt a push."""
    try:
        _crypto()
        return True
    except Exception:
        return False


class PushError(Exception):
    """A send that failed. `gone` means: stop keeping this subscription."""

    def __init__(self, message, status=0, gone=False):
        Exception.__init__(self, message)
        self.status = status
        self.gone = gone


# ── base64url, the way every field in this protocol is spelled ─────────────
# Browsers hand these over without padding and reject them with it, so both
# directions are handled in one place rather than at nine call sites.

def b64e(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64d(text):
    if isinstance(text, bytes):
        text = text.decode("ascii")
    text = str(text or "").strip()
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


# ══════════════════════════════════════════════════════════════════════════
# VAPID — the identity half
# ══════════════════════════════════════════════════════════════════════════

def generate_keys():
    """A fresh application-server keypair, as the two strings we store.

    The private half is the raw 32-byte scalar; the public half is the
    uncompressed 65-byte point, which is EXACTLY what the browser wants as
    `applicationServerKey`. Storing the public key rather than deriving it on
    every read is deliberate: it is the value a subscription was minted
    against, and a derivation bug would be indistinguishable from a hostile
    server.
    """
    c = _crypto()
    key = c["ec"].generate_private_key(c["ec"].SECP256R1())
    priv = key.private_numbers().private_value.to_bytes(32, "big")
    pub = key.public_key().public_bytes(
        c["serialization"].Encoding.X962,
        c["serialization"].PublicFormat.UncompressedPoint)
    return {"private": b64e(priv), "public": b64e(pub)}


def _load_private(priv_b64):
    c = _crypto()
    raw = b64d(priv_b64)
    if len(raw) != 32:
        raise PushError("کلید VAPID معتبر نیست.")
    return c["ec"].derive_private_key(int.from_bytes(raw, "big"),
                                      c["ec"].SECP256R1())


def vapid_header(endpoint, priv_b64, pub_b64, subject, now=None):
    """The `Authorization: vapid …` value for one endpoint.

    The audience is scheme+host and NOTHING else. Sending the full endpoint —
    the obvious thing to do — is rejected by FCM, and the rejection reads as a
    generic 401 with no hint, which is a bad afternoon.
    """
    c = _crypto()
    parts = urlparse(endpoint)
    if not parts.scheme or not parts.netloc:
        raise PushError("آدرس اشتراک اعلان معتبر نیست.")
    aud = "%s://%s" % (parts.scheme, parts.netloc)
    issued = int(now if now is not None else time.time())
    header = b64e(json.dumps({"typ": "JWT", "alg": "ES256"},
                             separators=(",", ":")).encode())
    # Twelve hours. The spec caps it at 24; half of that survives a device
    # whose clock is an hour out in either direction.
    claims = b64e(json.dumps({"aud": aud, "exp": issued + 12 * 3600,
                              "sub": subject or "mailto:admin@ayardevelop.com"},
                             separators=(",", ":")).encode())
    signing_input = (header + "." + claims).encode("ascii")
    key = _load_private(priv_b64)
    der = key.sign(signing_input, c["ec"].ECDSA(c["hashes"].SHA256()))
    r, s = c["utils"].decode_dss_signature(der)
    # JWS wants the raw pair, fixed width. DER is variable-length and a
    # leading zero byte here is the difference between a working push and a
    # 401 that appears only for one signature in two hundred and fifty.
    sig = b64e(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return "vapid t=%s.%s.%s, k=%s" % (header, claims, sig, pub_b64)


# ══════════════════════════════════════════════════════════════════════════
# aes128gcm — the secrecy half
# ══════════════════════════════════════════════════════════════════════════

# One record, and the payload always fits in it. 4096 is the size every push
# service accepts; the body is a title and a sentence, never a document.
_RECORD_SIZE = 4096
MAX_PAYLOAD = _RECORD_SIZE - 16 - 1 - 86   # tag, delimiter, header overhead


def _hkdf(salt, ikm, info, length):
    c = _crypto()
    return c["HKDF"](algorithm=c["hashes"].SHA256(), length=length,
                     salt=salt, info=info).derive(ikm)


def encrypt(payload, p256dh_b64, auth_b64, salt=None, server_key=None):
    """RFC 8291 §3.4 — one aes128gcm record addressed to one browser.

    `salt` and `server_key` are injectable ONLY so a test can reproduce a
    known vector; production always takes the random path.
    """
    c = _crypto()
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if len(payload) > MAX_PAYLOAD:
        raise PushError("متن اعلان برای ارسال روی گوشی بلند است.", 413)

    ua_public_raw = b64d(p256dh_b64)
    auth_secret = b64d(auth_b64)
    if len(ua_public_raw) != 65 or ua_public_raw[0] != 4:
        raise PushError("کلید اشتراک اعلان معتبر نیست.")
    if len(auth_secret) != 16:
        raise PushError("کلید احراز اشتراک اعلان معتبر نیست.")

    ua_public = c["ec"].EllipticCurvePublicKey.from_encoded_point(
        c["ec"].SECP256R1(), ua_public_raw)
    as_private = server_key or c["ec"].generate_private_key(c["ec"].SECP256R1())
    as_public_raw = as_private.public_key().public_bytes(
        c["serialization"].Encoding.X962,
        c["serialization"].PublicFormat.UncompressedPoint)

    shared = as_private.exchange(c["ec"].ECDH(), ua_public)
    salt = salt or os.urandom(16)

    # Two HKDFs, in this order. The first mixes the auth secret (which the
    # push service never sees) into the ECDH output; only then does the salt
    # that travels in the clear get involved. Swapping them still produces
    # bytes, and the browser silently drops every message.
    ikm = _hkdf(auth_secret,
                shared,
                b"WebPush: info\x00" + ua_public_raw + as_public_raw,
                32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)

    # 0x02 is «last record». 0x01 would tell the browser to wait for a
    # continuation that is never coming.
    ciphertext = c["AESGCM"](cek).encrypt(nonce, payload + b"\x02", None)
    return (salt + struct.pack("!L", _RECORD_SIZE)
            + bytes([len(as_public_raw)]) + as_public_raw + ciphertext)


def decrypt(body, ua_private, auth_b64):
    """The browser's half of the above. Exists so the tests can prove the
    round trip rather than assert that some bytes were produced."""
    c = _crypto()
    salt, body_rest = body[:16], body[16:]
    idlen = body_rest[4]
    as_public_raw = body_rest[5:5 + idlen]
    ciphertext = body_rest[5 + idlen:]
    as_public = c["ec"].EllipticCurvePublicKey.from_encoded_point(
        c["ec"].SECP256R1(), as_public_raw)
    ua_public_raw = ua_private.public_key().public_bytes(
        c["serialization"].Encoding.X962,
        c["serialization"].PublicFormat.UncompressedPoint)
    shared = ua_private.exchange(c["ec"].ECDH(), as_public)
    ikm = _hkdf(b64d(auth_b64), shared,
                b"WebPush: info\x00" + ua_public_raw + as_public_raw, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plain = c["AESGCM"](cek).decrypt(nonce, ciphertext, None)
    return plain.rstrip(b"\x02")


# ══════════════════════════════════════════════════════════════════════════
# The send
# ══════════════════════════════════════════════════════════════════════════

#: Swapped by the tests. Production leaves it alone.
TRANSPORT = None


def _http_post(url, body, headers, timeout):
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()[:400]


def send(subscription, payload, keys, subject="", ttl=86400,
         urgency="normal", timeout=10.0):
    """Deliver one notification to one subscription.

    `subscription` is the browser's own object: {endpoint, keys:{p256dh,auth}}.
    Returns the push service's status code; raises PushError otherwise.
    """
    endpoint = str((subscription or {}).get("endpoint") or "")
    sub_keys = (subscription or {}).get("keys") or {}
    p256dh = sub_keys.get("p256dh") or (subscription or {}).get("p256dh")
    auth = sub_keys.get("auth") or (subscription or {}).get("auth")
    if not endpoint or not p256dh or not auth:
        raise PushError("اشتراک اعلان ناقص است.", gone=True)

    if isinstance(payload, (dict, list)):
        payload = json.dumps(payload, ensure_ascii=False)

    # The test lane files the notification and reports it delivered. Caught
    # HERE rather than at the transport so the lane needs no VAPID keypair at
    # all: signing happens two lines down, and a credential the test container
    # never receives is a credential that cannot leak from it. 201 is what a
    # push service returns on success, so the caller's path is unchanged.
    if ayar_outbox.capture("push", to=endpoint[:120], subject="اعلان",
                           body=payload, meta={"ttl": ttl, "urgency": urgency}):
        return 201

    body = encrypt(payload, p256dh, auth)
    headers = {
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(body)),
        "TTL": str(int(ttl)),
        "Urgency": urgency,
        "Authorization": vapid_header(endpoint, keys["private"],
                                      keys["public"], subject),
    }
    post = TRANSPORT or _http_post
    try:
        status, _ = post(endpoint, body, headers, timeout)
    except urllib.error.HTTPError as exc:
        status = exc.code
        detail = ""
        try:
            detail = exc.read()[:200].decode("utf-8", "replace")
        except Exception:
            pass
        # 404 and 410 are the only two that mean «this endpoint will never
        # work again». Everything else is about this attempt.
        raise PushError(detail or ("HTTP %d" % status), status,
                        gone=status in (404, 410))
    except Exception as exc:
        raise PushError(type(exc).__name__ + ": " + str(exc)[:120], 0)
    if status in (404, 410):
        raise PushError("HTTP %d" % status, status, gone=True)
    if status >= 400:
        raise PushError("HTTP %d" % status, status)
    return status
