#!/usr/bin/env python3
"""Install the عیار release gateway from the repo into its own root-only home.

TWO TRAPS THIS DELIBERATELY AVOIDS
----------------------------------
1. **`enable --now` does nothing to a service that is already running.** The
   previous installer used it, so an install would report success while every
   request was still being answered by the old code. That cost a confusing half
   hour once. This one always restarts, and then proves the running process is
   serving the bytes that were just installed.
2. **Running from the repo.** The gateway is the component that decides what
   customers see, and the agent can write the repo. So the gateway runs from
   copies here, which the agent cannot reach.

    install-ayar-release.py --check    compare installed against repo
    install-ayar-release.py --install  copy, restart, verify
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIB = Path("/usr/local/lib/ayar-release")
STATE = Path("/var/lib/ayar-release")
ENV_FILE = Path("/etc/ayar-release.env")
UNIT = Path("/etc/systemd/system/ayar-release.service")
SERVICE = "ayar-release.service"

# Everything the gateway imports, directly or transitively.
MODULES = [
    "ayar_gate.py", "ayar_control.py", "ayar_queue.py", "ayar_lanes.py",
    "ayar_notify.py", "ayar_outbox.py", "ayar_publish.py", "ayar_releases.py",
    "ayar_features.json",
]
ASSETS = [
    ("public/ayar-centre.html", "public/ayar-centre.html"),
    ("public/ayar-service-worker.js", "public/ayar-service-worker.js"),
]
HOOKS = [("deploy/hooks/commit-msg", "commit-msg"),
         ("deploy/hooks/reference-transaction", "reference-transaction")]


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(args, check=True):
    p = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    if check and p.returncode != 0:
        raise SystemExit("%s failed:\n%s" % (" ".join(args), p.stdout))
    return p.stdout.strip()


def differences():
    out = []
    for name in MODULES:
        src, dst = REPO / name, LIB / name
        if not dst.exists():
            out.append((name, "missing"))
        elif sha(src) != sha(dst):
            out.append((name, "differs"))
    for src_rel, dst_rel in ASSETS:
        src, dst = REPO / src_rel, LIB / dst_rel
        if not dst.exists():
            out.append((src_rel, "missing"))
        elif sha(src) != sha(dst):
            out.append((src_rel, "differs"))
    if not UNIT.exists():
        out.append((str(UNIT), "missing"))
    elif sha(REPO / "deploy/ayar-release.service") != sha(UNIT):
        out.append((str(UNIT), "differs"))
    return out


def write_env(port):
    """Carry only what the gateway needs, and only from the main container.

    TELEGRAM_BOT_TOKEN is here because this file is 0600 root and the agent
    cannot read it — which is the whole reason the approval code is safe.
    """
    info = json.loads(run(["docker", "inspect", "mohsen-system"]))[0]
    live = dict(i.split("=", 1) for i in info["Config"]["Env"] if "=" in i)
    wanted = {
        "SESSION_SECRET": live.get("SESSION_SECRET") or live.get("APP_TOKEN", ""),
        "GOLD_ADMINS": live.get("GOLD_ADMINS", ""),
        "TELEGRAM_BOT_TOKEN": live.get("TELEGRAM_BOT_TOKEN", ""),
        "TELEGRAM_ADMIN_ID": live.get("TELEGRAM_ADMIN_ID", ""),
        "AYAR_STATE": str(STATE),
        "AYAR_REPO": str(REPO),
        "AYAR_LEDGER_DB": str(REPO / "data/gold-shop.sqlite"),
        "AYAR_TEST_HOSTS": os.environ.get("AYAR_TEST_HOSTS", "app.adaniamzo.com"),
        "AYAR_MAIN_PORT": "3000",
        "PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    }
    missing = [k for k in ("SESSION_SECRET", "GOLD_ADMINS") if not wanted[k]]
    if missing:
        raise SystemExit("محیط اصلی این‌ها را ندارد: %s" % ", ".join(missing))
    if not wanted["TELEGRAM_BOT_TOKEN"]:
        print("  ⚠️  TELEGRAM_BOT_TOKEN پیدا نشد — کد تأیید فرستاده نمی‌شود "
              "و انتشار عملاً ممکن نخواهد بود.")
    body = "".join("%s=%s\n" % (k, v) for k, v in wanted.items() if v != "")
    ENV_FILE.write_text(body, encoding="utf-8")
    ENV_FILE.chmod(0o600)
    os.chown(ENV_FILE, 0, 0)
    return wanted


def install(port, verify=True):
    LIB.mkdir(parents=True, exist_ok=True)
    (LIB / "public").mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)
    STATE.chmod(0o700)
    os.chown(STATE, 0, 0)

    print("== copying")
    for name in MODULES:
        shutil.copy2(REPO / name, LIB / name)
        print("   %s" % name)
    for src_rel, dst_rel in ASSETS:
        src = REPO / src_rel
        if src.exists():
            shutil.copy2(src, LIB / dst_rel)
            print("   %s" % src_rel)
    shutil.rmtree(LIB / "__pycache__", ignore_errors=True)
    LIB.chmod(0o755)

    print("== git hooks")
    hooks_dir = REPO / ".git/hooks"
    for src_rel, name in HOOKS:
        dst = hooks_dir / name
        shutil.copy2(REPO / src_rel, dst)
        dst.chmod(0o755)
        print("   %s" % name)

    print("== environment")
    write_env(port)
    print("   %s (0600 root)" % ENV_FILE)

    print("== unit")
    shutil.copy2(REPO / "deploy/ayar-release.service", UNIT)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", SERVICE], check=False)
    # ALWAYS restart. See the module docstring.
    run(["systemctl", "restart", SERVICE])
    print("   restarted %s" % SERVICE)

    if not verify:
        return 0
    print("== verify")
    for _ in range(30):
        time.sleep(0.5)
        state = run(["systemctl", "is-active", SERVICE], check=False)
        if state == "active":
            break
    else:
        raise SystemExit("سرویس بالا نیامد:\n" +
                         run(["journalctl", "-u", SERVICE, "-n", "40",
                              "--no-pager"], check=False))
    # Prove the process is answering, and that it is the code just installed.
    for _ in range(20):
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/" % port, headers={"Host": "ayardevelop.com"})
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read(200)
            break
        except Exception:
            time.sleep(0.5)
    else:
        print("   ⚠️ سرویس فعال است ولی به درخواست جواب نداد.")
    running = run(["systemctl", "show", "-p", "MainPID", "--value", SERVICE])
    try:
        exe = Path("/proc/%s/cwd" % running).resolve()
        if exe != LIB:
            print("   ⚠️ پروسه از %s اجرا می‌شود، نه %s" % (exe, LIB))
        else:
            print("   پروسه از %s اجرا می‌شود ✓" % LIB)
    except Exception:
        pass
    left = differences()
    print("   نصب‌شده با مخزن یکی است ✓" if not left
          else "   ⚠️ هنوز فرق دارند: %s" % left)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--port", type=int, default=3081)
    ap.add_argument("--no-verify", action="store_true")
    args = ap.parse_args()
    if args.check or not args.install:
        diff = differences()
        if not diff:
            print("نصب‌شده با مخزن یکی است.")
            return 0
        for name, why in diff:
            print("  %-42s %s" % (name, why))
        return 1
    return install(args.port, verify=not args.no_verify)


if __name__ == "__main__":
    sys.exit(main())
