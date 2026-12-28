#!/usr/bin/env bash
# Runs staging-copy-prod-db.sh against a fake VPS: ssh, docker, sleep and mktemp are stand-ins
# found first on PATH, so nothing here needs the network, SSH or a Docker daemon.
#
#   bash scripts/tests/test_staging_copy.sh     stops, non-zero, at the first failed case
#
# A case is: new_case "name", then [FAKE_X=1] run_copy, then expect_* lines. Everything it touches
# lives in $T: bin/ (the fakes), home/ ($HOME), prod/ and stg/ (the two checkouts on the VPS, each
# with a made-up .env.production), dump (the database dump), calls.log (one line per docker call,
# after the name of the checkout it came from) and output (what the script printed).
#
# Switches, set in front of run_copy:
#   FAKE_DUMP_FAIL=1      pg_dump of production fails
#   FAKE_RESTORE_FAIL=1   loading the dump into staging fails
#   FAKE_SCRUB_FAIL=1     scrub_staging fails
#   FAKE_IMAGES_FAIL=1    copying the company images fails
#   FAKE_REDROP_FAIL=1    staging's database cannot be dropped a second time
#   FAKE_SESSION_DROP=1   the SSH session drops during the restore: nothing reads the output any
#                         more, so only its first two lines are kept
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
T=
CASE=
STATUS=0
PASSED=0
trap '[ -z "$T" ] || rm -rf "$T"' EXIT

write_fakes() {
  cat > "$T/bin/ssh" <<'FAKE'
#!/usr/bin/env bash
# Runs the remote command here.
while [ "$1" = -i ] || [ "$1" = -o ]; do shift 2; done
shift # the host
exec bash -c "$*"
FAKE

  cat > "$T/bin/docker" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "${PWD##*/}: docker $*" >> "$FAKE_T/calls.log"

# An unknown command fails, so a new one in the script gets a fake answer on purpose.
unexpected() { echo "fake docker: no answer for: $*" >&2; exit 64; }

[ "${1:-}" = compose ] || unexpected "$@"
shift
while [ "${1:-}" = --env-file ] || [ "${1:-}" = -f ]; do shift 2; done
case "${1:-}" in
  stop | up) exit 0 ;;
  run | exec) ;;
  *) unexpected "compose $*" ;;
esac

# Reads all of stdin first, as the real ones do: a script piped to bash loses its remaining lines.
cat > /dev/null
case "$*" in
  *pg_dump*)
    [ -z "${FAKE_DUMP_FAIL:-}" ] || exit 1
    echo "-- PostgreSQL database dump"
    ;;
  *pg_isready* | *" migrate") ;;
  *"DROP DATABASE"*)
    if [ -n "${FAKE_REDROP_FAIL:-}" ] \
      && [ "$(grep -cF 'DROP DATABASE' "$FAKE_T/calls.log")" -gt 1 ]; then
      exit 1
    fi
    ;;
  *"psql "*" -c "*) ;;
  *"psql "*) [ -z "${FAKE_RESTORE_FAIL:-}" ] || exit 1 ;; # no -c: the restore
  *"redis-cli FLUSHALL")
    # The last call before the script prints again: wait until the reader is gone.
    while [ -n "${FAKE_SESSION_DROP:-}" ] && [ ! -e "$FAKE_T/session-dropped" ]; do
      /bin/sleep 0.05
    done
    ;;
  *scrub_staging*) [ -z "${FAKE_SCRUB_FAIL:-}" ] || exit 1 ;;
  *"python -c "*) [ -z "${FAKE_IMAGES_FAIL:-}" ] || exit 1 ;;
  *) unexpected "compose $*" ;;
esac
FAKE

  # Puts the dump in $T, where a case can see whether it was removed.
  cat > "$T/bin/mktemp" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "mktemp $*" >> "$FAKE_T/calls.log"
: > "$FAKE_T/dump"
echo "$FAKE_T/dump"
FAKE

  printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$T/bin/sleep"

  chmod +x "$T"/bin/*
}

# Made-up values that pass every guard of the script.
write_checkouts() {
  cat > "$T/prod/.env.production" <<'ENV'
STACK_NAME=sparktal-prod
POSTGRES_USER=prod_user
POSTGRES_DB=prod_db
AWS_STORAGE_BUCKET_NAME=fake-prod-bucket
AWS_ACCESS_KEY_ID=fake-prod-key-id
AWS_SECRET_ACCESS_KEY=fake-prod-secret
AWS_S3_ENDPOINT_URL=https://r2.invalid
ENV
  cat > "$T/stg/.env.production" <<'ENV'
STACK_NAME=sparktal-stg
STAGING_SCRUB_ALLOWED=true
EMAIL_BACKEND=apps.core.mail.AllowListEmailBackend
STAGING_KEEP_EMAILS=someone@example.invalid
STAGING_STAFF_PASSWORD=made-up
POSTGRES_USER=stg_user
POSTGRES_DB=stg_db
AWS_STORAGE_BUCKET_NAME=fake-stg-bucket
AWS_ACCESS_KEY_ID=fake-stg-key-id
AWS_SECRET_ACCESS_KEY=fake-stg-secret
AWS_S3_ENDPOINT_URL=https://r2.invalid
ENV
  touch "$T/stg/compose.vps.yaml"
}

new_case() {
  finish_case
  CASE=$1
  T=$(mktemp -d)
  mkdir "$T/bin" "$T/home" "$T/prod" "$T/stg"
  : > "$T/calls.log"
  write_fakes
  write_checkouts
}

# Reports the case that just ended, if any: a failed expectation never gets here.
finish_case() {
  [ -n "$CASE" ] || return 0
  echo "ok - $CASE"
  PASSED=$((PASSED + 1))
  rm -rf "$T"
  CASE=
  T=
}

# The host does not exist, so even a missing ssh fake could not reach the real VPS.
copy_script() {
  (
    cd "$T"
    PATH="$T/bin:$PATH" FAKE_T="$T" HOME="$T/home" DEPLOY_HOST=fake-vps.invalid \
      STAGING_COPY_PROD_DIR="$T/prod" STAGING_COPY_STG_DIR="$T/stg" \
      bash "$ROOT/scripts/staging-copy-prod-db.sh"
  ) 2>&1 < /dev/null
}

# Sets STATUS, writes $T/output.
run_copy() {
  STATUS=0
  if [ -n "${FAKE_SESSION_DROP:-}" ]; then
    copy_script | { head -n 2 > "$T/output"; exec <&-; touch "$T/session-dropped"; } || STATUS=$?
  else
    copy_script > "$T/output" || STATUS=$?
  fi
}

fail() {
  {
    echo "FAIL - $CASE: $*"
    echo "--- output (exit $STATUS)"
    cat "$T/output"
    echo "--- calls.log"
    cat "$T/calls.log"
  } >&2
  exit 1
}

# Every text below is matched as a fixed string anywhere in a line.
expect_success() { [ "$STATUS" -eq 0 ] || fail "expected exit 0, got $STATUS"; }
expect_failure() { [ "$STATUS" -ne 0 ] || fail "expected a non-zero exit"; }
expect_output() { grep -qF -- "$1" "$T/output" || fail "output lacks: $1"; }
expect_call() { grep -qF -- "$1" "$T/calls.log" || fail "never called: $1"; }
expect_no_call() { ! grep -qF -- "$1" "$T/calls.log" || fail "called: $1"; }

# expect_order A B C…: A is called, then B on a later line, then C after that B. Repeat a text to
# ask for a second call.
expect_order() {
  local text line last=0
  for text in "$@"; do
    line=$(tail -n "+$((last + 1))" "$T/calls.log" | grep -nF -- "$text" | sed -n '1s/:.*//p') \
      || fail "not called in this order: $text"
    last=$((last + line))
  done
}

# expect_drops N: staging's database was dropped and recreated N times, and no other one ever.
expect_drops() {
  local all ours
  all=$(grep -cF 'DROP DATABASE' "$T/calls.log" || true)
  ours=$(grep '^stg: ' "$T/calls.log" \
    | grep -cF -- '-c DROP DATABASE IF EXISTS "stg_db" WITH (FORCE) -c CREATE DATABASE "stg_db"' \
    || true)
  [ "$all" -eq "$1" ] && [ "$ours" -eq "$1" ] \
    || fail "expected $1 drops of staging's database, got $ours of $all"
}

# The dump is raw production data.
expect_no_dump() {
  expect_call "mktemp"
  [ ! -e "$T/dump" ] || fail "the dump is still on disk"
}

# Between the restore and the end of the scrub, staging's database holds raw production rows.
expect_database_emptied() {
  expect_failure
  expect_drops 2
  expect_no_call "--force-recreate"
  expect_no_dump
}

EMPTIED="copy: failed before the scrub finished; staging's database is now empty"

new_case "a copy goes through"
run_copy
expect_success
expect_output "copy: done"
expect_drops 1
expect_order "pg_dump" "stop api worker worker-io" "DROP DATABASE" \
  "-d stg_db -q -v ON_ERROR_STOP=1" "scrub_staging" \
  "up -d --no-build --force-recreate api worker worker-io"
expect_no_dump

new_case "the scrub fails: staging's database is emptied"
FAKE_SCRUB_FAIL=1 run_copy
expect_database_emptied
expect_order "DROP DATABASE" "scrub_staging" "DROP DATABASE"
expect_output "$EMPTIED"

new_case "the restore fails: staging's database is emptied"
FAKE_RESTORE_FAIL=1 run_copy
expect_database_emptied
expect_order "-d stg_db -q -v ON_ERROR_STOP=1" "DROP DATABASE"
expect_no_call "scrub_staging"
expect_output "$EMPTIED"

new_case "the SSH session drops during the restore: staging's database is still emptied"
FAKE_SESSION_DROP=1 run_copy
expect_database_emptied
expect_order "-d stg_db -q -v ON_ERROR_STOP=1" "DROP DATABASE"
expect_no_call "scrub_staging"

new_case "the second drop fails too: the script says what is left behind"
FAKE_SCRUB_FAIL=1 FAKE_REDROP_FAIL=1 run_copy
expect_failure
expect_output "copy: COULD NOT DROP stg_db on staging: it holds unscrubbed production data"
expect_no_call "--force-recreate"
expect_no_dump

new_case "the dump of production fails: staging's database is left alone"
FAKE_DUMP_FAIL=1 run_copy
expect_failure
expect_drops 0
expect_no_dump

new_case "the image copy fails: the scrubbed database stays"
FAKE_IMAGES_FAIL=1 run_copy
expect_failure
expect_call "scrub_staging"
expect_drops 1
expect_no_dump

finish_case
echo "$PASSED cases passed"
