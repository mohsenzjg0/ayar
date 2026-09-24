#!/usr/bin/env python3
"""Create or re-password the «عیار» admin account, from the server.

The console used to recognise Mohsen by the SYSTEM's admin session. That
cookie is bound to the main domain and cannot exist on `ayardevelop.com` —
and must not, because the entire point of that domain is that nothing of the
main system is reachable there. So the module has an admin of its own: an
ordinary gold account whose username is named in `GOLD_ADMINS`.

Public signup refuses those names — otherwise naming an admin who has no
account yet would simply hand the console to whoever registered it first —
which is exactly why this script exists. It is the only way that account is
created, and the key to it is already having the server.

Run it again with a new password and it is a password reset. It never touches
a ledger.

Run it INSIDE the container — that is not a convenience, it is the whole
correctness of it. `gold_shop` resolves its database from the environment, so
the same call from the host opens `data/gold-shop.sqlite` under the repo and
writes to a different file than the one the running app reads. (Asked another
way: a test that called `provision_admin()` from the host wrote its fixture
straight into the live ledger. That is how this note came to be here.)

`scripts/` is not baked into the image — the Dockerfile copies modules, not
tools — but deploy mounts the repo read-only, so the file is reachable there:

    docker exec -it mohsen-system \
        python /host/opt/mohsen-app/scripts/gold-admin-account.py NAME

The password is read from the terminal, never from an argument: an argument
would sit in the shell history and in `ps` for anyone on the box.
"""
import getpass
import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/opt/mohsen-app")

import gold_shop  # noqa: E402


def main():
    if len(sys.argv) < 2:
        print(__doc__.strip())
        return 2
    username = sys.argv[1]

    listed = username.strip().lower() in gold_shop.GOLD_ADMINS
    print("\n  حساب: %s" % username)
    print("  GOLD_ADMINS: %s"
          % (", ".join(sorted(gold_shop.GOLD_ADMINS)) or "— خالی —"))
    if not listed:
        # Said before the password is typed, not after: the account would be
        # created correctly and simply not be an admin, which is the kind of
        # success that wastes an afternoon.
        print("\n  ⚠ این نام در GOLD_ADMINS نیست، پس حساب ساخته می‌شود ولی"
              "\n    کنسول مدیریت را نخواهد داشت. اول GOLD_ADMINS را در"
              "\n    .env بگذار و دوباره deploy کن.\n")

    password = os.environ.get("GOLD_ADMIN_PASSWORD") or getpass.getpass(
        "  رمز تازه: ")
    if not password:
        print("  رمز خالی بود؛ کاری نشد.")
        return 1

    try:
        uid, existed = gold_shop.provision_admin(username, password)
    except gold_shop.GoldError as e:
        print("\n  ✗ %s\n" % e)
        return 1

    print("\n  ✓ %s (id=%s)%s\n"
          % ("رمز عوض شد" if existed else "حساب ساخته شد", uid,
             "" if listed else "  — ولی هنوز مدیر نیست، بالا را بخوان"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
