#!/usr/bin/env bash
# Checks a commit before scripts/deploy.sh builds its image: what .github/workflows/ci.yml runs,
# in a throwaway checkout, so that files that are not committed neither help nor harm.
#
#   scripts/predeploy-check.sh [commit]     default HEAD; exit 0: go ahead
#
# The image build repeats none of it. The tests need Postgres and Redis: they use those of
# compose.yaml, in databases of their own. The script stops the two at the end if they were not
# running before.
#
# One part runs after the other, at low priority and with few workers, because the owner works on
# this Mac meanwhile. PYTEST_WORKERS sets the number of test processes (default 3).
#
# It passes without checking when GITHUB_EVENT_NAME=workflow_run (that deploy starts only after CI
# passed on the commit) and, with a warning, for any other GitHub Actions run (GITHUB_ACTIONS=true)
# and when DEPLOY_SKIP_CHECKS=1.
set -euo pipefail

die() { echo "predeploy-check: $*" >&2; exit 1; }

if [ "${GITHUB_EVENT_NAME:-}" = workflow_run ]; then
  echo "predeploy-check: CI has passed on this commit, so it is not checked again"
  exit 0
fi
# The self-hosted runner holds the key to the VPS. It only builds, and that inside Docker; the checks
# would run the code of every Python package directly on that machine.
if [ "${GITHUB_ACTIONS:-}" = true ]; then
  echo "predeploy-check: WARNING NOTHING WAS CHECKED HERE: this runner does not run the checks. Look at CI's result for this commit first." >&2
  exit 0
fi
if [ "${DEPLOY_SKIP_CHECKS:-}" = 1 ]; then
  echo "predeploy-check: WARNING DEPLOY_SKIP_CHECKS=1: NOTHING WAS CHECKED. Broken code can go live now." >&2
  exit 0
fi

cd "$(git rev-parse --show-toplevel)"
sha=$(git rev-parse --verify "${1:-HEAD}^{commit}")
tmp=$(cd "$(mktemp -d)" && pwd -P) # vite and mypy want the real path, not /var -> /private/var
tree="$tmp/sparktal-be"
started=
passed=
cleanup() {
  local status=$?
  # shellcheck disable=SC2086  # a list of services
  [ -z "$started" ] || docker compose -f compose.yaml stop $started > /dev/null 2>&1 \
    || echo "predeploy-check: WARNING could not stop$started again" >&2
  if [ -d "$tree" ]; then git worktree remove --force "$tree" || true; fi
  rm -rf "$tmp"
  # bash 3.2 ends with status 0 after an unset variable, which would read as a pass.
  [ -n "$passed" ] || [ "$status" -ne 0 ] || status=1
  exit "$status"
}
trap cleanup EXIT

for service in postgres redis; do
  # Not knowing must not read as "was not running": the end would stop what someone else uses.
  id=$(docker compose -f compose.yaml ps -q --status running "$service") \
    || die "could not ask Docker whether $service is running"
  [ -n "$id" ] || started="$started $service"
done
# --no-recreate: a container that is there stays the one it is, whatever compose.yaml says by now.
docker compose -f compose.yaml up -d --wait --no-recreate postgres redis > "$tmp/log" 2>&1 \
  || { cat "$tmp/log" >&2; die "could not start Postgres and Redis"; }
postgres=$(docker compose -f compose.yaml port postgres 5432)
redis=$(docker compose -f compose.yaml port redis 6379)

# in_env <command…>: with the variables of CI and nothing this shell has exported but the first four.
# The database has a name of its own: a test run of the owner's at the same time would use test_sparktal.
in_env() {
  nice -n 15 env -i PATH="$PATH" HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" LANG="${LANG:-en_US.UTF-8}" \
    DJANGO_SECRET_KEY=ci-only-not-a-secret \
    DATABASE_URL="postgres://sparktal:sparktal@$postgres/sparktal_predeploy" \
    REDIS_URL="redis://$redis/0" CACHE_URL="redis://$redis/1" "$@"
}

# part <name> <command…>: runs it in the checkout of the commit; shows its output only when it fails.
part() {
  local name=$1 began=$SECONDS
  shift
  echo "predeploy-check: $name"
  if ! (cd "$tree" && in_env "$@") > "$tmp/log" 2>&1 < /dev/null; then
    cat "$tmp/log" >&2
    die "$name failed on ${sha:0:7}, see above"
  fi
  echo "predeploy-check: $name passed in $((SECONDS - began)) s"
}

git worktree add -q --detach "$tree" "$sha"
part "installing dependencies" uv sync --frozen
part "ruff check" uv run ruff check .
part "ruff format" uv run ruff format --check .
part "import layers" uv run lint-imports
part "mypy" uv run mypy .
part "missing migrations" uv run python manage.py makemigrations --check --dry-run
part "OpenAPI schema" uv run python manage.py spectacular --file "$tmp/openapi.yaml" --validate --fail-on-warn
part "openapi.yaml up to date" diff -u openapi.yaml "$tmp/openapi.yaml"
part "tests" uv run pytest -q -n "${PYTEST_WORKERS:-3}" --cov
passed=1
echo "predeploy-check: ${sha:0:7} passed in $((SECONDS / 60)) min $((SECONDS % 60)) s"
