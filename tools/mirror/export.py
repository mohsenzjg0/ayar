#!/usr/bin/env python3
"""Rebuild this repository's mirrored files from the server's mohsen-app repo.

Runs ON THE SERVER, against a checkout of this repository:

    python3 tools/mirror/export.py --source /opt/mohsen-app --rev HEAD --dest .

It reads the tracked files of `--rev` straight out of git (never the working
tree, so uncommitted edits and ignored files — .env, data/, backups — cannot
leak in), keeps the عیار slice described in docs/MIRROR.md, applies the
redactions below, and writes them into `--dest` at the SAME paths they have on
the server. Files that belong only to this mirror (CLAUDE.md, README.md,
.env.example, tools/mirror/, …) are never touched.

After it runs: review `git status`, run the secret scan from docs/MIRROR.md,
then commit. It never commits or pushes by itself.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "MANIFEST.txt"
SOURCE = HERE / "SOURCE.json"

# ── what is mirrored ─────────────────────────────────────────────────────────
# Every root-level Python module: app.py hosts /apps/gold and /api/gold,
# telegram_bot.py hosts the Ayar bot, AI client and workers, and the test
# harness boots app.py — which imports the rest. The Dockerfile copies them all.
ROOT_EXTRA = {"Dockerfile", ".dockerignore", "ayar_features.json"}
WHOLE_DIRS = ("gold-fonts/", "pricing_catalog/", "ytdlp-plugins/", "design/ayar-")
PUBLIC_PREFIXES = ("public/gold", "public/ayar-", "public/fonts/", "public/icons/ayar-")
# Shared static files gold_shop.py serves under /apps/gold/.
PUBLIC_EXACT = {"public/pwa.js", "public/service-worker.js", "public/install.html"}
# Scripts about عیار whose names do not say so.
EXTRA_SCRIPTS = {
    "check-dead-actions.py", "check-shadowed-globals.py", "check-inline-js.py",
    "restore-live-silver-legacy.py", "shot-pwa-install.py",
    "test-coin-transfer-conversion.py", "test-invoice-payment-ui.py",
    "test-notif-cta-read.py", "test-online-rates.py", "test-production-update.py",
    "test-pwa-install-path.py", "test-pwa-worker-ready.py", "test_two_fixes.py",
    # helpers the suites import
    "_cdp_driver.py", "_test_server_harness.py", "_pdf_read.py",
}
DEPLOY_EXACT = {
    "deploy/Caddyfile", "deploy/deploy.sh", "deploy/install-agent-user.sh",
    "deploy/hooks/commit-msg", "deploy/hooks/reference-transaction",
}
DOCS_EXACT = {
    "docs/AYAR-PASSWORD-RECOVERY.md", "docs/AYAR-SAFE-RELEASES.md",
    "docs/AYAR_PRODUCT_TAG_PLAN.md", "docs/GOLD-SHOP-REMOVAL.md",
    "docs/ai-model-routing.md",
}
# Server network plumbing: carries the origin addresses behind Cloudflare and
# is of no use to development.
NEVER = {
    "deploy/install-ayar-network.sh",
    "deploy/systemd/network/10-netplan-ens3.network.d/50-ayar-address.conf",
    "tests/test-ayar-network-config.sh",
}
# Anything that looks like data or a credential is refused even if a rule
# above would take it.
REFUSE = re.compile(
    r"(^|/)(data|backups?|vault|logs?)/|\.(sqlite|sqlite3|db|bak|log|pem|key|p12|pfx)$"
    r"|(^|/)\.env($|\.)|\.bak-|(^|/)id_(rsa|ed25519|ecdsa)", re.I)


def wanted(path):
    if path in NEVER or REFUSE.search(path):
        return False
    if "/" not in path:
        return path.endswith(".py") or path in ROOT_EXTRA
    if path.startswith(WHOLE_DIRS) or path.startswith(PUBLIC_PREFIXES):
        return True
    if path in PUBLIC_EXACT or path in DEPLOY_EXACT or path in DOCS_EXACT:
        return True
    top, base = path.split("/", 1)[0], path.rsplit("/", 1)[-1]
    if top == "scripts":
        return bool(re.search(r"gold|ayar", base, re.I)) or base in EXTRA_SCRIPTS
    if top == "tests":
        return "ayar" in base
    if top == "deploy":
        return "ayar" in path
    return False


# ── redactions ───────────────────────────────────────────────────────────────
def redact_ai_accounts(text):
    """Google's public installed-app client secret -> an env lookup."""
    new, n = re.subn(
        r'_OAUTH_CLIENT_SECRET = "GOCSPX-[A-Za-z0-9_-]+"',
        '# Redacted in the ayar GitHub mirror (secret scanners flag it); the server\n'
        '# copy keeps the literal. Set it in .env to use the Antigravity account lane.\n'
        '_OAUTH_CLIENT_SECRET = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "")',
        text)
    if n and not re.search(r"^import os$", new, re.M):
        new = re.sub(r"^import json$", "import json\nimport os", new, count=1, flags=re.M)
    return new


def redact_caddyfile(text):
    """Origin addresses behind Cloudflare -> RFC 5737 documentation addresses."""
    mapping = {}

    def repl(m):
        ip = m.group(2)
        if ip.startswith("127.") or ip == "0.0.0.0":
            return m.group(0)
        mapping.setdefault(ip, "192.0.2.%d" % (10 * (len(mapping) + 1)))
        return m.group(1) + mapping[ip]
    return re.sub(r"(\bbind\s+)(\d{1,3}(?:\.\d{1,3}){3})", repl, text)


REDACT = {"ai_accounts.py": redact_ai_accounts, "deploy/Caddyfile": redact_caddyfile}
# Checked after writing: none of these may survive anywhere in the mirror.
FORBIDDEN = [re.compile(p) for p in (
    r"GOCSPX-[A-Za-z0-9_-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"(?<![0-9])[0-9]{8,10}:AA[0-9A-Za-z_-]{33}",      # Telegram bot token
    r"AIza[0-9A-Za-z_-]{35}",                          # Google API key
    r"(?<![A-Za-z0-9])re_[A-Za-z0-9]{8,}_[A-Za-z0-9]{8,}",  # Resend key
)]


def git(source, *args, binary=False):
    out = subprocess.run(["git", "-C", source, *args], check=True,
                         stdout=subprocess.PIPE)
    return out.stdout if binary else out.stdout.decode()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--source", default="/opt/mohsen-app")
    ap.add_argument("--rev", default="HEAD")
    ap.add_argument("--dest", default=str(HERE.parents[1]))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    dest = Path(a.dest).resolve()
    if dest == Path(a.source).resolve():
        sys.exit("refusing: --dest is the source repository")

    commit = git(a.source, "rev-parse", a.rev).strip()
    files = sorted(p for p in git(a.source, "ls-tree", "-r", "--name-only", commit).splitlines()
                   if wanted(p))
    old = set(MANIFEST.read_text().split()) if MANIFEST.exists() else set()
    gone = sorted(old - set(files))
    print("%s @ %s: %d files mirrored, %d added, %d removed"
          % (a.source, commit[:12], len(files), len(set(files) - old), len(gone)))
    if a.dry_run:
        for p in sorted(set(files) - old):
            print("  + " + p)
        for p in gone:
            print("  - " + p)
        return

    for p in gone:
        (dest / p).unlink(missing_ok=True)
    for p in files:
        data = git(a.source, "show", "%s:%s" % (commit, p), binary=True)
        if p in REDACT:
            data = REDACT[p](data.decode("utf-8")).encode("utf-8")
        target = dest / p
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        mode = git(a.source, "ls-tree", commit, "--", p).split()[0]
        os.chmod(target, 0o755 if mode == "100755" else 0o644)

    bad = []
    for p in files:
        try:
            text = (dest / p).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        bad += ["%s: %s" % (p, rx.pattern) for rx in FORBIDDEN if rx.search(text)]
    if bad:
        sys.exit("REFUSING — credential-shaped text in the mirror:\n  " + "\n  ".join(bad))

    MANIFEST.write_text("\n".join(files) + "\n")
    subject = git(a.source, "log", "-1", "--format=%s", commit).strip()
    SOURCE.write_text(json.dumps({
        "repository": "mohsen-app (server: %s)" % a.source,
        "commit": commit,
        "subject": subject,
        "committed_at": git(a.source, "log", "-1", "--format=%cI", commit).strip(),
    }, ensure_ascii=False, indent=2) + "\n")
    print("done — now review `git status` and run the secret scan (docs/MIRROR.md)")


if __name__ == "__main__":
    main()
