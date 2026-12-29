#!/usr/bin/env bash
# Runs scripts/staging.sh against a fake VPS: ssh and docker are stand-ins found first on PATH, so
# nothing here needs the network, SSH or a Docker daemon. Also reads the cron job that does the same
# on the VPS, ops/cron/sparktal-staging-stop, and runs its command the same way.
#
#   bash scripts/tests/test_staging.sh     stops, non-zero, at the first failed case
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
T=
CASE=
STATUS=0
PASSED=0
trap '[ -z "$T" ] || rm -rf "$T"' EXIT

new_case() {
  finish_case
  CASE=$1
  T=$(mktemp -d)
  mkdir -p "$T/bin" "$T/stg/sparktal-be" "$T/stg/sparktal-fe"
  echo STACK_NAME=sparktal-stg > "$T/stg/sparktal-be/.env.production"
  echo STACK_NAME=sparktal-fe-stg > "$T/stg/sparktal-fe/.env.production"
  : > "$T/calls.log"
  cat > "$T/bin/ssh" <<'FAKE'
#!/usr/bin/env bash
# Runs the remote command here. FAKE_SSH_DROP=1: the connection drops.
while [ "$1" = -i ] || [ "$1" = -o ]; do shift 2; done
shift # the host
[ -z "${FAKE_SSH_DROP:-}" ] || { cat > /dev/null; echo "ssh: Connection closed" >&2; exit 255; }
exec bash -c "$*"
FAKE
  cat > "$T/bin/docker" <<'FAKE'
#!/usr/bin/env bash
# One line per call: the folder it ran in, then the arguments. FAKE_DOCKER_FAIL=<text>: a line that
# contains it fails. Empties stdin, as some compose commands do: a script read from it would stop.
cat > /dev/null
line="${PWD##*/}: $*"
echo "$line" >> "$FAKE_T/calls.log"
[ -z "${FAKE_DOCKER_FAIL:-}" ] || [[ "$line" != *"$FAKE_DOCKER_FAIL"* ]] || exit 1
FAKE
  chmod +x "$T"/bin/*
}

finish_case() {
  [ -n "$CASE" ] || return 0
  echo "ok - $CASE"
  PASSED=$((PASSED + 1))
  rm -rf "$T"
  CASE=
  T=
}

run() { # <command…>: with the fakes in front
  STATUS=0
  PATH="$T/bin:$PATH" FAKE_T="$T" STAGING_ROOT="$T/stg" DEPLOY_HOST=fake-vps.invalid "$@" \
    > "$T/output" 2>&1 < /dev/null || STATUS=$?
}
staging() { run bash "$ROOT/scripts/staging.sh" "$@"; }

fail() {
  echo "FAIL - $CASE: $*" >&2
  echo "--- output (exit $STATUS)" >&2
  cat "$T/output" >&2
  echo "--- calls.log" >&2
  cat "$T/calls.log" >&2
  exit 1
}
expect_status() { [ "$STATUS" -eq "$1" ] || fail "expected exit $1, got $STATUS"; }
expect_output() { grep -qF -- "$1" "$T/output" || fail "output lacks: $1"; }
expect_calls() { # <line>…: exactly these docker calls, in this order
  [ "$(cat "$T/calls.log")" = "$(printf '%s\n' "$@")" ] || fail "other docker calls than expected"
}

BASE="compose --env-file .env.production -f compose.prod.yaml"

new_case "stop: the web app first, then the API"
staging stop
expect_status 0
expect_calls "sparktal-fe: $BASE stop" "sparktal-be: $BASE stop"

new_case "start: the API first, then the web app"
staging start
expect_status 0
expect_calls "sparktal-be: $BASE up -d --no-build" "sparktal-fe: $BASE up -d --no-build"
expect_output "scripts/staging.sh stop"

new_case "status: all containers of both, also the stopped ones"
staging status
expect_status 0
expect_calls "sparktal-be: $BASE ps -a" "sparktal-fe: $BASE ps -a"

new_case "compose.vps.yaml counts in the folder that has one"
echo "services: {}" > "$T/stg/sparktal-be/compose.vps.yaml"
staging start
expect_status 0
expect_calls "sparktal-be: $BASE -f compose.vps.yaml up -d --no-build" "sparktal-fe: $BASE up -d --no-build"

new_case "stop: a web app that does not stop does not keep the API running"
FAKE_DOCKER_FAIL="sparktal-fe" staging stop
expect_status 1
expect_calls "sparktal-fe: $BASE stop" "sparktal-be: $BASE stop"
expect_output "staging: stop failed in $T/stg/sparktal-fe"

new_case "start: without the API the web app is not started"
FAKE_DOCKER_FAIL="sparktal-be" staging start
expect_status 1
expect_calls "sparktal-be: $BASE up -d --no-build"
expect_output "staging: start failed in $T/stg/sparktal-be"

# compose.prod.yaml without STACK_NAME is production's own project.
for name in "" STACK_NAME=sparktal-prod "# STACK_NAME=sparktal-stg"; do
  for action in start stop status; do
    new_case "$action: a folder whose env file says '$name' is not staging and stays alone"
    echo "$name" > "$T/stg/sparktal-be/.env.production"
    echo "$name" > "$T/stg/sparktal-fe/.env.production"
    staging "$action"
    expect_status 1
    expect_calls ""
    expect_output "is not a staging folder"
  done
done

new_case "the connection drops: say so, the state is unknown"
FAKE_SSH_DROP=1 staging stop
expect_status 1
expect_output "staging: lost the connection to the VPS"

for args in "" "restart" "stop now"; do
  new_case "'$args' is not a command: nothing happens"
  # shellcheck disable=SC2086  # several arguments on purpose
  staging $args
  expect_status 2
  expect_calls ""
  expect_output "usage: scripts/staging.sh start|stop|status"
done

# --- the cron job
CRON="$ROOT/ops/cron/sparktal-staging-stop"
# cron_command: what cron hands to sh, with the folders and the log moved into $T.
cron_command() {
  sed -n 's/^[0-9*]* [0-9*]* \* \* \* root //p' "$CRON" \
    | sed -e "s#/srv/sparktal-stg/#$T/stg/#g" -e "s#/var/log/#$T/#g"
}

new_case "cron job: one line at 19:00 UTC, before the backup, a PATH, no % (cron would cut the line there)"
: > "$T/output"
[ "$(grep -c '^0 19 \* \* \* root ' "$CRON")" -eq 1 ] || fail "not one line at 0 19"
grep -q '^PATH=/' "$CRON" || fail "no PATH"
! grep -q '^[^#].*%' "$CRON" || fail "a % in the command"
[ -z "$(tail -c 1 "$CRON")" ] || fail "the last line has no newline: cron ignores it"
grep -qx 'cron-staging-stop|ops/cron/sparktal-staging-stop|/etc/cron.d/sparktal-staging-stop|0644|root:root|cron' \
  "$ROOT/ops/manifest" || fail "not in the manifest"

new_case "cron job: stops the web app, then the API, and logs"
run sh -c "$(cron_command)"
expect_status 0
expect_calls "sparktal-fe: $BASE stop" "sparktal-be: $BASE stop"
[ -e "$T/sparktal-staging-stop.log" ] || fail "no log"

new_case "cron job: compose.vps.yaml counts in the folder that has one"
echo "services: {}" > "$T/stg/sparktal-be/compose.vps.yaml"
run sh -c "$(cron_command)"
expect_status 0
expect_calls "sparktal-fe: $BASE stop" "sparktal-be: $BASE -f compose.vps.yaml stop"

new_case "cron job: never touches a folder that is not staging"
echo STACK_NAME=sparktal-prod > "$T/stg/sparktal-be/.env.production"
: > "$T/stg/sparktal-fe/.env.production"
run sh -c "$(cron_command)"
expect_calls ""
grep -q "is not a staging folder" "$T/sparktal-staging-stop.log" || fail "does not say so in the log"

new_case "cron job: a missing folder does not keep the other from being stopped"
rm -r "$T/stg/sparktal-fe"
run sh -c "$(cron_command)"
expect_calls "sparktal-be: $BASE stop"

finish_case
echo "$PASSED cases passed"
