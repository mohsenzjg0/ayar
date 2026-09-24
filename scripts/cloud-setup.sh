#!/usr/bin/env bash
# Prepare a Claude Cloud Session (or any fresh machine) to develop and test عیار.
#
# Runs automatically at session start through .claude/settings.json when
# CLAUDE_CODE_REMOTE=true; elsewhere run it by hand with --force. Idempotent,
# and it never fails the session: every step reports and moves on.
#
#  1. /opt/mohsen-app -> this checkout. About a hundred scripts and a few
#     modules (AYAR_REPO's default, sys.path inserts, the test harness's
#     APP_ROOT) name that path, exactly as on the server. A symlink keeps
#     every file byte-identical to the server's copy, so patches go back clean.
#     An EXISTING /opt/mohsen-app is never touched — on the real server that
#     directory is the live system.
#  2. The commit-msg hook that demands `Ayar-Update: <id>` (deploy/hooks).
#  3. The few Python packages the suites import (requirements-dev.txt).
set -u

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ] && [ "${1:-}" != "--force" ]; then
  exit 0
fi

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
say() { printf '[cloud-setup] %s\n' "$*"; }
sudo_if_needed() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo -n "$@"; fi; }

# 1. the path the code expects
if [ -L /opt/mohsen-app ]; then
  if [ "$(readlink -f /opt/mohsen-app)" = "$repo" ]; then
    say "/opt/mohsen-app -> $repo (already)"
  else
    say "WARNING: /opt/mohsen-app points at $(readlink -f /opt/mohsen-app), not this checkout — left alone"
  fi
elif [ -e /opt/mohsen-app ]; then
  say "/opt/mohsen-app exists and is not a link (the server?) — left alone"
elif [ "$repo" = /opt/mohsen-app ]; then
  :
elif sudo_if_needed mkdir -p /opt 2>/dev/null && sudo_if_needed ln -s "$repo" /opt/mohsen-app 2>/dev/null; then
  say "linked /opt/mohsen-app -> $repo"
else
  say "WARNING: could not create /opt/mohsen-app (no root/sudo). Tests that hardcode it will import nothing."
fi

# 2. the trailer hook — same file the server uses
hooks=$(git -C "$repo" rev-parse --git-path hooks 2>/dev/null || true)
if [ -n "$hooks" ]; then
  case "$hooks" in /*) ;; *) hooks="$repo/$hooks" ;; esac
  mkdir -p "$hooks"
  if ! cmp -s "$repo/deploy/hooks/commit-msg" "$hooks/commit-msg" 2>/dev/null; then
    cp "$repo/deploy/hooks/commit-msg" "$hooks/commit-msg" && chmod +x "$hooks/commit-msg" &&
      say "installed commit-msg hook (Ayar-Update trailer)"
  fi
fi

# 3. Python packages (the rest of the code is standard library)
py=$(command -v python3 || true)
if [ -n "$py" ]; then
  if ! "$py" -c 'import PIL, cryptography, tzdata' 2>/dev/null; then
    "$py" -m pip install --quiet --disable-pip-version-check -r "$repo/requirements-dev.txt" 2>/dev/null ||
    "$py" -m pip install --quiet --disable-pip-version-check --user -r "$repo/requirements-dev.txt" 2>/dev/null ||
    "$py" -m pip install --quiet --disable-pip-version-check --break-system-packages -r "$repo/requirements-dev.txt" 2>/dev/null ||
      say "WARNING: pip install -r requirements-dev.txt failed (receipt/logo tests need Pillow)"
  fi
  say "python: $("$py" --version 2>&1)"
else
  say "WARNING: no python3 on PATH"
fi

browser=$(command -v google-chrome-stable || command -v google-chrome || command -v chromium || command -v chromium-browser || true)
say "browser for the CDP suites: ${browser:-none (browser tests will not run; use scripts/test-gold-render.js)}"
say "node: $(node --version 2>/dev/null || echo none)   caddy: $(command -v caddy || echo none)"
exit 0
