#!/usr/bin/env bash
# Deploy the API, worker and beat to the STAGING stack on the same VPS as production
# (https://stg-app.sparktal.com, under /api, /_allauth, /ws, /admin and /static). Like
# scripts/deploy.sh it builds the image here and ships it over SSH, but the commit does not
# have to be pushed: staging exists to try work before it reaches main on GitHub.
# compose.prod.yaml is copied from the commit; .env.production and compose.vps.yaml in $DIR
# are staging's own and never leave the VPS.
#
#   scripts/deploy-staging.sh             deploy HEAD
#   scripts/deploy-staging.sh <commit>    deploy that commit
#
# The staging stack is the production compose file run with STACK_NAME=sparktal-stg and
# IMAGE_TAG=stg (set in $DIR/.env.production): its own project, containers, volumes and image.
# Copy the production database into it with scripts/staging-copy-prod-db.sh.
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"
DIR=/srv/sparktal-stg/sparktal-be
IMAGE=sparktal-be:stg

die() { echo "deploy-staging: $*" >&2; exit 1; }
vps() { ssh -i "$KEY" -o BatchMode=yes "$HOST" "$@"; }

cd "$(git rev-parse --show-toplevel)"
sha=$(git rev-parse --verify "${1:-HEAD}^{commit}")
docker info > /dev/null 2>&1 || die "Docker is not running"
vps "grep -qx 'STACK_NAME=sparktal-stg' $DIR/.env.production && grep -qx 'IMAGE_TAG=stg' $DIR/.env.production" \
  || die "$DIR/.env.production must set STACK_NAME=sparktal-stg and IMAGE_TAG=stg"

echo "deploy-staging: building ${sha:0:7} for linux/amd64"
git archive --format=tar "$sha" | docker build --platform linux/amd64 --target prod \
  --label org.opencontainers.image.revision="$sha" -t "$IMAGE" -

echo "deploy-staging: shipping the image"
docker save "$IMAGE" | gzip | vps 'gunzip | docker load'
git show "$sha:compose.prod.yaml" | vps "cat > $DIR/compose.prod.yaml"

vps bash -s -- "$DIR" <<'REMOTE'
set -euo pipefail
cd "$1"
compose() {
  local files=(-f compose.prod.yaml)
  [ -f compose.vps.yaml ] && files+=(-f compose.vps.yaml)
  docker compose --env-file .env.production "${files[@]}" "$@"
}
compose up -d --no-build
for _ in $(seq 1 40); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -q api)")" = healthy ] && exit 0
  sleep 3
done
compose logs --tail=60 migrate api
echo "deploy-staging: api is not healthy after 2 minutes" >&2
exit 1
REMOTE
vps docker image prune -f > /dev/null
echo "deploy-staging: ${sha:0:7} is live on staging"
