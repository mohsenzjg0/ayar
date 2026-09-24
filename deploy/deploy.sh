#!/usr/bin/env bash
# Canonical Mohsen deploy.  All destructive lifecycle work is bounded and is
# reachable only after disk preflight and post-deploy health verification.
set -Eeuo pipefail
umask 077

# This script deploys the PERSONAL app. It no longer has anything to say about
# عیار: customers are served by the stable lane and the test site by the test
# lane, neither of which this container is. The old refusal here (and its
# AYAR_MAINTENANCE_DEPLOY escape hatch) guarded a world where one container was
# both the admin app and the test site; that world is gone, and keeping a
# bypass flag around for it would be keeping a door with nothing behind it.

if command -v nsenter >/dev/null 2>&1 && ! ip link show dev ens3 >/dev/null 2>&1; then
  if nsenter -t 1 -n ip link show dev ens3 >/dev/null 2>&1; then
    exec nsenter -t 1 -n "$0" "$@"
  fi
fi

APP_DIR=/opt/mohsen-app
IMAGE=mohsen-system:latest
R2_ENV=/root/.config/mohsen/r2.env
CONTAINER=mohsen-system
source "$APP_DIR/deploy/disk-protection.sh"

disk_preflight
# The shop has a dedicated provider-routed address.  Install its networkd
# drop-in before every release so a restored host cannot deploy a healthy app
# behind an address that disappears on the next `netplan apply` or reboot.
"$APP_DIR/deploy/install-ayar-network.sh"
PREBUILD_MANIFEST=$(capture_deploy_manifest prebuild)
GIT_COMMIT=$(git -C "$APP_DIR" rev-parse HEAD)
SHORT_COMMIT=$(git -C "$APP_DIR" rev-parse --short=7 HEAD)
CANDIDATE_TAG=$(candidate_tag "$SHORT_COMMIT")
PREVIOUS_ACTIVE_ID=$(docker inspect -f '{{.Image}}' "$CONTAINER")
OLD_ROLLBACK_ID=$(image_id mohsen-system:rollback || true)
OLD_EMERGENCY_ID=$(image_id mohsen-system:candidate-20260730-183833 || true)

[[ $(stat -c '%a' "$R2_ENV") == 600 ]] || {
  echo "R2 environment file is missing or does not have mode 600" >&2
  exit 1
}

echo "Building unique candidate $CANDIDATE_TAG"
docker build --build-arg GIT_COMMIT="$GIT_COMMIT" -t "$CANDIDATE_TAG" "$APP_DIR"
FREE_AFTER_BUILD=$(disk_free_bytes)
POSTBUILD_MANIFEST=$(capture_deploy_manifest postbuild)

# Image-local syntax checks are non-mutating and do not start the application.
docker run --rm --entrypoint python "$CANDIDATE_TAG" -m py_compile \
  app.py finance_rates.py telegram_bot.py access_control.py gemini_telemetry.py gemini_pricing.py gemini_policy.py ai_accounts.py text_naturalizer.py ops.py crypto_wallet.py mtproto.py music_library.py music_identify.py shazam_provider.py mohsen_storage.py vault_service.py ghost_monitor.py giveaway_monitor.py tag_monitor.py x_algorithm.py x_advisor.py
docker run --rm --entrypoint python "$CANDIDATE_TAG" -c \
  'import app, telegram_bot, gemini_telemetry, gemini_pricing, gemini_policy; gemini_pricing.validate_catalog_file()'
# «اکانت‌های هوش مصنوعی»: telegram_bot imports ai_accounts at module level, so a
# forgotten COPY would be a bot that never starts. This turns it into a failed
# build, and also proves the lane is wired to the key store rather than opening
# `gemini_keys` behind its back.
docker run --rm --entrypoint python "$CANDIDATE_TAG" -c \
  'import telegram_bot, ai_accounts
assert ai_accounts.configured(), "the lane is not wired to the key store"
assert ai_accounts.is_account_model("@ac/gemini-3.8-flash-low")
assert not ai_accounts.lane_enabled(), "the lane must default to off"'
# GOLD-SHOP-MODULE (temporary, fully removable — docs/GOLD-SHOP-REMOVAL.md)
# gold_bot.py is imported lazily at runtime, so a forgotten COPY would show up
# as a bot that never starts rather than as a failed build. This line is what
# turns that back into a build failure.
# gold_import.py is imported lazily too — only when a shop actually uploads a
# backup — so a forgotten COPY would surface as a wizard that dies on the
# first tap instead of as a failed build.
# gold_push.py is the worst of the three: it is imported only when a
# notification is actually being SENT, on a background thread that swallows
# its own exceptions — a forgotten COPY there is a phone that silently never
# rings and a log that says nothing. The import check below is the only place
# that can catch it.
# gold_ai.py is the fourth of the same shape and the quietest yet: it is
# imported inside the route and inside `_state_snapshot`, so a forgotten COPY
# would take out the WHOLE state call for every user of the shop — not just
# the AI screen. The import check below is what turns that into a failed
# build instead of a dead app.
docker run --rm --entrypoint python "$CANDIDATE_TAG" -m py_compile \
  gold_shop.py gold_ai.py gold_pdf.py gold_receipt.py gold_tag.py gold_bot.py \
  gold_import.py gold_push.py ayar_billing.py ayar_billing_worker.py
# «خرید عیار پرو»: the billing module is imported lazily by gold_shop and the
# worker by the bot's start(); both must exist in the image or a purchase dies
# on its first tap instead of failing this build.
docker run --rm --entrypoint python "$CANDIDATE_TAG" -c \
  'import ayar_billing, ayar_billing_worker; assert len(ayar_billing.ASSETS) == 6'
docker run --rm --entrypoint python "$CANDIDATE_TAG" -c \
  'import gold_push; assert gold_push.available(), "web push crypto missing"'
docker run --rm --entrypoint python "$CANDIDATE_TAG" -c \
  'import gold_ai; assert gold_ai.MODEL == "gemini-3.5-flash-lite"'
# /GOLD-SHOP-MODULE

docker rm -f "$CONTAINER" 2>/dev/null || true
docker run -d \
  --name "$CONTAINER" \
  --restart unless-stopped \
  --log-driver json-file \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  `# This box has ONE core, and the next deploy's image build competes for it` \
  `# with the live bot. Double the default share so the running system keeps` \
  `# answering while a build is in progress instead of crawling to a stop.` \
  --cpu-shares 2048 \
  --env-file "$APP_DIR/.env" \
  --env-file "$R2_ENV" \
  -e GIT_COMMIT="$GIT_COMMIT" \
  `# This container is NO LONGER the test site: app.adaniamzo.com/apps/gold` \
  `# and /api/gold/* go to the release gateway and are answered by the test` \
  `# LANE, which has its own container and its own copy of the ledger. What` \
  `# stays here is the shared AI service, the عیار bot poller, and the` \
  `# personal app. The flag is kept so those keep seeing every feature.` \
  -e AYAR_PREVIEW_ALL=1 \
  `# It opens the customers' ledger, and it runs HEAD — code that has not` \
  `# been published yet. Without this it would apply that code's migrations` \
  `# to the real book at startup, ahead of any publish, which is exactly how` \
  `# the silver incident reached customers. Migrating is now a deliberate` \
  `# step inside publish (ayar_publish.apply_migrations), after the same` \
  `# migration has been proven on a copy and the book has been snapshotted.` \
  -e AYAR_SKIP_MIGRATIONS=1 \
  -p 127.0.0.1:3000:3000 \
  -v "$APP_DIR/data":/app/data \
  `# Read-only so the backup can reach the release control plane. It is the` \
  `# only record of which commit customers run besides the git ref, and the` \
  `# retired system's store went unbacked-up for four days before anyone` \
  `# noticed the same gap.` \
  -v /var/lib/ayar-release:/host/var/lib/ayar-release:ro \
  -v /root/mohsen-backups:/root/mohsen-backups \
  -v "$APP_DIR":/host/opt/mohsen-app:ro \
  -v /etc/caddy:/host/etc/caddy:ro \
  -v /etc/x-ui:/host/etc/x-ui:ro \
  -v /usr/local/x-ui:/host/usr/local/x-ui:ro \
  -v /etc/systemd/system:/host/etc/systemd/system:ro \
  -v /etc/cron.weekly:/host/etc/cron.weekly:ro \
  -v /etc/os-release:/host/etc/os-release:ro \
  -v /root/.config/mohsen:/host/root/config-mohsen:ro \
  -v /var/lib/caddy:/host/var/lib/caddy:ro \
  `# Read-only, and only so the full backup can carry it: the release` \
  `# control database is the ONLY record of what customers are running,` \
  `# which updates are published and when. It was outside every backup.` \
  -v /var/lib/ayar-releases:/host/var/lib/ayar-releases:ro \
  "$CANDIDATE_TAG"

healthy=0
for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 http://127.0.0.1:3000/api/health >/dev/null; then healthy=1; break; fi
  sleep 1
done
if (( healthy == 0 )); then
  echo "DEPLOY_FAILED: candidate health check failed; no cleanup performed." >&2
  print_rollback_instructions "$PREVIOUS_ACTIVE_ID" "$CONTAINER" "$APP_DIR" "$R2_ENV"
  exit 1
fi
[[ $(docker inspect -f '{{.State.Status}}' "$CONTAINER") == running ]] || {
  echo "DEPLOY_FAILED: candidate container is not running." >&2
  print_rollback_instructions "$PREVIOUS_ACTIVE_ID" "$CONTAINER" "$APP_DIR" "$R2_ENV"
  exit 1
}
CANDIDATE_ID=$(docker inspect -f '{{.Image}}' "$CONTAINER")
[[ "$CANDIDATE_ID" == "$(image_id "$CANDIDATE_TAG")" ]] || {
  echo "DEPLOY_FAILED: active candidate image mismatch." >&2
  print_rollback_instructions "$PREVIOUS_ACTIVE_ID" "$CONTAINER" "$APP_DIR" "$R2_ENV"
  exit 1
}

# Verification succeeded: anchor the previous active image before changing any
# canonical tag, preserve the old rollback image, then promote and verify.
prepare_previous_active_anchor "$PREVIOUS_ACTIVE_ID" "$SHORT_COMMIT"
preserve_old_rollback "$OLD_ROLLBACK_ID" "$PREVIOUS_ACTIVE_ID" "$SHORT_COMMIT"
promote_verified_candidate "$CANDIDATE_ID" "$CANDIDATE_TAG" "$PREVIOUS_ACTIVE_ID" "$PREVIOUS_ACTIVE_ANCHOR"
verify_protected_deploy_images "$CANDIDATE_ID" "$PREVIOUS_ACTIVE_ID" "$OLD_EMERGENCY_ID" || {
  echo 'DEPLOY_FAILED: protected image verification failed; no cleanup.' >&2
  exit 1
}

POSTDEPLOY_MANIFEST=$(capture_deploy_manifest postdeploy)
FREE_AFTER_DEPLOY=$(disk_free_bytes)
RESTART_COUNT=$(docker inspect -f '{{.RestartCount}}' "$CONTAINER")
[[ $(image_id "$IMAGE") == "$CANDIDATE_ID" ]] || { echo "DEPLOY_FAILED: latest tag mismatch" >&2; exit 1; }

# Keep active + previous active + the previous rollback ID when distinct.
# Cleanup is optional maintenance after health verification.  The helper
# protects canonical tags and treats individual rm failures as warnings.
cleanup_old_mohsen_images "$CANDIDATE_ID" "$PREVIOUS_ACTIVE_ID" "$OLD_ROLLBACK_ID" "$OLD_EMERGENCY_ID" "$CANDIDATE_TAG" "mohsen-system:candidate-20260730-183833" "$OLD_ROLLBACK_FALLBACK_TAG"
bounded_build_cache_cleanup
POSTCLEAN_MANIFEST=$(capture_deploy_manifest postcleanup)
FREE_AFTER_CLEANUP=$(disk_free_bytes)
NET_GROWTH=$((FREE_BEFORE_BUILD - FREE_AFTER_CLEANUP))
if (( NET_GROWTH > 2147483648 )); then
  echo "WARNING: net disk growth exceeds 2 GiB: $NET_GROWTH bytes" >&2
fi

echo "Deployed $CANDIDATE_TAG (git $GIT_COMMIT)"
echo "manifests=$PREBUILD_MANIFEST,$POSTBUILD_MANIFEST,$POSTDEPLOY_MANIFEST,$POSTCLEAN_MANIFEST"
echo "active_image=$CANDIDATE_ID rollback_image=$(image_id mohsen-system:rollback) restart_count=$RESTART_COUNT"
echo "free_before_build=$FREE_BEFORE_BUILD free_after_build=$FREE_AFTER_BUILD free_after_deploy=$FREE_AFTER_DEPLOY free_after_cleanup=$FREE_AFTER_CLEANUP net_growth=$NET_GROWTH"
