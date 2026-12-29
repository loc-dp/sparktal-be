#!/usr/bin/env bash
# Runs scripts/predeploy-check.sh in a small git repository of its own, with stand-ins for docker and uv
# found first on PATH: nothing is installed, tested or started for real.
#
#   bash scripts/tests/test_predeploy_check.sh     stops, non-zero, at the first failed case
#
# FAKE_FAIL=<text>: a call that contains it prints a message and fails. calls.log has one line per call
# of a stand-in, trees.log the content of file.txt where a check ran, and its priority, env.log the names
# of the variables it had. FAKE_INTERRUPT=<text>: Ctrl-C during the call that contains it.
#
# The checks run in an empty environment, so the stand-ins read the FAKE_ variables from fake.env.
set -euo pipefail
unset GITHUB_ACTIONS GITHUB_EVENT_NAME

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
T=
CASE=
STATUS=0
PASSED=0
trap '[ -z "$T" ] || rm -rf "$T"' EXIT

write_fakes() {
  cat > "$T/bin/uv" <<'FAKE'
#!/usr/bin/env bash
env | sed -n 's/^\([A-Za-z_0-9]*\)=.*/\1/p' > "$0.env"
. "$(dirname "$0")/../fake.env"
cat "$0.env" >> "$FAKE_T/env.log"
echo "uv $*" >> "$FAKE_T/calls.log"
if [ -n "${FAKE_INTERRUPT:-}" ] && [[ "$*" == *"$FAKE_INTERRUPT"* ]]; then
  kill -INT -- "-$(ps -o pgid= -p $$ | tr -d " ")"
  sleep 5
fi
priority=normal
[ "$(ps -o nice= -p $$)" -lt 15 ] || priority=low
echo "$(cat file.txt) $priority" >> "$FAKE_T/trees.log"
if [ -n "${FAKE_FAIL:-}" ] && [[ "$*" == *"$FAKE_FAIL"* ]]; then echo "src/bad.x:1 is wrong"; exit 1; fi
echo "env ${DATABASE_URL} ${REDIS_URL} ${CACHE_URL} ${DJANGO_SETTINGS_MODULE-unset}" >> "$FAKE_T/calls.log"
while [ "$#" -gt 0 ]; do
  # The schema that this commit's code gives.
  if [ "$1" = --file ]; then echo "${FAKE_SCHEMA:-schema}" > "$2"; fi
  shift
done
FAKE
  # FAKE_DOWN="postgres redis": the services that are not running before the check.
  cat > "$T/bin/docker" <<'FAKE'
#!/usr/bin/env bash
. "$(dirname "$0")/../fake.env"
echo "docker $*" >> "$FAKE_T/calls.log"
if [ -n "${FAKE_FAIL:-}" ] && [[ "$*" == *"$FAKE_FAIL"* ]]; then echo "docker is not there" >&2; exit 1; fi
case "$*" in
  "compose -f compose.yaml ps -q --status running "*) [[ " ${FAKE_DOWN:-} " == *" ${*: -1} "* ]] || echo id ;;
  "compose -f compose.yaml port postgres 5432") echo 127.0.0.1:15432 ;;
  "compose -f compose.yaml port redis 6379") echo 127.0.0.1:16379 ;;
esac
FAKE
}

new_case() {
  finish_case
  CASE=$1
  T=$(mktemp -d)
  mkdir "$T/bin" "$T/repo" "$T/tmp"
  : > "$T/calls.log"
  : > "$T/trees.log"
  : > "$T/env.log"
  write_fakes
  chmod +x "$T"/bin/*
  (
    cd "$T/repo"
    git init -q
    git config user.email test@example.com
    git config user.name test
    echo old > file.txt
    echo schema > openapi.yaml
    git add .
    git commit -qm old
    echo committed > file.txt
    git commit -qam new
    echo "not committed" > file.txt
  )
}

finish_case() {
  [ -n "$CASE" ] || return 0
  echo "ok - $CASE"
  PASSED=$((PASSED + 1))
  rm -rf "$T"
  CASE=
  T=
}

# check [args…]: runs the script; afterwards its throwaway checkout must be gone. The script runs as
# deploy.sh runs it, in a process group of its own, as in a terminal: Ctrl-C reaches both.
check() {
  local name
  STATUS=0
  {
    printf 'FAKE_T=%q\n' "$T"
    for name in "${!FAKE_@}"; do printf '%s=%q\n' "$name" "${!name}"; done
  } > "$T/fake.env"
  (
    cd "$T/repo"
    # shellcheck disable=SC2016  # not for this shell
    PATH="$T/bin:$PATH" FAKE_T="$T" TMPDIR="$T/tmp" \
      perl -e '$SIG{INT} = "DEFAULT"; setpgrp; exec @ARGV' \
      bash -c 'trap : INT; bash "$@" || exit; echo "image build" >> "$FAKE_T/calls.log"' - \
      "${SCRIPT:-$ROOT/scripts/predeploy-check.sh}" "$@"
  ) > "$T/output" 2>&1 < /dev/null || STATUS=$?
  [ "$(git -C "$T/repo" worktree list | wc -l)" -eq 1 ] || fail "left a worktree behind"
  [ -z "$(ls "$T/tmp")" ] || fail "left files behind: $(ls "$T/tmp")"
}

fail() {
  echo "FAIL - $CASE: $*" >&2
  echo "--- output (exit $STATUS)" >&2
  cat "$T/output" >&2
  echo "--- calls.log" >&2
  cat "$T/calls.log" >&2
  exit 1
}
expect_success() { [ "$STATUS" -eq 0 ] || fail "expected exit 0, got $STATUS"; }
expect_failure() { [ "$STATUS" -ne 0 ] || fail "expected a non-zero exit"; }
expect_output() { grep -qF -- "$1" "$T/output" || fail "output lacks: $1"; }
expect_no_output() { ! grep -qF -- "$1" "$T/output" || fail "output has: $1"; }
expect_call() { grep -qF -- "$1" "$T/calls.log" || fail "never called: $1"; }
expect_no_call() { ! grep -qF -- "$1" "$T/calls.log" || fail "called: $1"; }
expect_nothing_ran() { [ "$(cat "$T/calls.log")" = "image build" ] || fail "ran something"; }
expect_calls() { # <tool> <line>…: exactly these calls of that tool, in this order
  local tool=$1
  shift
  [ "$(grep "^$tool " "$T/calls.log" | cut -d' ' -f2-)" = "$(printf '%s\n' "$@")" ] \
    || fail "other $tool calls than expected"
}

new_case "after CI: returns at once"
GITHUB_EVENT_NAME=workflow_run check HEAD
expect_success
expect_output "CI has passed"
expect_nothing_ran

new_case "after CI, on the runner: the same"
GITHUB_ACTIONS=true GITHUB_EVENT_NAME=workflow_run check HEAD
expect_success
expect_output "CI has passed"
expect_no_output "WARNING"
expect_nothing_ran

# The checks would run the code of the packages on the machine that holds the key to the VPS.
for event in workflow_dispatch push ''; do
  new_case "on the runner, event '$event': runs nothing and says so"
  GITHUB_ACTIONS=true GITHUB_EVENT_NAME=$event check HEAD
  expect_success
  expect_output "WARNING NOTHING WAS CHECKED HERE"
  expect_output "Look at CI's result for this commit first"
  expect_nothing_ran
done

new_case "GITHUB_ACTIONS=false skips nothing"
GITHUB_ACTIONS=false GITHUB_EVENT_NAME=workflow_dispatch check HEAD
expect_success
expect_call "uv sync --frozen"

new_case "DEPLOY_SKIP_CHECKS=1: returns at once, with a warning"
DEPLOY_SKIP_CHECKS=1 check HEAD
expect_success
expect_output "WARNING DEPLOY_SKIP_CHECKS=1: NOTHING WAS CHECKED"
expect_nothing_ran

new_case "DEPLOY_SKIP_CHECKS=0 skips nothing"
DEPLOY_SKIP_CHECKS=0 check HEAD
expect_success
expect_call "uv sync --frozen"

new_case "checks the commit, not the files that are not committed, at low priority"
check HEAD
expect_success
[ "$(sort -u "$T/trees.log")" = "committed low" ] || fail "ran on: $(sort -u "$T/trees.log")"
[ "$(cat "$T/repo/file.txt")" = "not committed" ] || fail "changed the working tree"

new_case "checks the commit it is given"
check HEAD~1
expect_success
[ "$(sort -u "$T/trees.log")" = "old low" ] || fail "ran on: $(sort -u "$T/trees.log")"

# An unset variable ends bash 3.2 with status 0 when there is an EXIT trap.
new_case "a bug in the script itself is not a pass"
# shellcheck disable=SC2016  # not for this shell
sed 's/^part "installing.*/echo "$NOT_SET"/' "$ROOT/scripts/predeploy-check.sh" > "$T/broken.sh"
SCRIPT="$T/broken.sh" check HEAD
expect_output "NOT_SET"
expect_failure

new_case "nothing that this shell exports reaches the checks"
NODE_ENV=production DJANGO_DEBUG=1 DJANGO_ALLOWED_HOSTS=x check HEAD
expect_success
[ "$(grep -vxE '_|PWD|OLDPWD|SHLVL' "$T/env.log" | sort -u | xargs)" = "CACHE_URL DATABASE_URL DJANGO_SECRET_KEY HOME LANG PATH REDIS_URL TMPDIR" ] \
  || fail "the checks had: $(sort -u "$T/env.log" | xargs)"

new_case "Ctrl-C during a check: nothing is left behind and nothing is built"
FAKE_DOWN="postgres redis" FAKE_INTERRUPT="run mypy" check HEAD
expect_failure
expect_call "uv run mypy"
expect_no_call "pytest"
expect_no_call "image build"
[ "$(tail -n 1 "$T/calls.log")" = "docker compose -f compose.yaml stop postgres redis" ] || fail "not stopped at the end"

new_case "an unknown commit is not a pass"
check nonsense
expect_failure

new_case "every step of CI runs, one after the other, with three test processes"
DJANGO_SETTINGS_MODULE=config.settings.prod check HEAD
expect_success
expect_calls uv "sync --frozen" "run ruff check ." "run ruff format --check ." "run lint-imports" "run mypy ." \
  "run python manage.py makemigrations --check --dry-run" \
  "$(grep -o 'run python manage.py spectacular --file .*/openapi.yaml --validate --fail-on-warn' "$T/calls.log")" \
  "run pytest -q -n 3 --cov"
[ "$(grep "^env " "$T/calls.log" | sort -u)" = "env postgres://sparktal:sparktal@127.0.0.1:15432/sparktal_predeploy \
redis://127.0.0.1:16379/0 redis://127.0.0.1:16379/1 unset" ] || fail "another environment"

# A step that is added to CI has to be added here, or left out on purpose.
new_case "the steps are those of .github/workflows/ci.yml"
[ "$(grep -oE 'uv (run|sync) .*' "$ROOT/.github/workflows/ci.yml")" = "$(printf '%s\n' "uv sync --frozen" \
  "uv run ruff check ." "uv run ruff format --check ." "uv run lint-imports" "uv run mypy ." \
  "uv run python manage.py makemigrations --check --dry-run" \
  "uv run python manage.py spectacular --file /tmp/openapi.yaml --validate --fail-on-warn" \
  "uv run pytest --cov --cov-report=term-missing:skip-covered")" ] || fail "ci.yml has changed"

new_case "PYTEST_WORKERS changes the number of test processes"
PYTEST_WORKERS=1 check HEAD
expect_success
expect_call "pytest -q -n 1 --cov"

new_case "a step fails: its output and its name are shown, the rest does not run"
FAKE_FAIL="ruff format" check HEAD
expect_failure
expect_output "src/bad.x:1 is wrong"
expect_output "predeploy-check: ruff format failed on"
expect_no_call "mypy"
expect_no_call "pytest"
expect_no_call "compose.yaml stop"

new_case "openapi.yaml is out of date"
FAKE_SCHEMA=other check HEAD
expect_failure
expect_output "+other"
expect_output "openapi.yaml up to date failed"
expect_no_call "pytest"

new_case "Postgres and Redis were running: they are left alone"
check HEAD
expect_success
expect_call "up -d --wait --no-recreate postgres redis"
expect_no_call "stop"

new_case "Postgres and Redis were not running: they are stopped again"
FAKE_DOWN="postgres redis" check HEAD
expect_success
[ "$(tail -n 2 "$T/calls.log")" = "docker compose -f compose.yaml stop postgres redis"$'\n'"image build" ] || fail "not stopped at the end"

new_case "only Redis was not running: only Redis is stopped, also after a failed step"
FAKE_DOWN="redis" FAKE_FAIL="mypy" check HEAD
expect_failure
[ "$(tail -n 1 "$T/calls.log")" = "docker compose -f compose.yaml stop redis" ] || fail "not stopped at the end"

new_case "they were not running and do not start: what did start is stopped"
FAKE_DOWN="postgres redis" FAKE_FAIL="up -d" check HEAD
expect_failure
expect_output "could not start Postgres and Redis"
expect_call "compose.yaml stop postgres redis"
expect_no_call "uv"

new_case "Docker does not say what is running: stop, and stop nothing"
FAKE_FAIL="ps -q" check HEAD
expect_failure
expect_output "could not ask Docker whether postgres is running"
expect_no_call "compose.yaml stop"
expect_no_call "up -d"

finish_case
echo "$PASSED cases passed"
