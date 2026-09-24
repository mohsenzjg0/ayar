#!/usr/bin/env bash
# Drop the four AI agents from root to an unprivileged user — without changing
# a single thing about how Mohsen starts them.
#
# WHY THIS IS THE ONE THAT MATTERS
# --------------------------------
# Every other guard in the release system is enforced by code that runs on this
# box. Root can edit that code. The agents run with
# `--dangerously-skip-permissions` / `--dangerously-bypass-approvals-and-sandbox`,
# which is a standing instruction to work around whatever is in the way — so as
# long as they are root, every wall is a suggestion.
#
# WHAT CHANGES FOR THE AGENT
#   keeps : all of /opt/mohsen-app (read AND write), git, tests, its own
#           network namespace, its own model credentials, full autonomy —
#           it is never prompted for anything.
#   loses : the `docker` socket, /var/lib/ayar-release, systemctl, and .env.
#   gains : `ayar-test-deploy` and `mohsen-deploy`, via a narrow sudo rule —
#           everything it actually used docker for, and nothing else.
#
# WHAT CHANGES FOR MOHSEN
#   nothing. Same four commands, same flags, no password, no prompt.
#
# Idempotent. `--check` inspects and changes nothing. `--revert` puts it back.

set -euo pipefail

AGENT_USER=agent
AGENT_HOME=/home/agent
REPO=/opt/mohsen-app
STATE=/var/lib/ayar-release
BACKUP=/root/agent-lockdown-backup
SUDOERS=/etc/sudoers.d/60-ayar-agent

MODE="${1:-}"
[[ "$MODE" == "--check" || "$MODE" == "--apply" || "$MODE" == "--revert" ]] || {
    echo "usage: $0 --check | --apply | --revert" >&2; exit 2; }

say()  { printf '  %s\n' "$*"; }
head_() { printf '\n== %s\n' "$*"; }

# State that must move out of /root, which is 0700 and which the agent will no
# longer be able to traverse. A symlink is left behind so anything root-side
# that hardcodes the old path keeps working.
MOVES=(
    "/root/.codex:$AGENT_HOME/.codex"
    "/root/.codex-qwen:$AGENT_HOME/.codex-qwen"
    "/root/.gemini:$AGENT_HOME/.gemini"
    "/root/.gemini-account2:$AGENT_HOME/.gemini-account2"
    "/root/.cache/antigravity:$AGENT_HOME/.cache/antigravity"
    "/root/.cache/codebase-memory-mcp:$AGENT_HOME/.cache/codebase-memory-mcp"
)

check() {
    head_ "user"
    id "$AGENT_USER" >/dev/null 2>&1 && say "$AGENT_USER exists" || say "$AGENT_USER MISSING"
    head_ "repo ownership"
    stat -c '  %A %U:%G %n' "$REPO" "$REPO/.git" 2>/dev/null || true
    head_ "release state (agent must NOT be able to read this)"
    stat -c '  %A %U:%G %n' "$STATE" 2>/dev/null || say "$STATE missing"
    if id "$AGENT_USER" >/dev/null 2>&1; then
        sudo -u "$AGENT_USER" test -r "$STATE" 2>/dev/null \
            && say "READABLE BY AGENT — lockdown incomplete" \
            || say "not readable by agent ✓"
        sudo -u "$AGENT_USER" test -w /var/run/docker.sock 2>/dev/null \
            && say "docker.sock WRITABLE BY AGENT — lockdown incomplete" \
            || say "docker.sock not writable by agent ✓"
        sudo -u "$AGENT_USER" test -r "$REPO/.env" 2>/dev/null \
            && say ".env READABLE BY AGENT" || say ".env not readable by agent ✓"
        # A REAL write, not `test -w`: with an ACL in play the mode bits lie,
        # and a check that reads them lies with them. This one cannot.
        if sudo -u "$AGENT_USER" bash -c \
             "touch '$REPO/.agent-write-check' && rm -f '$REPO/.agent-write-check'" \
             2>/dev/null; then
            say "repo writable by agent ✓ (proved by writing)"
        else
            say "repo NOT writable by agent — agent cannot work"
        fi
        if sudo -u "$AGENT_USER" bash -c \
             "cd '$REPO' && git status --porcelain >/dev/null" 2>/dev/null; then
            say "git usable by agent ✓"
        else
            say "git NOT usable by agent — commits will fail"
        fi
        sudo -u "$AGENT_USER" test -w "$REPO/data/gold-shop.sqlite" 2>/dev/null \
            && say "LIVE LEDGER WRITABLE BY AGENT — lockdown incomplete" \
            || say "live ledger not writable by agent ✓"
        sudo -u "$AGENT_USER" sh -c "ayar status >/dev/null 2>&1" \
            && say "read-only ayar works for agent ✓" \
            || say "ayar status does not work for agent"
    fi
    head_ "state directories"
    for pair in "${MOVES[@]}"; do
        src="${pair%%:*}"; dst="${pair##*:}"
        printf '  %-32s -> %s %s\n' "$src" "$dst" \
            "$( [[ -L "$src" ]] && echo '(symlinked ✓)' || { [[ -e "$src" ]] && echo '(still real)'; } )"
    done
    head_ "sudo rule"
    [[ -f "$SUDOERS" ]] && cat "$SUDOERS" | sed 's/^/  /' || say "not installed"
    head_ "launchers"
    for c in agy-proxy agy2 codex codex-qwen agy; do
        p="$(command -v "$c" 2>/dev/null || true)"
        if [[ -n "$p" ]] && grep -q "ayar-agent-drop" "$p" 2>/dev/null; then
            printf '  %-12s %s (wrapped ✓)\n' "$c" "$p"
        else
            printf '  %-12s %s (NOT wrapped)\n' "$c" "${p:-missing}"
        fi
    done
    [[ -x /usr/local/libexec/ayar-agent-drop ]] || return 0
    for bin in /usr/local/lib/antigravity/agy \
               "$AGENT_HOME"/.codex/packages/standalone/current/bin/codex; do
        [[ "$(stat -Lc %s "$bin" 2>/dev/null || echo 0)" -gt 1000000 ]] \
            && say "$bin is a real binary ✓" \
            || say "$bin is MISSING or not a binary — a launcher was written over it"
    done

    # Wrapped is not the same as working. Each of these was broken at some
    # point by the drop itself, and each looked like something else.
    head_ "agents actually work"
    local out ns
    out="$(cd /root && /usr/local/libexec/ayar-agent-drop sh -c pwd 2>/dev/null || true)"
    [[ "$out" == "$REPO" ]] \
        && say "started from /root, the agent lands in $REPO ✓" \
        || say "started from /root, the agent is in «$out» — Codex cannot run a shell there"
    for ns in $(ip netns list 2>/dev/null | awk '{print $1}'); do
        [[ -f "/etc/netns/$ns/resolv.conf" ]] || continue
        if ip netns exec "$ns" /usr/local/libexec/ayar-agent-drop python3 -c \
             "import socket; socket.getaddrinfo('oauth2.googleapis.com', 443)" \
             >/dev/null 2>&1; then
            say "DNS works for the agent inside $ns ✓"
        else
            say "DNS FAILS for the agent inside $ns — Antigravity will say it is logged out"
        fi
    done
    for c in codex codex-qwen; do
        out="$(timeout 30 "$c" --version 2>/dev/null | tail -1 || true)"
        [[ "$out" == codex-cli* ]] && say "$c → $out ✓" || say "$c does not start («$out»)"
    done
    # Output is captured before it is searched: this script runs with
    # pipefail, and `… | grep -q` closes the pipe on the first match, so the
    # writer dies of SIGPIPE and a working tool is reported as broken.
    for c in agy-proxy agy2; do
        # `models` needs a live, refreshed login, so it proves the whole path.
        out="$(timeout 90 "$c" models 2>/dev/null || true)"
        if [[ -n "$out" ]]; then
            say "$c is logged in and reaches Google ✓"
        else
            say "$c cannot list models — logged out, or no network in its namespace"
        fi
    done
    out="$(cd /root && timeout 60 /usr/local/bin/cbm-mcp cli list_projects 2>/dev/null || true)"
    if [[ "$out" == *'"projects"'* ]]; then
        say "code graph answers root (Claude) ✓"
    else
        say "code graph does NOT answer root — Claude's MCP will say «Connection closed»"
    fi
    out="$(timeout 60 /usr/local/libexec/ayar-agent-drop /usr/local/bin/cbm-mcp cli list_projects 2>/dev/null || true)"
    if [[ "$out" == *'"projects"'* ]]; then
        say "code graph answers the agent (Codex, Antigravity) ✓"
    else
        say "code graph does NOT answer the agent"
    fi
    # And through the shared entry point every MCP client actually uses,
    # from inside an Antigravity namespace — the case that used to hang.
    if [[ -S /run/cbm-mcp.sock ]]; then
        ns="$(ip netns list 2>/dev/null | awk 'NR==1{print $1}')"
        out="$(printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"check","version":"1"}}}' \
               | timeout 60 ${ns:+ip netns exec "$ns"} /usr/local/libexec/ayar-agent-drop \
                 /usr/local/bin/cbm-mcp 2>/dev/null || true)"
        [[ "$out" == *'"serverInfo"'* ]] \
            && say "MCP entry point answers from ${ns:-the host} ✓" \
            || say "MCP entry point does NOT answer from ${ns:-the host}"
    else
        say "/run/cbm-mcp.sock missing — Antigravity and Codex will block each other's graph"
    fi
    local seen head
    seen="$(cat /var/lib/cbm-refresh/opt-mohsen-app 2>/dev/null || true)"
    head="$(git -C "$REPO" rev-parse HEAD 2>/dev/null || true)"
    [[ -n "$seen" && "$seen" == "$head" ]] \
        && say "code graph is at HEAD ${head:0:10} ✓" \
        || say "code graph is at ${seen:0:10}, HEAD is ${head:0:10} (cbm-refresh.path catches up after a commit)"
    systemctl is-active --quiet cbm-daemon.service \
        && say "warm graph daemon is running ✓" \
        || say "cbm-daemon.service is down — graph calls get slow and can hang"
    systemctl is-active --quiet cbm-refresh.path \
        && say "graph follows every commit, whoever makes it ✓" \
        || say "cbm-refresh.path is not active — the graph will go stale"
}

apply() {
    head_ "1/7 user"
    if ! id "$AGENT_USER" >/dev/null 2>&1; then
        useradd --system --create-home --home-dir "$AGENT_HOME" \
                --shell /bin/bash "$AGENT_USER"
        say "created $AGENT_USER"
    else
        say "$AGENT_USER already exists"
    fi
    install -d -o "$AGENT_USER" -g "$AGENT_USER" -m 0755 "$AGENT_HOME" \
            "$AGENT_HOME/.cache" "$AGENT_HOME/.local" "$AGENT_HOME/.local/bin"
    mkdir -p "$BACKUP"

    head_ "2/7 move agent state out of /root"
    for pair in "${MOVES[@]}"; do
        src="${pair%%:*}"; dst="${pair##*:}"
        if [[ -L "$src" ]]; then say "$src already a symlink"; continue; fi
        if [[ -e "$src" ]]; then
            mkdir -p "$(dirname "$dst")"
            mv "$src" "$dst"
            ln -sfn "$dst" "$src"
            say "moved $src -> $dst"
        else
            mkdir -p "$dst"
            ln -sfn "$dst" "$src"
            say "created $dst"
        fi
        chown -R "$AGENT_USER:$AGENT_USER" "$dst"
    done

    # Rewrite symlinks INSIDE the moved trees that still point at the old
    # /root paths. They resolve for root and fail for the agent, because the
    # route passes through /root, which is 0700 and which the agent can no
    # longer traverse — `codex` died with a bare "Permission denied" on a
    # binary that was plainly `-rwxr-xr-x agent:agent`, because the failure was
    # a directory three levels up the symlink's target, not the file.
    python3 - "$AGENT_HOME" <<'LINKS'
import os, sys
home = sys.argv[1]
pairs = [("/root/.codex", home + "/.codex"),
         ("/root/.codex-qwen", home + "/.codex-qwen"),
         ("/root/.gemini-account2", home + "/.gemini-account2"),
         ("/root/.gemini", home + "/.gemini"),
         ("/root/.cache/antigravity", home + "/.cache/antigravity"),
         ("/root/.cache/codebase-memory-mcp", home + "/.cache/codebase-memory-mcp")]
fixed = 0
for _, root_dir in pairs:
    for base, dirs, files in os.walk(root_dir, followlinks=False):
        for name in dirs + files:
            path = os.path.join(base, name)
            if not os.path.islink(path):
                continue
            target = os.readlink(path)
            for old, new in pairs:          # longest prefixes first
                if target == old or target.startswith(old + "/"):
                    os.remove(path)
                    os.symlink(new + target[len(old):], path)
                    fixed += 1
                    break
print("  repointed %d symlink(s) out of /root" % fixed)
LINKS
    # The second Antigravity account shares the first one's knowledge folder
    # through a symlink into ~/.gemini — but agy2 bind-mounts its own state
    # OVER ~/.gemini, so inside agy2 that link pointed at itself and every
    # start logged «Failed to create knowledge manager … file exists» (since
    # 2026-09-07). The shared folder moves to a path no bind mount covers.
    SHARED_KNOWLEDGE="$AGENT_HOME/.agy-shared-knowledge"
    install -d -o "$AGENT_USER" -g "$AGENT_USER" -m 0755 "$SHARED_KNOWLEDGE"
    for k in "$AGENT_HOME/.gemini/antigravity-cli/knowledge" \
             "$AGENT_HOME/.gemini-account2/antigravity-cli/knowledge"; do
        [[ -d "$(dirname "$k")" ]] || continue
        if [[ -d "$k" && ! -L "$k" ]]; then
            # A real folder: keep what it holds, then turn it into the link.
            cp -an "$k"/. "$SHARED_KNOWLEDGE"/ 2>/dev/null || true
            rm -rf "$k"
        fi
        if [[ "$(readlink "$k" 2>/dev/null)" != "$SHARED_KNOWLEDGE" ]]; then
            rm -f "$k"
            ln -s "$SHARED_KNOWLEDGE" "$k"
            chown -h "$AGENT_USER:$AGENT_USER" "$k"
            say "$k -> shared knowledge folder"
        fi
    done
    chown -R "$AGENT_USER:$AGENT_USER" "$SHARED_KNOWLEDGE"

    # codex-qwen also keeps absolute paths in TOML (not only symlinks).  Its
    # model catalogue used to point through /root, so the dropped process could
    # read config.toml itself but failed while loading the catalogue with a bare
    # Permission denied.  Rewrite the known moved homes in that small config.
    python3 - "$AGENT_HOME/.codex-qwen/config.toml" "$AGENT_HOME" <<'CONFIG'
from pathlib import Path
import sys
path, home = Path(sys.argv[1]), sys.argv[2]
if path.exists():
    text = path.read_text(encoding="utf-8")
    for old, new in (("/root/.codex-qwen", home + "/.codex-qwen"),
                     ("/root/.codex", home + "/.codex")):
        text = text.replace(old, new)
    # codex-qwen never had the code graph, although the repo's AGENTS.md
    # tells every agent to use it first. Same entry, same timeouts as codex.
    if "[mcp_servers.codebase-memory-mcp]" not in text:
        text = text.rstrip("\n") + """

[mcp_servers.codebase-memory-mcp]
command = "/usr/local/bin/cbm-mcp"
args = []
startup_timeout_sec = 45
tool_timeout_sec = 300
"""
    path.write_text(text, encoding="utf-8")
CONFIG
    # Codebase Memory was installed under /root too.  Its public wrapper could
    # start inside cbm.slice after the drop, but the actual executable then
    # failed at the first 0700 /root directory.  Keep one shared daemon/cache:
    # move the existing cache above with MOVES and copy the executable to a
    # root-owned, globally executable location.  Never start a second graph.
    # Copy only when it differs: replacing the file under the warm daemon —
    # even with identical bytes — makes the daemon reject every client as a
    # different executable, and each graph call then hangs.
    if [[ -x /root/.local/bin/codebase-memory-mcp ]] && \
       ! cmp -s /root/.local/bin/codebase-memory-mcp /usr/local/libexec/codebase-memory-mcp; then
        install -d -m 0755 /usr/local/libexec
        install -m 0755 /root/.local/bin/codebase-memory-mcp \
                /usr/local/libexec/codebase-memory-mcp
        say "moved Codebase Memory runtime out of /root"
    fi
    if [[ -x "$REPO/deploy/codebase-memory/cbm-mcp" ]] && \
       ! cmp -s "$REPO/deploy/codebase-memory/cbm-mcp" /usr/local/bin/cbm-mcp; then
        install -m 0755 "$REPO/deploy/codebase-memory/cbm-mcp" \
                /usr/local/bin/cbm-mcp
    fi
    python3 - "$AGENT_HOME/.codex/agents" <<'CBMCONFIG'
from pathlib import Path
import sys
root = Path(sys.argv[1])
for path in root.glob("codebase-memory*.toml") if root.exists() else ():
    text = path.read_text(encoding="utf-8")
    text = text.replace('command = "/root/.local/bin/codebase-memory-mcp"',
                        'command = "/usr/local/bin/cbm-mcp"')
    path.write_text(text, encoding="utf-8")
CBMCONFIG
    # Codex keeps an absolute rollout path per conversation in its state
    # database. Every conversation from before the move still named
    # /root/.codex/…, so resuming one fell back to a slow search and logged
    # «state db returned stale rollout path». The files moved; the rows follow.
    python3 - "$AGENT_HOME" <<'ROLLOUTS'
import sqlite3, sys
from pathlib import Path
home = sys.argv[1]
for name in (".codex", ".codex-qwen"):
    for db in sorted((Path(home) / name).glob("state_*.sqlite")):
        con = sqlite3.connect(db, timeout=30)
        try:
            n = con.execute(
                "UPDATE threads SET rollout_path = ? || substr(rollout_path, ?) "
                "WHERE rollout_path LIKE ?",
                (home + "/" + name, len("/root/" + name) + 1,
                 "/root/" + name + "/%")).rowcount
            con.commit()
        except sqlite3.OperationalError as exc:   # no threads table yet
            n = "skipped (%s)" % exc
        finally:
            con.close()
        print("  %s: %s conversation path(s) moved out of /root" % (db.name, n))
ROLLOUTS
    # A release directory whose bin/codex is not the real binary would be
    # re-selected by the updater as "already installed". The first version of
    # this script left exactly that behind (see step 5), so look for it.
    for bin in "$AGENT_HOME"/.codex/packages/standalone/releases/*/bin/codex; do
        [[ -f "$bin" ]] || continue
        if [[ "$(stat -c %s "$bin")" -lt 1000000 ]]; then
            rm -rf "$(dirname "$(dirname "$bin")")"
            say "removed a broken codex release: $(dirname "$(dirname "$bin")")"
        fi
    done

    # The Antigravity binary lives under /root and must stay executable by the
    # agent, so it moves to a path outside a 0700 home.
    # Only a real binary moves. On the second run this path holds the
    # launcher written below, and moving THAT replaced the freshly
    # self-updated agy with a three-line script.
    if [[ -f /root/.local/bin/agy && ! -L /root/.local/bin/agy ]] \
       && [[ "$(stat -c %s /root/.local/bin/agy)" -gt 1000000 ]]; then
        install -d -m 0755 /usr/local/lib/antigravity
        mv /root/.local/bin/agy /usr/local/lib/antigravity/agy
        chmod 0755 /usr/local/lib/antigravity/agy
        say "moved agy binary to /usr/local/lib/antigravity/agy"
    fi
    # Antigravity updates itself in place, and refuses to when it cannot write
    # its own directory («not fully accessible … skipping update»), so it
    # would have frozen at today's version. The agent owns it — which is safe
    # only because root never executes it: every launcher drops first. The
    # bare `agy` on root's PATH was a symlink to it, i.e. root running a file
    # the agent can rewrite. It becomes a launcher like the others.
    if [[ -d /usr/local/lib/antigravity ]]; then
        chown -R "$AGENT_USER:$AGENT_USER" /usr/local/lib/antigravity
        say "/usr/local/lib/antigravity belongs to $AGENT_USER (self-update works)"
    fi
    rm -f /root/.local/bin/agy
    cat > /root/.local/bin/agy <<'AGY'
#!/bin/sh
# ayar-agent-drop — the binary is agent-writable, so root never runs it itself.
exec /usr/local/bin/agy-proxy "$@"
AGY
    chmod 0755 /root/.local/bin/agy

    head_ "3/7 repo: agent may write, but not read secrets"
    # Strip POSIX ACLs FIRST. This repo carries an access ACL whose group entry
    # is r-x, and when an ACL is present the group column of `ls` shows the ACL
    # *mask*, not that entry — so `chmod g+rwX` raises the mask, `ls` proudly
    # reports `drwxrwsr-x`, and the agent still cannot write a thing. The ACL
    # grants nothing beyond the mode bits (no named users or groups), so
    # removing it loses no access and makes the permissions mean what they say.
    python3 - "$REPO" <<'ACL'
import os, sys
root = sys.argv[1]
removed = 0
# ext4 reports success for removing an ACL that is not there, so count only
# what listxattr says was present — otherwise every run "strips" thousands.
for base, dirs, files in os.walk(root):
    for path in [base] + [os.path.join(base, f) for f in files]:
        try:
            present = os.listxattr(path, follow_symlinks=False)
        except OSError:
            continue
        for attr in ("system.posix_acl_access", "system.posix_acl_default"):
            if attr in present:
                try:
                    os.removexattr(path, attr, follow_symlinks=False)
                    removed += 1
                except OSError:
                    pass
print("  stripped %d ACL entries" % removed)
ACL
    # The ledger and the secrets are pruned, not fixed up afterwards: opening
    # them here and closing them again below left the customers' ledger and
    # .env group-accessible to the agent for as long as a recursive chgrp over
    # the repo takes.
    local closed=( \( -path "$REPO/data" -o -path "$REPO/.env" -o -path "$REPO/.env.local" \) -prune -o )
    find "$REPO" "${closed[@]}" -exec chgrp "$AGENT_USER" {} +
    find "$REPO" "${closed[@]}" -exec chmod g+rwX {} +
    find "$REPO" "${closed[@]}" -type d -exec chmod g+s {} +   # new files inherit the group
    for secret in "$REPO/.env" "$REPO/.env.local"; do
        [[ -f "$secret" ]] && chown root:root "$secret" && chmod 0600 "$secret" \
            && say "$(basename "$secret") is root-only now"
    done
    say "repo group=$AGENT_USER, group-writable, setgid on directories"
    # git refuses to touch a repository owned by another user ("dubious
    # ownership") and the agent commits for a living, so this is not optional.
    # The identity itself is in .git/config, so it travels with the repo.
    sudo -u "$AGENT_USER" git config --global --replace-all \
         safe.directory "$REPO" || true
    say "git safe.directory set for $AGENT_USER"

    head_ "4/7 the customers' ledger and the release state: root only"
    # data/ lives inside the repo, and the repo is group-writable so the agent
    # can edit code. That handed the agent write access to the real customer
    # ledger — a bigger hole than anything the release gates were closing,
    # since it bypasses publishing entirely. The containers mount this path as
    # root, so nothing legitimate loses access.
    if [[ -d "$REPO/data" ]]; then
        chown -R root:root "$REPO/data"
        chmod 0700 "$REPO/data"
        say "$REPO/data is 0700 root:root (agent cannot touch the ledger)"
    fi

    head_ "4b/7 release state: root only"
    install -d -o root -g root -m 0700 "$STATE"
    say "$STATE is 0700 root:root"

    head_ "5/7 the two things the agent is allowed to run as root"
    # Every wrapper is written with `rm -f` first, and that is not tidiness.
    # `cat > path` FOLLOWS a symlink and writes through it. /root/.local/bin/codex
    # was a symlink into .codex/packages/standalone/current/bin/codex, so the
    # first version of this script overwrote the real 258 MB codex binary with
    # its own 145-byte wrapper — and the wrapper then exec'd itself forever.
    # Unlink first, write second.
    rm -f /usr/local/bin/ayar-test-deploy
    cat > /usr/local/bin/ayar-test-deploy <<'WRAP'
#!/bin/sh
# The agent's ONLY route to the test site. Runs as root so it can reach docker,
# re-enters PID 1's network namespace first (an agent's own namespace has a
# different loopback, where a health probe cannot see the container it just
# started and calls a healthy build dead), then hands over to the release CLI.
set -eu
if [ "$(readlink /proc/self/ns/net)" != "$(readlink /proc/1/ns/net)" ]; then
    exec nsenter -t 1 -n -- "$0" "$@"
fi
exec /usr/bin/python3 /opt/mohsen-app/deploy/ayar.py test "$@"
WRAP
    rm -f /usr/local/bin/mohsen-deploy
    cat > /usr/local/bin/mohsen-deploy <<'WRAP'
#!/bin/sh
# Deploys the PERSONAL app (notes, finance, music, the bot). Deliberately
# refuses to carry the escape hatch that the old release lane had: this command
# can never be talked into touching what customers run.
set -eu
unset AYAR_MAINTENANCE_DEPLOY
exec /opt/mohsen-app/deploy/deploy.sh "$@"
WRAP
    # Read-only release commands. The control plane is root-only, so `ayar
    # status` would fail for the agent otherwise — and an agent that cannot see
    # the queue cannot write a sensible commit message for it. The whitelist
    # lives HERE, in the script, never as a sudoers wildcard: a wildcard would
    # let `ayar` be handed any subcommand at all.
    rm -f /usr/local/libexec/ayar-readonly
    cat > /usr/local/libexec/ayar-readonly <<'RO'
#!/bin/sh
set -eu
case "${1:-}" in
    status|queue|outbox|doctor) ;;
    *) echo "ayar: «${1:-}» از اینجا اجرا نمی‌شود. فقط status، queue، outbox و doctor." >&2
       exit 2 ;;
esac
exec /usr/bin/python3 /opt/mohsen-app/deploy/ayar.py "$@"
RO
    rm -f /usr/local/bin/ayar
    cat > /usr/local/bin/ayar <<'AYAR'
#!/bin/sh
# Root runs the CLI directly; anyone else gets the read-only subset through
# sudo. Publishing is in neither path — it is not a CLI action at all.
set -eu
if [ "$(id -u)" -eq 0 ]; then
    exec /usr/bin/python3 /opt/mohsen-app/deploy/ayar.py "$@"
fi
case "${1:-}" in
    test) echo "برای سایت تست: sudo ayar-test-deploy" >&2; exit 2 ;;
esac
exec sudo -n /usr/local/libexec/ayar-readonly "$@"
AYAR
    chmod 0755 /usr/local/bin/ayar-test-deploy /usr/local/bin/mohsen-deploy \
               /usr/local/bin/ayar /usr/local/libexec/ayar-readonly
    cat > "$SUDOERS" <<SUDO
# The agent may run exactly these two commands as root, without a password,
# and nothing else. No wildcards: a wildcard here would be the whole lockdown.
$AGENT_USER ALL=(root) NOPASSWD: /usr/local/bin/ayar-test-deploy, /usr/local/bin/mohsen-deploy, /usr/local/libexec/ayar-readonly
Defaults:$AGENT_USER !requiretty
SUDO
    chmod 0440 "$SUDOERS"
    visudo -cf "$SUDOERS" >/dev/null
    say "sudo rule installed and validated"

    head_ "6/7 launchers"
    # If a wrapper target is still a symlink at this point, writing it would go
    # through to whatever it names. Refuse loudly rather than repeat history.
    for t in /root/.local/bin/codex /usr/local/bin/agy-proxy /usr/local/bin/agy2 \
             /usr/local/bin/codex-qwen; do
        if [[ -L "$t" ]] && ! grep -q ayar-agent-drop "$t" 2>/dev/null; then
            say "NOTE: $t is a symlink to $(readlink "$t") — replacing the link, not its target"
        fi
    done
    install -d -m 0755 /usr/local/libexec
    rm -f /usr/local/libexec/ayar-agent-drop
    cat > /usr/local/libexec/ayar-agent-drop <<DROP
#!/bin/sh
# ayar-agent-drop — enter the namespace as root, then stop being root.
#
# Order matters: \`ip netns exec\` and \`mount --bind\` both need privileges, and
# both have already happened by the time this runs. Dropping here means the
# model's own process — the one reading its instructions — never has them.
#
# Two things root's terminal hands over that the agent cannot use:
#   * the working directory. Mohsen starts agents from /root, which is 0700.
#     The dropped process then sat in a directory it could not read: Codex
#     could not start a single shell («Failed to execute bash: Permission
#     denied») and Antigravity opened with no workspace at all. An agent that
#     cannot enter where it was started starts in the repo instead.
#   * root's session bus and runtime directory (/run/user/0), where anything
#     that tries a keyring or a socket fails or hangs.
set -eu
exec setpriv --reuid=$AGENT_USER --regid=$AGENT_USER --init-groups \\
     --inh-caps=-all -- \\
     env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS \\
         HOME=$AGENT_HOME USER=$AGENT_USER LOGNAME=$AGENT_USER \\
     sh -c 'if ! { [ -r . ] && [ -x . ] && cd . ; } 2>/dev/null; then
                from="\${PWD:-?}"
                cd $REPO
                echo "ایجنت به «\$from» دسترسی ندارد؛ کار در $REPO شروع شد." >&2
            fi
            exec "\$@"' ayar-agent-drop "\$@"
DROP
    chmod 0755 /usr/local/libexec/ayar-agent-drop

    # Antigravity resolves names inside its own network namespace, where
    # \`ip netns exec\` swaps in /etc/netns/<ns>/resolv.conf. Those files were
    # written 0600 while the agent was still root. Once it was not, it could
    # not read them, Go fell back to a resolver on [::1]:53 that the namespace
    # does not have, and every lookup failed: token refresh first — which the
    # CLI reports as «You are not logged into Antigravity» — then the login
    # itself («token exchange failed … lookup oauth2.googleapis.com on
    # [::1]:53»). Nameserver addresses are not secrets.
    for rc in /etc/netns/*/resolv.conf; do
        [[ -f "$rc" ]] || continue
        chmod 0644 "$rc"
        say "$rc readable (DNS inside the agent's namespace)"
    done

    for pair in "agy-proxy:agy-proxy-netns.service:redsocks-agi.service:agy-proxy" \
                "agy2:agy-proxy2-netns.service:redsocks-agy2.service:agy-proxy2"; do
        IFS=: read -r name netns_unit redsocks_unit netns <<EOF2
$pair
EOF2
        target=/usr/local/bin/$name
        [[ -f "$target" && ! -f "$BACKUP/$name" ]] && cp -a "$target" "$BACKUP/$name"
        if [[ "$name" == agy2 ]]; then
            inner="/usr/local/libexec/agy2-run"
        else
            inner="/usr/local/lib/antigravity/agy"
        fi
        rm -f "$target"
        cat > "$target" <<LAUNCH
#!/bin/sh
set -eu
if ! systemctl is-active --quiet $netns_unit; then
    echo "$name: isolated network path is not active" >&2; exit 1
fi
if ! systemctl is-active --quiet $redsocks_unit; then
    echo "$name: dedicated redsocks service is not active" >&2; exit 1
fi
exec /usr/sbin/ip netns exec $netns \\
     /usr/local/libexec/ayar-agent-drop $inner "\$@"
LAUNCH
        chmod 0755 "$target"
        say "wrapped $name"
    done

    # agy2 binds its second account's config over ~/.gemini. That needs root and
    # the private mount namespace ip-netns already gave us, so it stays root and
    # drops afterwards.
    cp -a /usr/local/libexec/agy2-run "$BACKUP/agy2-run" 2>/dev/null || true
    rm -f /usr/local/libexec/agy2-run
    cat > /usr/local/libexec/agy2-run <<RUN2
#!/bin/sh
set -eu
STATE=$AGENT_HOME/.gemini-account2
mkdir -p "\$STATE"
chown $AGENT_USER:$AGENT_USER "\$STATE" 2>/dev/null || true
mount --bind "\$STATE" $AGENT_HOME/.gemini
exec /usr/local/libexec/ayar-agent-drop /usr/local/lib/antigravity/agy "\$@"
RUN2
    chmod 0755 /usr/local/libexec/agy2-run
    # agy2's launcher must call agy2-run as root (for the bind), so it does not
    # drop before it. Rewrite it without the drop.
    rm -f /usr/local/bin/agy2
    cat > /usr/local/bin/agy2 <<'LAUNCH2'
#!/bin/sh
set -eu
if ! systemctl is-active --quiet agy-proxy2-netns.service; then
    echo "agy2: isolated network path is not active" >&2; exit 1
fi
if ! systemctl is-active --quiet redsocks-agy2.service; then
    echo "agy2: dedicated redsocks service is not active" >&2; exit 1
fi
# ayar-agent-drop runs inside agy2-run, after the bind mount.
exec /usr/sbin/ip netns exec agy-proxy2 /usr/local/libexec/agy2-run "$@"
LAUNCH2
    chmod 0755 /usr/local/bin/agy2
    say "wrapped agy2 (drop happens after its bind mount)"

    # codex resolves through /root/.local/bin, which is first on root's PATH,
    # so the wrapper has to live there to be the one that runs.
    [[ -L /root/.local/bin/codex && ! -f "$BACKUP/codex.target" ]] && \
        readlink /root/.local/bin/codex > "$BACKUP/codex.target"
    # THE one that bit: this path is a symlink into the codex install.
    rm -f /root/.local/bin/codex
    cat > /root/.local/bin/codex <<CODEX
#!/bin/sh
# ayar-agent-drop
set -eu
exec /usr/local/libexec/ayar-agent-drop \\
     $AGENT_HOME/.codex/packages/standalone/current/bin/codex "\$@"
CODEX
    chmod 0755 /root/.local/bin/codex
    say "wrapped codex"

    [[ -f /usr/local/bin/codex-qwen && ! -f "$BACKUP/codex-qwen" ]] && \
        cp -a /usr/local/bin/codex-qwen "$BACKUP/codex-qwen"
    rm -f /usr/local/bin/codex-qwen
    cat > /usr/local/bin/codex-qwen <<QWEN
#!/usr/bin/env bash
# ayar-agent-drop
set -euo pipefail
BRIDGE_TOKEN_FILE="/root/.config/hetzner-inference/bridge-token"
if [ ! -r "\$BRIDGE_TOKEN_FILE" ]; then
    echo "codex-qwen: missing \$BRIDGE_TOKEN_FILE" >&2; exit 1
fi
if ! systemctl is-active --quiet codex-hetzner-bridge.service; then
    systemctl start codex-hetzner-bridge.service
fi
TOKEN="\$(cat "\$BRIDGE_TOKEN_FILE")"
if [ "\$(id -u)" -eq 0 ] && [ -f /proc/1/ns/net ] && \\
   [ "\$(readlink /proc/\$\$/ns/net)" != "\$(readlink /proc/1/ns/net)" ]; then
    exec nsenter -t 1 -n -- "\$0" "\$@"
fi
# The bridge token is passed through the environment at the moment of the drop,
# so the agent gets it without ever being able to read the root-only file.
exec /usr/local/libexec/ayar-agent-drop env \\
     CODEX_HOME=$AGENT_HOME/.codex-qwen CODEX_QWEN_BRIDGE_TOKEN="\$TOKEN" \\
     $AGENT_HOME/.codex/packages/standalone/current/bin/codex \\
     --dangerously-bypass-approvals-and-sandbox \\
     -c model_provider="hetzner-bridge" -m "Qwen3.8-27B" "\$@"
QWEN
    chmod 0755 /usr/local/bin/codex-qwen
    say "wrapped codex-qwen"

    head_ "7/7 verify"
    check
    printf '\n  Backups of the previous launchers: %s\n' "$BACKUP"
    printf '  Undo with: %s --revert\n\n' "$0"
}

revert() {
    head_ "restoring launchers"
    for f in agy-proxy agy2 codex-qwen; do
        [[ -f "$BACKUP/$f" ]] && cp -a "$BACKUP/$f" "/usr/local/bin/$f" && say "restored $f"
    done
    [[ -f "$BACKUP/agy2-run" ]] && cp -a "$BACKUP/agy2-run" /usr/local/libexec/agy2-run
    if [[ -f "$BACKUP/codex.target" ]]; then
        ln -sfn "$(cat "$BACKUP/codex.target")" /root/.local/bin/codex
        say "restored codex symlink"
    fi
    rm -f "$SUDOERS"
    say "removed sudo rule"
    say "state directories and repo ownership left as they are (harmless);"
    say "run with --check to see where things stand."
}

case "$MODE" in
    --check)  check ;;
    --apply)  apply ;;
    --revert) revert ;;
esac
