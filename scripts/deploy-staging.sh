#!/usr/bin/env bash
# Deploy the API and the two workers to the STAGING stack on the same VPS as production
# (https://stg-app.sparktal.com, under /api, /_allauth, /ws, /admin and /static). Like
# scripts/deploy.sh it builds the image here and ships it over SSH, but the commit does not
# have to be pushed: staging exists to try work before it reaches main on GitHub. For the same
# reason scripts/predeploy-check.sh does not run here.
# compose.prod.yaml is copied from the commit; .env.production and compose.vps.yaml in $DIR
# are staging's own and never leave the VPS.
#
#   scripts/deploy-staging.sh             deploy HEAD
#   scripts/deploy-staging.sh <commit>    deploy that commit
#
# <commit> may be from before the queue split (no worker-io in its compose.prod.yaml). worker-io is
# then removed, with the beat inside it, and `beat` starts again. Migrations stay applied.
#
# DEPLOY_HOST, DEPLOY_SSH_KEY and DEPLOY_DIR point it at another box or folder. It stops when the
# VPS has less than 3 GB free; MIN_FREE_KB overrides that, for tests and emergencies.
#
# The staging stack is the production compose file run with STACK_NAME=sparktal-stg and
# IMAGE_TAG=stg (set in $DIR/.env.production): its own project, containers, volumes and image.
# Copy the production database into it with scripts/staging-copy-prod-db.sh.
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"
DIR="${DEPLOY_DIR:-/srv/sparktal-stg/sparktal-be}"
IMAGE=sparktal-be:stg

die() { echo "deploy-staging: $*" >&2; exit 1; }
# A connection that stays silent for a minute counts as dropped; ssh then exits 255.
vps() {
  ssh -i "$KEY" -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$HOST" "$@"
}

# check_disk: stop, with nothing on the VPS changed yet, unless it has room for one more image next
# to the ones it keeps.
check_disk() {
  local free
  free=$(vps df -Pk / | awk 'NR == 2 {print $4}') || free=
  case "$free" in
    "" | *[!0-9]*) die "could not read the free disk space on the VPS (df -Pk /)" ;;
  esac
  [ "$free" -ge "${MIN_FREE_KB:-3145728}" ] \
    || die "only $((free / 1024)) MB free on the VPS; run: docker image prune -f && docker builder prune -af (never --volumes)"
}

# Runs on the VPS in $DIR with the compose file of the commit on stdin. It is rendered under a
# temporary name, with the override and the env file that are there, so that nothing is shipped or
# overwritten when they do not fit: compose.vps.yaml wins over compose.prod.yaml, and a `command:`
# left in it would take queues or beat away from a worker (exit status 3), and a worker-io block would
# make going back to a release from before the queue split fail (exit status 4). Both are checked
# only for a release that has worker-io ($split); any release must be readable.
# shellcheck disable=SC2016  # runs on the VPS: nothing here may expand on this machine
COMPOSE_CHECK='trap "rm -f compose.prod.yaml.check" EXIT
cat > compose.prod.yaml.check || exit 2
files="-f compose.prod.yaml.check"
[ ! -f compose.vps.yaml ] || files="$files -f compose.vps.yaml"
config=$(docker compose --env-file .env.production $files config) || exit 2
[ "$split" = yes ] || exit 0
if [ -f compose.vps.yaml ] \
  && grep -qE "^([^#]*[^[:alnum:]_#-])?worker-io[^[:alnum:]_:-]*:([[:space:]]|\$)" compose.vps.yaml; then
  exit 4
fi
# Compose may fold a long command over several lines.
config=$(printf "%s\n" "$config" | tr -s "[:space:]" " ")
printf "%s\n" "$config" | grep -q "default,llm" || exit 3
printf "%s\n" "$config" | grep -q -e "exec celery -A config worker -l info -Q io -P threads --concurrency=[0-9]* -B " || exit 3'

check_compose() {
  local status=0 split=no compose_file
  # Going back to a release from before the queue split must not be refused. Read from the commit,
  # not from the rendered project, so that compose.vps.yaml cannot switch the check off.
  compose_file=$(git show "$sha:compose.prod.yaml") || die "could not read compose.prod.yaml of $sha"
  if grep -q '^  worker-io:' <<< "$compose_file"; then split=yes; fi
  git show "$sha:compose.prod.yaml" | vps "cd $DIR || exit 2
split=$split
$COMPOSE_CHECK" || status=$?
  case "$status" in
    0) ;;
    3) die "fix compose.vps.yaml first: it overrides the command of worker or worker-io; nothing on the VPS changed (DEPLOY-VPSDIME.md §11)" ;;
    4) die "compose.vps.yaml has a worker-io block, with which going back to a release from before the queue split cannot work: remove it and set IO_WORKER_MEM_LIMIT and CELERY_IO_CONCURRENCY in .env.production instead; nothing on the VPS changed (DEPLOY-VPSDIME.md §11)" ;;
    255) die "lost the SSH connection while checking compose.vps.yaml; nothing on the VPS changed, run the deploy again" ;;
    *) die "docker compose could not read the project on the VPS (error above; in compose.vps.yaml a beat block does this with a new commit, a worker-io block with an older one); nothing on the VPS changed" ;;
  esac
}

cd "$(git rev-parse --show-toplevel)"
sha=$(git rev-parse --verify "${1:-HEAD}^{commit}")
docker info > /dev/null 2>&1 || die "Docker is not running"
vps "grep -qx 'STACK_NAME=sparktal-stg' $DIR/.env.production && grep -qx 'IMAGE_TAG=stg' $DIR/.env.production" \
  || die "$DIR/.env.production must set STACK_NAME=sparktal-stg and IMAGE_TAG=stg"

echo "deploy-staging: building ${sha:0:7} for linux/amd64"
git archive --format=tar "$sha" | docker build --platform linux/amd64 --target prod \
  --label org.opencontainers.image.revision="$sha" --build-arg GIT_SHA="$sha" -t "$IMAGE" -

check_disk
check_compose
echo "deploy-staging: shipping the image"
docker save "$IMAGE" | gzip | vps 'gunzip | docker load'
git show "$sha:compose.prod.yaml" | vps "cat > $DIR/compose.prod.yaml"

status=0
vps bash -s -- "$DIR" <<'REMOTE' || status=$?
set -euo pipefail
cd "$1"
compose() {
  local files=(-f compose.prod.yaml)
  [ -f compose.vps.yaml ] && files+=(-f compose.vps.yaml)
  docker compose --env-file .env.production "${files[@]}" "$@"
}
# --remove-orphans takes away the containers of services that are gone: `beat`, or worker-io and its
# beat when going back to a release from before the queue split.
compose up -d --no-build --remove-orphans
for _ in $(seq 1 40); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$(compose ps -q api)")" = healthy ] && exit 0
  sleep 3
done
compose logs --tail=60 migrate api
echo "deploy-staging: api is not healthy after 2 minutes" >&2
exit 1
REMOTE
if [ "$status" -ne 0 ]; then
  echo "deploy-staging: what runs on staging now stays until you stop it: scripts/staging.sh stop" >&2
  exit "$status"
fi
vps docker image prune -f > /dev/null \
  || echo "deploy-staging: WARNING could not remove the old images; run on the VPS: docker image prune -f" >&2
echo "deploy-staging: ${sha:0:7} is live on staging"
echo "deploy-staging: it is running until you stop it: scripts/staging.sh stop"
