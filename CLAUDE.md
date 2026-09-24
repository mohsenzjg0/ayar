# «عیار» (Ayar) — working in this repository

This is the عیار slice of Mohsen's private `mohsen-app` repository, mirrored
for Claude Cloud Sessions. **The server is the source of truth**: nothing here
deploys, and your work reaches customers only after it is brought back to the
server as patches, tested on the test site and published by Mohsen.
`tools/mirror/SOURCE.json` names the server commit this snapshot came from;
`docs/MIRROR.md` explains what is (and is not) mirrored and how work travels
back.

**Every path matches the server's repository**, so a patch made here applies
there unchanged. Keep it that way: don't move, rename or "clean up" files, and
don't rewrite the hardcoded `/opt/mohsen-app` paths (setup links that path to
this checkout instead).

## What عیار is

A gold & jewellery shop ledger for Iranian shops: Persian, right-to-left,
money **and** weight in one book. Customers use `ayardevelop.com`; the test site
is `app.adaniamzo.com/apps/gold`. It was renamed from «زرگر», so **code
identifiers are `gold_*`, `/apps/gold/`, `/api/gold/`, `gs_*` tables** while
everything a user reads says «عیار». Search for both names.

| Area | Files |
|---|---|
| Ledger backend: schema + migrations, own users/login (`gold_session` cookie, CSRF), every `/api/gold/*` route (`route_get` / `route_post`) | `gold_shop.py` (15k lines) |
| «عیار AI» assistant | `gold_ai.py` |
| Receipts (PDF, Sahel font subset from `gold-fonts/`), product tag, web push, Telegram bot @AyarDevelopBot, import from old software | `gold_pdf.py`, `gold_receipt.py`, `gold_tag.py`, `gold_push.py`, `gold_bot.py`, `gold_import.py` |
| «عیار پرو» purchases (card/IBAN + crypto, receipt checking), support tickets, ledger history/rewind | `ayar_billing*.py`, `ayar_support*.py`, `ayar_history.py` |
| Test lane can't reach customers (email/push/bot go to an outbox), ledger lock | `ayar_outbox.py`, `ayar_lock.py` |
| Release system: three lanes, update queue, «مرکز انتشار» gateway (port 3081), publish, notifications, `ayar` CLI | `ayar_releases.py`, `ayar_gateway.py`, `ayar_lanes.py`, `ayar_queue.py`, `ayar_control.py`, `ayar_publish.py`, `ayar_gate.py`, `ayar_notify.py`, `deploy/ayar.py`, `deploy/ayar_release.py` |
| Update catalogue (every change ships under one of these ids) | `ayar_features.json` |
| Web-only entrypoint the release lanes run (no bot, no schedulers) | `ayar_web.py` |
| The app (one file each: markup + CSS + ES5 JS, no build step) | `public/gold.html` (25k lines), `public/gold-login.html`, `public/gold-landing.html` |
| Release centre UI, PWA worker, fonts, icons | `public/ayar-centre.html`, `public/ayar-releases.html`, `public/ayar-service-worker.js`, `public/pwa.js`, `public/service-worker.js`, `public/fonts/`, `public/icons/ayar-*` |
| Docs | `docs/AYAR-SAFE-RELEASES.md`, `docs/GOLD-SHOP-REMOVAL.md`, `docs/AYAR-PASSWORD-RECOVERY.md`, `docs/AYAR_PRODUCT_TAG_PLAN.md`, `docs/ai-model-routing.md` |

**The host process.** On the server عیار runs inside `app.py` — a hand-written
`BaseHTTPRequestHandler`, no web framework, routes are string matches (grep for
the path to find one) — which hands `/apps/gold` and `/api/gold` to
`gold_shop.route_get/route_post`. `telegram_bot.py` owns the Gemini client;
`gold_ai`, billing and support reach it through `sys.modules["telegram_bot"]`
(deliberately not an import), and it starts the عیار bot and workers.

**The other root modules** (music, wallet, notes, X monitors, Shazam, …) belong
to Mohsen's personal app. They are here only because `app.py` /
`telegram_bot.py` import them and the Dockerfile copies them. Leave them alone
in عیار work.

## Setup

`scripts/cloud-setup.sh` runs by itself when a cloud session starts
(`.claude/settings.json`, only when `CLAUDE_CODE_REMOTE=true`). Anywhere else:
`scripts/cloud-setup.sh --force`. It:

1. links `/opt/mohsen-app` → this checkout (about a hundred scripts and
   `AYAR_REPO`'s default name that path); an existing directory is never touched,
2. installs `deploy/hooks/commit-msg` (the `Ayar-Update` rule below),
3. `pip install -r requirements-dev.txt` (Pillow, cryptography, tzdata).

No secrets are needed. Tests make their own throwaway data directories and
never read `.env`.

## Running things

Each suite is a plain script: it prints `PASS`/`✓` and `FAIL`/`✗` lines and
exits non-zero on failure. Each finishes in under 30 s.

```sh
python3 scripts/test-gold-shop.py          # the main ledger/API suite (476 checks)
python3 scripts/test-ayar-release.py       # release system (no docker or network)
python3 scripts/test-gold-receipt.py       # receipts / PDF
python3 scripts/test-ayar-billing.py       # «عیار پرو» billing
node scripts/test-gold-render.js           # renders gold.html's cards without a browser
python3 scripts/check-dead-actions.py      # data-act buttons nobody handles
```

- HTTP suites boot a private `app.py` on a free port via
  `scripts/_test_server_harness.py` (`IsolatedServer`). POSTs to `/api/gold/`
  need the CSRF header: use `post_as(opener, base_url, path, body)` from the
  harness — a second cookie jar needs its own token.
- Browser suites (`*-browser.py`, `shot-*`, `profile-*`, `check-inline-js.py`)
  need Chrome/Chromium on PATH (`scripts/_cdp_driver.py`). Always give
  `HeadlessChromium` a temporary `profile_dir`, or it writes a `None/` folder.
- Check inline JS with `python3 scripts/check-inline-js.py public/gold.html`
  (runs in Chromium). Old `node --check` builds reject modern syntax that the
  other pages use.

**Baseline for this snapshot** (37 non-browser suites run on the server at the
snapshot commit, network off): 33 pass. Four failures were already there
before this mirror, so don't chase them as regressions: `test-coin-transfer-conversion.py`
(1 check), `test-gold-import.py` (needs a private backup sample via
`GOLD_IMPORT_SAMPLE`), `test-production-update.py` (stale fixture: GoldError),
`tests/test-ayar-preview-caddy.py` (needs `caddy`; route count differs).
Browser suites were not part of that run.

Run a server by hand (either works; see `.env.example`):

```sh
set -a; . ./.env.example; set +a
D=$(mktemp -d); ln -s "$PWD/public" "$D/public"; export MOHSEN_BASE_DIR=$D
python3 app.py                         # full host on :3000 → /apps/gold/login
PORT=3001 python3 ayar_web.py          # web-only, AYAR_ISOLATED=1 makes its own schema
```

## The rules you cannot get around

1. **Every commit touching an عیار file declares its update.** Put
   `Ayar-Update: <id>` in the commit message, and the id must already exist in
   `ayar_features.json` (`id`, `title`, `detail`, `area`, `risk`; title and
   detail in Persian, for Mohsen). Add the catalogue entry in the **same**
   commit as the code. The hook refuses anything else, and on the server
   `ayar_queue.select` refuses to publish past an unnamed commit. Triggering
   files: `gold_*`, `ayar_*`, `Dockerfile`, `ayar_features.json`,
   `public/gold*`, `public/ayar-*`, `gold-fonts/`. One update per concern, not
   five fixes under one name.
2. **You cannot deploy or publish, and must not try.** There is no production
   access from here. On the server, `sudo ayar-test-deploy` puts committed code
   on the test site, and only Mohsen publishes, in «مرکز انتشار», with a code
   that reaches only his Telegram. He also writes the release notes.
3. **`ayar_lanes.schema_digest` must stay byte-identical to
   `ayar_web.schema_digest`.** If they drift, every container exits at boot with
   «Ayar schema mismatch».
4. **Nothing migrates the customer ledger except publish.** Production runs with
   `AYAR_SKIP_MIGRATIONS=1`; a migration is rehearsed on a copy and applied once,
   inside publish.
5. **`F('id')` is legacy.** The existing call sites still work (they read
   `release_features`), but write no new ones. Code in the published commit is
   code that ships; the queue decides what reaches customers.
6. **The test site cannot reach a customer.** It runs with the placeholder
   `outbox-not-a-real-credential`, and every email, push and bot message lands
   in the outbox. Never "fix" this by wiring real credentials into a lane.
7. **Never commit secrets or data**: `.env`, keys, tokens, `data/`, `*.sqlite`,
   backups, logs, real customer names/phones. `.gitignore` covers the usual
   shapes, but check your diff anyway.

## Things that bite

- **Ownership**: every `gs_*` table has an `owner`, and it always comes from the
  session, never from the request body. Owner `0` is the admin's own ledger.
- `gold.html` builds markup inside JS template literals. A backtick anywhere in
  that markup, even in an HTML comment, ends the string and the page renders
  empty.
- `gold.html` is ES5 on purpose (`test-gold-render.js` runs it in a stubbed VM).
- Amounts are exact; weights use three decimals; the business day is Tehran time.
- The admin console, `/apps/gold/login` and the landing page are separate front
  doors. A shopkeeper must never be sent to the personal app's `/login`.
- A POST from a test page must go through the app's own `api()` helper, which
  carries the CSRF token. A bare `fetch` gets a 403, which looks like a product bug.
