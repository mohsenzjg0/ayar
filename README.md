# عیار (Ayar)

Gold & jewellery shop accounting (Persian, right-to-left): one ledger for money
and weight, customers and suppliers, receipts, product tags, an AI assistant, a
Telegram bot and the «عیار پرو» plan. In production at `ayardevelop.com`.

This repository is the development mirror of the عیار part of a larger private
server repository. **Read [`CLAUDE.md`](CLAUDE.md) first.** It covers the code
map, how to run the tests, and the release rules. [`docs/MIRROR.md`](docs/MIRROR.md)
explains what is mirrored, what was redacted, and how work goes back to the
server.

## Quick start

```sh
scripts/cloud-setup.sh --force          # link /opt/mohsen-app, commit hook, pip deps
python3 scripts/test-gold-shop.py       # main suite, ~20 s, no network or secrets

set -a; . ./.env.example; set +a
D=$(mktemp -d); ln -s "$PWD/public" "$D/public"; export MOHSEN_BASE_DIR=$D
python3 app.py                          # http://127.0.0.1:3000/apps/gold/login
```

Python 3.10+ (production image: 3.12), standard library plus
`requirements-dev.txt`. Browser suites need Chrome/Chromium on PATH.

## Layout

```
gold_*.py            ledger, AI, receipts, tags, push, bot, import
ayar_*.py            billing, support, history, outbox, release system
ayar_web.py          web-only entrypoint used by the release lanes
ayar_features.json   catalogue of updates (every عیار commit names one)
app.py               host HTTP server (/apps/gold, /api/gold) — shared with the personal app
telegram_bot.py      host bot + Gemini router — shared with the personal app
public/gold*.html    the app, login and landing pages (single-file HTML/CSS/ES5)
public/ayar-*        release centre, service worker
scripts/             test-*, shot-*, profile-*, maintenance scripts
deploy/              ayar CLI, release gateway, Caddyfile, commit hooks
docs/                design records
tools/mirror/        server ⇄ GitHub sync tooling
```

Private. Contains no credentials or customer data; keep it that way.
