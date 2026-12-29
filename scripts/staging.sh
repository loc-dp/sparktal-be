#!/usr/bin/env bash
# Starts, stops or shows the whole staging stack on the VPS: the API with its workers and stores,
# and the web app. Run on the Mac. Production and staging share 4 GB of memory, so staging runs only
# while someone uses it. scripts/deploy-staging.sh of either repository starts its own half.
#
#   scripts/staging.sh start     start both, with the images of the last staging deploys
#   scripts/staging.sh stop      stop both; the data stays, and a reboot leaves them stopped
#   scripts/staging.sh status    list the containers of both
#
# DEPLOY_HOST and DEPLOY_SSH_KEY point it at another box, STAGING_ROOT at another folder there.
# Exit 1: a part of it failed, or the connection dropped and the state is unknown.
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"
STAGING_ROOT="${STAGING_ROOT:-/srv/sparktal-stg}"
API="$STAGING_ROOT/sparktal-be"
WEB="$STAGING_ROOT/sparktal-fe"

# in_stack <folder> <compose arguments>: runs docker compose in that folder on the VPS. Never in a
# folder that is not staging: without STACK_NAME, compose.prod.yaml means the production project.
in_stack() {
  local status=0
  echo "staging: $ACTION $1"
  ssh -i "$KEY" -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$HOST" \
    bash -s -- "$@" <<'REMOTE' || status=$?
set -euo pipefail
cd "$1"
shift
if ! grep -qxE 'STACK_NAME=sparktal(-fe)?-stg' .env.production; then
  echo "staging: $PWD is not a staging folder: no STACK_NAME=sparktal-stg or sparktal-fe-stg in its .env.production" >&2
  exit 1
fi
files=(-f compose.prod.yaml)
[ ! -f compose.vps.yaml ] || files+=(-f compose.vps.yaml)
docker compose --env-file .env.production "${files[@]}" "$@" < /dev/null || exit 1
REMOTE
  if [ "$status" -eq 255 ]; then
    echo "staging: lost the connection to the VPS, so the state is unknown; run: scripts/staging.sh status" >&2
    exit 1
  fi
  [ "$status" -eq 0 ] || { echo "staging: $ACTION failed in $1" >&2; return 1; }
}

ACTION=${1:-}
[ "$#" -eq 1 ] || ACTION=
case "$ACTION" in
  start)
    in_stack "$API" up -d --no-build
    in_stack "$WEB" up -d --no-build
    echo "staging: started; stop it when you are done: scripts/staging.sh stop"
    ;;
  stop)
    failed=0
    in_stack "$WEB" stop || failed=1
    in_stack "$API" stop || failed=1
    exit "$failed"
    ;;
  status)
    failed=0
    in_stack "$API" ps -a || failed=1
    in_stack "$WEB" ps -a || failed=1
    exit "$failed"
    ;;
  *)
    echo "usage: scripts/staging.sh start|stop|status" >&2
    exit 2
    ;;
esac
