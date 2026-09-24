#!/usr/bin/env bash
# Turn work done in this GitHub mirror into patches for the server's repo.
#
#   tools/mirror/export-patches.sh <base> <branch> <out-dir>
#
# <base> is the mirror commit the work started from (usually the commit that
# last ran tools/mirror/export.py), <branch> is the finished work. Every commit
# becomes one patch with its message intact — including its `Ayar-Update:`
# trailer — limited to the product files. Files that exist only in the mirror
# (CLAUDE.md, README.md, .env.example, .gitignore, .claude/, tools/mirror/, …)
# are left out, so they never land on the server.
#
# On the server, as the normal agent, in a clean /opt/mohsen-app:
#   git am -3 <out-dir>/*.patch
# then the usual `sudo ayar-test-deploy`. Two hunks are redacted in the mirror
# (see docs/MIRROR.md); a patch that edits exactly those lines must be fixed by
# hand before applying — `git am -3` stops on them rather than guessing.
set -euo pipefail

if [ $# -ne 3 ]; then
  sed -n '2,17p' "$0"
  exit 2
fi
base=$1 branch=$2 out=$3
mkdir -p "$out"

git format-patch --quiet --output-directory "$out" "$base..$branch" -- . \
  ':(exclude)CLAUDE.md' ':(exclude)AGENTS.md' ':(exclude)README.md' \
  ':(exclude).env.example' ':(exclude).gitignore' ':(exclude).claude' \
  ':(exclude)tools/mirror' ':(exclude)scripts/cloud-setup.sh' \
  ':(exclude)requirements-dev.txt' ':(exclude)docs/MIRROR.md'

count=$(find "$out" -maxdepth 1 -name '*.patch' | wc -l)
echo "$count patch(es) in $out"
# A product commit with no trailer will be refused by ayar_queue on the server.
for p in "$out"/*.patch; do
  [ -e "$p" ] || continue
  if git apply --numstat "$p" | awk '{print $3}' |
     grep -qE '^(gold_|ayar_|Dockerfile$|public/gold|public/ayar-|gold-fonts/)' &&
     ! grep -qiE '^Ayar-Update:' "$p"; then
    echo "WARNING: $(basename "$p") touches عیار files but has no Ayar-Update trailer" >&2
  fi
done
