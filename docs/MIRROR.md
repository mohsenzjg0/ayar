# How this mirror relates to the server

The server (`/opt/mohsen-app`, repository `mohsen-app`) is the only place عیار
is built, tested on the test site and published. This GitHub repository is a
**sanitized slice** of it for development in Claude Cloud Sessions.

- Snapshot commit: `tools/mirror/SOURCE.json`
- Mirrored files: `tools/mirror/MANIFEST.txt` (same paths as on the server)
- The server's git history was **not** copied: this repository starts from one
  clean commit. See «Why no history» below.

## What is mirrored

| Kept | Why |
|---|---|
| Every root `*.py`, `Dockerfile`, `.dockerignore`, `ayar_features.json` | `app.py` hosts `/apps/gold`, `telegram_bot.py` hosts the bot, AI and workers, the test harness boots `app.py`, and the image copies them all |
| `public/gold*`, `public/ayar-*`, `public/fonts/`, `public/icons/ayar-*`, `public/pwa.js`, `public/service-worker.js`, `public/install.html` | everything the عیار pages and `gold_shop.py` serve |
| `gold-fonts/`, `pricing_catalog/`, `ytdlp-plugins/`, `design/ayar-*` | copied into the image / source artwork |
| `scripts/*gold*`, `scripts/*ayar*` + the helpers and unnamed عیار suites listed in `tools/mirror/export.py` | tests, screenshots, profilers, maintenance scripts |
| `tests/*ayar*`, `deploy/*ayar*`, `deploy/{Caddyfile,deploy.sh,install-agent-user.sh}`, `deploy/hooks/` | release system, routing, the trailer hook |
| `docs/AYAR-*`, `docs/GOLD-SHOP-REMOVAL.md`, `docs/ai-model-routing.md` | design records |

**Left on the server**: the Android app, the personal app's pages, scripts and
tests (notes, finance, music, wallet, comments, X), `notes_app/`, `ops/`, the
codebase-memory and Codex server plumbing, backup units, the server's network
configuration, and all conversation exports. Never mirrored, whatever a rule
says: `.env*`, `data/`, databases, backups, vault, logs, keys.

**Files that exist only here**: `CLAUDE.md`, `AGENTS.md`, `README.md`,
`.env.example`, `.gitignore`, `.claude/settings.json`, `requirements-dev.txt`,
`scripts/cloud-setup.sh`, `docs/MIRROR.md`, `tools/mirror/`. The server's own
`CLAUDE.md`/`AGENTS.md`/`.gitignore` describe the server and are not copied.

## Redactions (the only lines that differ from the server)

| File | Server has | Mirror has |
|---|---|---|
| `ai_accounts.py` | Google's public installed-app OAuth client secret for Antigravity (a literal) | `os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "")` plus `import os` |
| `deploy/Caddyfile` | the two origin IPs behind Cloudflare in `bind` lines | `192.0.2.10` / `192.0.2.20` (RFC 5737 documentation addresses) |

Leave these hunks alone. A patch that edits exactly those lines will not apply
on the server as-is and has to be fixed by hand.

Personal-but-not-secret configuration was **kept on purpose**, because
changing it would change what customers see: the IBAN and card number shown on
«عیار پرو» invoices (`ayar_billing.py`, tests), the support-ticket destination
address (`gold_shop.py`), and the admin username. The repository must stay
private.

## Secret scan performed for this snapshot

1. `gitleaks` 8.30.1 (`dir` mode) over the mirrored tree: only false
   positives (`_ROUNDED_KEY = "prices_rounded_v1"`, `key=key`, a TON key-prefix
   expression) after the `ai_accounts.py` redaction.
2. Every credential-shaped value in the server's `.env`, release env files and
   running containers' environments was searched for literally in the tree:
   none present. The only match was the test lane's
   `outbox-not-a-real-credential` placeholder, which `ayar_outbox.py` defines.
3. Pattern sweep for keys, tokens, private keys, JWTs, emails, phone numbers,
   IBANs/cards, crypto addresses and IPs. Phones and emails are fixtures
   (`0912000…`, `example.com`); crypto addresses are public token contracts.
4. `tools/mirror/export.py` refuses to write a mirror containing a Google API
   key, Telegram bot token, Resend key, `GOCSPX-` secret or private-key block.

### Why no history

`gitleaks` over the server's full history (697 commits) found the same OAuth
client literal in `ai_accounts.py`'s history, plus fixture-only hits. Rewriting
history on the live repository was out of the question, and the personal app's
history is not عیار's to publish, so the mirror starts from a clean snapshot.
`git log` on the server is where the "why" of older changes lives. The
per-update reasoning is also in `ayar_features.json`.

## Refreshing the mirror from the server (server → GitHub)

On the server, in a clone of this repository (never inside `/opt/mohsen-app`):

```sh
python3 tools/mirror/export.py --source /opt/mohsen-app --rev HEAD --dest . --dry-run
python3 tools/mirror/export.py --source /opt/mohsen-app --rev HEAD --dest .
gitleaks dir --redact .            # must report only the known false positives
git add -A && git commit -m "mirror: mohsen-app@<short sha>"
```

The exporter reads committed content straight out of git (never the working
tree), keeps the paths above, re-applies both redactions, deletes files the
server deleted, and records the new source commit. If this repository has work
the server hasn't taken yet, bring that back first (below). Otherwise the
refresh will overwrite it.

## Bringing work back (GitHub → server)

```sh
# in a clone of this repository, on the server
tools/mirror/export-patches.sh <mirror-base-commit> origin/<branch> /tmp/ayar-patches
# in /opt/mohsen-app, clean worktree, as the normal agent
git am -3 /tmp/ayar-patches/*.patch
sudo ayar-test-deploy
```

Patches keep each commit's message, including its `Ayar-Update:` trailer, and
leave out the mirror-only files. After the work is merged on the server,
refresh the mirror so both sides share a base again.
