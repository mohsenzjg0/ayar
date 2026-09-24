#!/usr/bin/env python3
"""Send ONE real recovery email through Resend, to prove the wiring.

This is the only thing in the repository that talks to the live provider. It
exercises the exact production path — `gold_shop.send_otp_email` — so a pass
here means the key, the verified sender domain, the payload shape and the
retry ladder are all real, not mocked.

    RESEND_API_KEY=… python3 scripts/gold-otp-email-smoke.py you@example.com

or, against the deployed container (which already holds the key, and which
mounts this repository read-only at /host/opt/mohsen-app):

    docker exec mohsen-system python \
      /host/opt/mohsen-app/scripts/gold-otp-email-smoke.py you@example.com

It never touches the ledger: no database is opened, no challenge is minted,
and the six digits it sends belong to nothing. The key is read from the
environment and is never printed — not by this script and not by the module's
own log lines, which is itself part of what this checks.
"""
import os
import pathlib
import secrets
import sys
import tempfile

# Runs in two places with two different layouts: the repository on the host,
# and /app inside the container (where this file arrives through the
# read-only /host mount and its own parent is therefore the WRONG root).
for root in ("/app", str(pathlib.Path(__file__).resolve().parent.parent),
             "/opt/mohsen-app"):
    if os.path.exists(os.path.join(root, "gold_shop.py")):
        sys.path.insert(0, root)
        break
# A guard, not a need: nothing below opens a database, and if a future edit
# does, it will not be the shop's real one.
os.environ.setdefault("MOHSEN_BASE_DIR", tempfile.mkdtemp(prefix="otp-smoke-"))

import gold_shop as g  # noqa: E402


def main():
    if len(sys.argv) < 2:
        print("usage: gold-otp-email-smoke.py <recipient@example.com>")
        return 2
    dest = sys.argv[1].strip()
    if not g._resend_key():
        print("RESEND_API_KEY is not set in this environment.")
        return 2
    code = "".join(secrets.choice("0123456789") for _ in range(6))
    print("from:     %s" % g._email_from())
    print("to:       %s" % g._mask_email(dest))
    print("subject:  %s" % g._EMAIL_SUBJECT)
    result = g.send_otp_email(dest, code, ticket="smoke-" + secrets.token_hex(8))
    print("accepted: %s" % ("yes" if result else "no"))
    print("status:   %s" % result.get("status"))
    print("id:       %s" % (result.get("ref") or "-"))
    print("error:    %s" % (result.get("error") or "-"))
    print("attempts: %s   ms: %s" % (result.get("attempts"), result.get("ms")))
    return 0 if result else 1


if __name__ == "__main__":
    sys.exit(main())
