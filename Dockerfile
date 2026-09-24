FROM python:3.12-alpine
WORKDIR /app
# Unbuffered stdout so `docker logs` shows prints (tracebacks, migration
# notices, bot status) as they happen instead of holding them in the buffer.
ENV PYTHONUNBUFFERED=1
# ffmpeg: yt-dlp merges best video+audio streams into one mp4 with it (and the
# Telegram bot converts to MP3). nodejs: yt-dlp's EJS challenge solver needs a
# JS runtime or YouTube returns "No video formats found". All run only as
# short-lived subprocesses — image disk cost, zero RAM while idle. Installed
# before COPY so code-only rebuilds reuse this layer.
RUN apk add --no-cache ffmpeg nodejs
# yt-dlp in its own layer, nightly channel (--pre) + yt-dlp-ejs solver scripts:
# YouTube breaks stale versions fast and fixes land in nightly first. Bump
# YTDLP_REV to any new value to force the newest build on the next rebuild
# without re-downloading ffmpeg/nodejs. The /etc/yt-dlp.conf makes EVERY
# yt-dlp invocation (bot, tests, manual shell) use node for JS challenges.
ARG YTDLP_REV=2026-08-11
RUN pip install --no-cache-dir --pre -U yt-dlp yt-dlp-ejs \
    && mkdir -p /app/ytdlp-plugins \
    && printf -- "--js-runtimes node\n--plugin-dirs /app/ytdlp-plugins\n" \
       > /etc/yt-dlp.conf
# curl_cffi gives yt-dlp real browser TLS fingerprints. Instagram's logged-out
# extractor only issues its GraphQL media query when impersonation is available
# (yt_dlp/extractor/instagram.py: "... if self._can_impersonate else None") and
# otherwise falls back to scraping the post page, which is what trips the
# "exceeded the rate-limit for accessing posts anonymously" login redirect.
# Since public Instagram posts are now fetched anonymously by default, this is
# the difference between the normal path working and it being blocked. Ships as
# a prebuilt musllinux wheel (~44MB of bundled libcurl-impersonate); imported
# lazily by yt-dlp, so it costs disk only, never RAM.
# The upper bound is not cosmetic: yt-dlp accepts only 0.5.10 and 0.10.x-0.15.x
# (yt_dlp/networking/_curlcffi.py) and raises ImportError on anything newer, so
# an unpinned install silently yields "impersonate target unavailable" and the
# whole dependency becomes dead weight. Verify with:
#   docker run --rm <image> yt-dlp --list-impersonate-targets
RUN pip install --no-cache-dir 'curl_cffi>=0.10,<0.16'
# Disposable crypto-wallet stack (crypto_wallet.py). Lazily imported at runtime
# so it costs zero RAM until the wallet feature is first used; installed in its
# own layer so a code-only rebuild reuses it. solders/cryptography ship as
# prebuilt wheels on alpine — no Rust toolchain needed at build time.
RUN pip install --no-cache-dir \
    eth-account tronpy embit solders solana cryptography tonsdk
# Private Cloudflare R2 access for the admin file storage adapter.
RUN pip install --no-cache-dir boto3==1.43.52
# EXIF-safe highest-resolution Telegram image normalization for multimodal AI.
RUN pip install --no-cache-dir Pillow
# Exact song recognition needs an acoustic fingerprint, not a multimodal
# model guessing from a noisy clip. ShazamIO 0.4 is the last pure-Python
# fingerprint implementation that builds on musl; its old Pydantic/AnyIO
# requirements conflict with the wallet stack, so keep them in a sealed venv
# and cross the boundary through shazam_provider.py JSON. The endpoint is a
# best-effort provider; an optional official AudD token remains the first
# provider when configured.
RUN python -m venv /opt/shazam-env \
    && /opt/shazam-env/bin/pip install --no-cache-dir 'shazamio==0.4.0.1'
ENV SHAZAM_PYTHON=/opt/shazam-env/bin/python
# Telethon: optional MTProto side-car for the bot (files >20MB in / >50MB out,
# see mtproto.py). Pure-python, imported lazily — zero RAM until first used.
# tgcrypto: C-speed AES-IGE (~88MB/s vs 0.15MB/s pure-python — without it every
# MTProto transfer is CPU-capped at ~160KB/s). No musl wheel, so compile it
# here and drop the toolchain from the final image again.
RUN apk add --no-cache --virtual .tgbuild gcc musl-dev \
    && pip install --no-cache-dir telethon tgcrypto \
    && apk del .tgbuild
# Short git commit baked at build time so the admin live monitor can show it
# (the container has no .git). Can also be overridden at runtime with -e GIT_COMMIT.
ARG GIT_COMMIT=unknown
ENV GIT_COMMIT=$GIT_COMMIT
COPY app.py finance_rates.py telegram_bot.py access_control.py bot_emoji.py gemini_telemetry.py gemini_pricing.py gemini_policy.py gemini_intelligence.py ai_accounts.py text_naturalizer.py ops.py crypto_wallet.py mtproto.py music_library.py music_identify.py shazam_provider.py mohsen_storage.py vault_service.py ghost_monitor.py giveaway_monitor.py tag_monitor.py x_algorithm.py x_advisor.py ./
# GOLD-SHOP-MODULE (temporary, fully removable — docs/GOLD-SHOP-REMOVAL.md)
# gold-fonts/ is the ONLY binary the module ships: a PDF has to carry its own
# font or the receipt arrives as boxes on any machine without a Persian face
# installed. Sahel (SIL OFL), subset per document by gold_pdf.py.
COPY gold_shop.py gold_ai.py gold_pdf.py gold_receipt.py gold_tag.py gold_bot.py gold_import.py gold_push.py ./
COPY ayar_lock.py ayar_releases.py ayar_web.py ayar_gateway.py ayar_features.json ayar_billing.py ayar_billing_worker.py ayar_support.py ayar_support_worker.py ayar_history.py ./
# ayar_outbox is imported by gold_shop, gold_push and gold_bot at module load:
# without it in the image NOTHING starts, the main container included.
COPY ayar_outbox.py ayar_queue.py ayar_control.py ./
COPY gold-fonts ./gold-fonts
# /GOLD-SHOP-MODULE
# Makes --impersonate apply to extractors that ask for "any browser"; without
# it yt-dlp always uses curl_cffi's newest Chrome profile and the bot's
# fingerprint fallback ladder (_IMPERSONATE_LADDER) would be a no-op. The
# --plugin-dirs line in /etc/yt-dlp.conf points here.
COPY ytdlp-plugins ./ytdlp-plugins
COPY pricing_catalog ./pricing_catalog
COPY public ./public
EXPOSE 3000
CMD ["python", "app.py"]
