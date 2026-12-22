#!/usr/bin/env bash
# Deploy the API, worker and beat to the VPS: build the image here on the Mac, ship it over SSH,
# swap the containers (the one-shot migrate service runs first). The 4GB VPS never builds.
#
#   scripts/deploy.sh             deploy HEAD (it must already be on origin/main)
#   scripts/deploy.sh <commit>    deploy that commit
#   scripts/deploy.sh rollback    put back the image that ran before the last deploy
#
# .github/workflows/deploy-vps.yml runs this same script on a self-hosted runner on the Mac
# once CI passes on main. DEPLOY_HOST and DEPLOY_SSH_KEY point it at another box.
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"
DIR=/srv/sparktal/sparktal-be
IMAGE=sparktal-be:prod
PREVIOUS=sparktal-be:previous

die() { echo "deploy: $*" >&2; exit 1; }
vps() { ssh -i "$KEY" -o BatchMode=yes "$HOST" "$@"; }

# --- Cloudflare IP refresher check (start) ---
# The origin only accepts Cloudflare addresses; a weekly cron job refreshes that list and logs to
# CF_LOG. Nothing alerts when it fails, so every deploy looks at the log and says so. This only
# prints: a missing log, a failed SSH or a stale refresher never stops the deploy.
CF_LOG=/var/log/update-cloudflare-ips.log
# Runs on the VPS as the deploy user with the log path as $1; prints one reason per problem.
# shellcheck disable=SC2016  # runs on the VPS: nothing here may expand on this machine
REFRESHER_CHECK='f=$1
if [ ! -e "$f" ]; then echo "log $f does not exist yet"; exit 0; fi
if [ ! -r "$f" ]; then echo "log $f is not readable by $(id -un)"; exit 0; fi
last=$(tail -n 1 "$f")
if printf "%s" "$last" | grep -qiE "fail|error|refusing"; then
  echo "the last log line reports a problem: $last"
fi
if [ -n "$(find "$f" -mtime +8)" ]; then echo "log not updated for more than 8 days"; fi'
cloudflare_refresher_warning() {
  local out
  out=$(vps bash -s -- "$CF_LOG" <<< "$REFRESHER_CHECK" 2> /dev/null) \
    || out="could not read the refresher log over SSH"
  [ -z "$out" ] || echo "deploy: WARNING Cloudflare IP refresher: $out"
  return 0
}
# --- Cloudflare IP refresher check (end) ---

# The VPS adds compose.vps.yaml (not committed) on top of compose.prod.yaml when it exists.
# shellcheck disable=SC2016  # expands on the VPS
REMOTE_COMPOSE='compose() {
  local files=(-f compose.prod.yaml)
  [ -f compose.vps.yaml ] && files+=(-f compose.vps.yaml)
  docker compose --env-file .env.production "${files[@]}" "$@"
}'

# On the VPS: keep the image the API runs now as $PREVIOUS, so `rollback` can bring it back.
keep_previous() {
  vps bash -s -- "$DIR" "$PREVIOUS" <<REMOTE
set -euo pipefail
cd "\$1"
$REMOTE_COMPOSE
id=\$(compose ps -q api)
[ -z "\$id" ] || docker tag "\$(docker inspect -f '{{.Image}}' "\$id")" "\$2"
REMOTE
}

# On the VPS: start whatever $IMAGE is now and wait for the API's health check.
swap() {
  vps bash -s -- "$DIR" <<REMOTE
set -euo pipefail
cd "\$1"
$REMOTE_COMPOSE
compose up -d --no-build
for _ in \$(seq 1 40); do
  [ "\$(docker inspect -f '{{.State.Health.Status}}' "\$(compose ps -q api)")" = healthy ] && exit 0
  sleep 3
done
compose logs --tail=60 migrate api
echo "deploy: api is not healthy after 2 minutes" >&2
exit 1
REMOTE
}

cloudflare_refresher_warning

if [ "${1:-}" = rollback ]; then
  vps docker image inspect "$PREVIOUS" > /dev/null 2>&1 || die "no $PREVIOUS image on the VPS"
  vps docker tag "$PREVIOUS" "$IMAGE"
  swap
  echo "deploy: rolled back to the previous image (migrations already applied stay applied)"
  exit 0
fi

cd "$(git rev-parse --show-toplevel)"
sha=$(git rev-parse --verify "${1:-HEAD}^{commit}")
git fetch -q origin main
git merge-base --is-ancestor "$sha" origin/main || die "$sha is not on origin/main, push it first"
docker info > /dev/null 2>&1 || die "Docker is not running"

echo "deploy: building ${sha:0:7} for linux/amd64"
git archive --format=tar "$sha" | docker build --platform linux/amd64 --target prod \
  --label org.opencontainers.image.revision="$sha" -t "$IMAGE" -

echo "deploy: shipping the image"
keep_previous
docker save "$IMAGE" | gzip | vps 'gunzip | docker load'

# Keep the VPS checkout on the deployed commit: compose.prod.yaml is read from there.
vps "cd $DIR && git fetch -q origin main && git merge -q --ff-only $sha"
if ! swap; then
  echo "deploy: swap failed; attempting automatic rollback to $PREVIOUS" >&2
  if vps docker image inspect "$PREVIOUS" > /dev/null 2>&1; then
    vps docker tag "$PREVIOUS" "$IMAGE"
    swap || echo "deploy: automatic rollback also failed — inspect VPS manually" >&2
  fi
  exit 1
fi
vps docker image prune -f > /dev/null
echo "deploy: ${sha:0:7} is live"
