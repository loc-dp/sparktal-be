#!/usr/bin/env bash
# Runs the deploy scripts against a fake VPS: ssh, git, docker, sleep and df are stand-ins found
# first on PATH, so nothing here needs the network, SSH or a Docker daemon.
#
#   bash scripts/tests/test_deploy.sh     stops, non-zero, at the first failed case
#
# A case is: new_case "name", then [FAKE_X=…] run_script deploy.sh [args], then expect_* lines.
# Everything it touches lives in $T: bin/ (the fakes), home/ ($HOME), vps/ (the checkout on the
# VPS), cf.log (the IP refresher's log, absent unless the case writes it), calls.log (one line per
# git or docker call, and the options of each ssh), marks.log and output (what the script printed).
#
# marks.log: for every move of the checkout and every `compose up` that starts the release, whether
# the deploy marker for the watchdog was there: fresh, old (shipping the image and a swap each age
# it by hours) or none. After every run_script it must be gone, unless FAKE_SSH_DEAD is set.
#
# Switches, set in front of run_script:
#   FAKE_STOPPED=<service>    its container is stopped until the first `compose up`
#   FAKE_UNHEALTHY=<service>  it stays unhealthy until the previous image is tagged as :prod
#   FAKE_PENDING=1            showmigrations lists a migration that is not applied
#   FAKE_SETTINGS_ERROR=1     showmigrations fails because the settings do not load
#   FAKE_DUMP_FAIL=1          pg_dump fails
#   FAKE_LOAD_FAIL=1          docker load fails
#   FAKE_STALE_OVERRIDE=<service>  compose.vps.yaml on the VPS still overrides the command of
#                             worker or worker-io
#   FAKE_OLD_COMMIT=1         the commit being shipped is from before the queue split: it has
#                             `worker` and `beat`, no worker-io
#   FAKE_REV=<commit>         revision label of an image on the VPS (default oldsha1234567, the
#                             commit its checkout is on; empty: no label)
#   FAKE_LABEL_FAIL=1         reading that label fails
#   FAKE_VPS_HEAD=<commit>    commit the checkout on the VPS is on (default oldsha1234567)
#   FAKE_OFF_MAIN=<commit>    the origin/main known on the VPS lacks it until a fetch there; a commit
#                             named local… is on no remote, so no fetch brings it
#   FAKE_FREE_KB=<n>          free disk space on the VPS
#   FAKE_CREATED=<service>    its container was created but never started, until a `compose up`
#   FAKE_ONEOFF=<service>     a finished `compose run` left a container of it behind, listed first
#   FAKE_NO_PREVIOUS=1        there is no previous image until something is tagged as one
#   FAKE_MIGRATE_FAIL=1       `compose up` fails until the previous image is tagged as :prod
#   FAKE_DOCKER_FAIL=<text>   docker calls that contain it do nothing and fail, with status
#                             FAKE_DOCKER_STATUS (default 1)
#   FAKE_GIT_FAIL=<text>      git calls that contain it do nothing and fail
#   FAKE_SSH_DROP=<text>      the first remote command or script that contains it (or the one that
#                             FAKE_SSH_DROP_NTH counts to) runs to its end on the VPS, but the
#                             connection drops: its output is lost and ssh exits 255
#   FAKE_SSH_DEAD=1           after that drop no new connection works either
#   FAKE_OLDER=1              the commit being shipped is an ancestor of the one that runs
#   FAKE_CHECK_FAIL=1         scripts/predeploy-check.sh finds a fault
#   FAKE_KILL=1               the deploy is killed while it ships the image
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
options=
while [ "$1" = -i ] || [ "$1" = -o ]; do options="$options $1 $2"; shift 2; done
echo "ssh$options" >> "$FAKE_T/calls.log"
shift # the host
[ -n "${FAKE_SSH_DROP:-}" ] || exec bash -c "$*"

if [ -e "$FAKE_T/dead" ]; then echo "ssh: connect to host: Operation timed out" >&2; exit 255; fi
script=/dev/stdin
if [ "$1 $2" = "bash -s" ]; then script="$FAKE_T/script"; cat > "$script"; fi
text="$*"
[ "$script" = /dev/stdin ] || text="$text $(cat "$script")"
if [[ "$text" == *"$FAKE_SSH_DROP"* ]]; then
  echo x >> "$FAKE_T/matches"
  if [ "$(wc -l < "$FAKE_T/matches")" -eq "${FAKE_SSH_DROP_NTH:-1}" ]; then
    bash -c "$*" < "$script" > /dev/null 2>&1
    [ -z "${FAKE_SSH_DEAD:-}" ] || touch "$FAKE_T/dead"
    echo "ssh: Connection to the VPS closed by remote host" >&2
    exit 255
  fi
fi
exec bash -c "$*" < "$script"
FAKE

  cat > "$T/bin/git" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "git $*" >> "$FAKE_T/calls.log"
case "$*" in "reset "*) echo "reset $("$FAKE_T/bin/mark-state")" >> "$FAKE_T/marks.log" ;; esac
if [ -n "${FAKE_GIT_FAIL:-}" ] && [[ "$*" == *"$FAKE_GIT_FAIL"* ]]; then
  echo "fake git: failed on request" >&2
  exit 1
fi

vps_head() { cat "$FAKE_T/head" 2> /dev/null || echo "${FAKE_VPS_HEAD:-oldsha1234567}"; }

# The checkout on the VPS remembers where a reset put it and whether it has fetched. The other
# git calls run on the Mac, whose origin/main is always fresh.
if [ . -ef "$FAKE_T/vps" ]; then
  case "$*" in
    "reset -q --keep "*) echo "$4" > "$FAKE_T/head" ;;
    "fetch "*) touch "$FAKE_T/fetched" ;;
    "merge-base --is-ancestor "*)
      commit=$3
      [ "$commit" != HEAD ] || commit=$(vps_head)
      if [ "$commit" = "${FAKE_OFF_MAIN:-}" ]; then
        case "$commit" in local*) exit 1 ;; esac
        [ -e "$FAKE_T/fetched" ] || exit 1
      fi
      ;;
  esac
else
  case "$*" in
    "merge-base --is-ancestor "*" origin/main") ;;
    "merge-base --is-ancestor "*) [ -n "${FAKE_OLDER:-}" ] || exit 1 ;;
  esac
fi

case "$*" in
  "rev-parse --show-toplevel") echo "$FAKE_T" ;;
  "rev-parse --verify "*) echo newsha1234567 ;;
  "-C "*" rev-parse HEAD" | "rev-parse HEAD") vps_head ;;
  "archive "*) echo x ;;
  # The compose file of the commit: this repository's, or the shape from before the queue split.
  "show "*:compose.prod.yaml)
    if [ -n "${FAKE_OLD_COMMIT:-}" ]; then
      printf '%s\n' 'services:' '  worker:' '  beat:'
    else
      cat "$FAKE_ROOT/compose.prod.yaml"
    fi
    ;;
esac
exit 0
FAKE

  cat > "$T/bin/docker" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "docker $*" >> "$FAKE_T/calls.log"
if [ -n "${FAKE_DOCKER_FAIL:-}" ] && [[ "$*" == *"$FAKE_DOCKER_FAIL"* ]]; then
  echo "fake docker: failed on request" >&2
  exit "${FAKE_DOCKER_STATUS:-1}"
fi

# An unknown command fails, so a new one in a deploy script gets a fake answer on purpose.
unexpected() { echo "fake docker: no answer for: $*" >&2; exit 64; }

rolled_back() { grep -qF "tag sparktal-be:previous sparktal-be:prod" "$FAKE_T/calls.log"; }

# running SERVICE: whether `compose ps` lists its container without -a.
running() {
  [ -e "$FAKE_T/up" ] || { [ "$1" != "${FAKE_STOPPED:-}" ] && [ "$1" != "${FAKE_CREATED:-}" ]; }
}

compose() {
  while [ "${1:-}" = --env-file ] || [ "${1:-}" = -f ]; do shift 2; done
  case "$*" in
    "config --services")
      printf '%s\n' postgres redis migrate api worker
      if [ -n "${FAKE_OLD_COMMIT:-}" ]; then echo beat; else echo worker-io; fi
      ;;
    # The rendered project: only the workers' commands matter to a deploy script.
    "config")
      if [ -n "${FAKE_OLD_COMMIT:-}" ]; then
        # As Compose does: the override cannot add a service that has no image.
        if grep -q '^  worker-io:' compose.vps.yaml 2> /dev/null; then
          echo 'service "worker-io" has neither an image nor a build context specified' >&2
          return 1
        fi
        echo "- celery -A config worker -l info --concurrency=2"
        return 0
      fi
      if [ "${FAKE_STALE_OVERRIDE:-}" = worker ]; then
        echo "- celery -A config worker -l info --concurrency=2"
      else
        echo "- celery -A config worker -l info -Q default,llm,celery --concurrency=2"
      fi
      if [ "${FAKE_STALE_OVERRIDE:-}" = worker-io ]; then
        echo "- celery -A config worker -l info -Q io -P threads --concurrency=16"
      else
        # Folded the way Compose v5 on the VPS prints a long command.
        printf '%s\n' "- find /tmp -name 'celerybeat-schedule*' -exec touch {} +; exec" \
          "  celery -A config worker -l info -Q io -P threads --concurrency=8 -B --schedule" "  x"
      fi
      ;;
    "ps -a -q "*)
      [ "$4" != "${FAKE_ONEOFF:-}" ] || echo "cid-$4-run"
      echo "cid-$4"
      ;;
    "ps -q "*) ! running "$3" || echo "cid-$3" ;;
    "up -d --no-build"*)
      echo "up $("$FAKE_T/bin/mark-state")" >> "$FAKE_T/marks.log"
      touch -c -t 202601010000 "$FAKE_T/vps/.git/sparktal-deploying"
      if [ -n "${FAKE_MIGRATE_FAIL:-}" ] && ! rolled_back; then
        echo "service \"migrate\" didn't complete successfully: exit 1" >&2
        exit 1
      fi
      touch "$FAKE_T/up"
      ;;
    "up "*) ;; # preflight's: postgres only
    "run "* | "exec "*) run_in_container "$*" ;;
    logs | "logs "*) ;;
    *) unexpected "compose $*" ;;
  esac
}

# Reads all of stdin first, as the real ones do: a script piped to bash loses its remaining lines.
run_in_container() {
  cat > /dev/null
  case "$1" in
    *showmigrations*)
      if [ -n "${FAKE_SETTINGS_ERROR:-}" ]; then echo ImproperlyConfigured >&2; exit 1; fi
      if [ -n "${FAKE_PENDING:-}" ]; then
        echo "[ ]  candidates.0014_x"
      else
        echo "[X]  contenttypes.0001_initial"
      fi
      ;;
    *pg_dump*)
      [ -z "${FAKE_DUMP_FAIL:-}" ] || exit 1
      echo "-- PostgreSQL database dump"
      echo "-- PostgreSQL database dump complete"
      ;;
  esac
}

# inspect -f FORMAT ID
inspect() {
  case "$2" in
    *.Image*)
      case "$3" in
        *-run) echo sha256:oneoff ;;
        "cid-${FAKE_CREATED:-}") echo sha256:never-started ;;
        *) echo sha256:running ;;
      esac
      ;;
    *com.docker.compose.oneoff*)
      case "$3" in
        *-run) echo "exited True" ;;
        "cid-${FAKE_CREATED:-}") echo "created False" ;;
        "cid-${FAKE_STOPPED:-}") echo "exited False" ;;
        *) echo "running False" ;;
      esac
      ;;
    *.State.Status*)
      if [ "$3" = "cid-${FAKE_UNHEALTHY:-}" ] && ! rolled_back; then
        echo "running unhealthy"
      else
        echo "running healthy"
      fi
      ;;
    *) echo healthy ;;
  esac
}

case "$*" in
  "compose "*) shift; compose "$@" ;;
  "inspect -f "*) shift; inspect "$@" ;;
  "image ls -q "*)
    if [ -z "${FAKE_NO_PREVIOUS:-}" ] || grep -qF " sparktal-be:previous" <(grep "^docker tag" "$FAKE_T/calls.log"); then
      echo sha256:kept
    fi
    ;;
  "image inspect -f "*)
    if [ -n "${FAKE_LABEL_FAIL:-}" ]; then echo "Cannot connect to the Docker daemon" >&2; exit 1; fi
    echo "${FAKE_REV-oldsha1234567}"
    ;;
  info | "tag "* | "rmi "* | "image prune"* | "image inspect "*) ;;
  "build "*) cat > /dev/null ;;
  "save "*)
    [ -z "${FAKE_KILL:-}" ] || kill -TERM "$(cat "$FAKE_T/pid")"
    echo x
    ;;
  load | "load "*)
    cat > /dev/null
    touch -c -t 202601010000 "$FAKE_T/vps/.git/sparktal-deploying"
    [ -z "${FAKE_LOAD_FAIL:-}" ] || exit 1
    ;;
  *) unexpected "$*" ;;
esac
FAKE

  printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$T/bin/sleep"

  cat > "$T/bin/mark-state" <<'FAKE'
#!/usr/bin/env bash
mark="$FAKE_T/vps/.git/sparktal-deploying"
if [ ! -e "$mark" ]; then echo none; elif [ -n "$(find "$mark" -mmin -5)" ]; then echo fresh; else echo old; fi
FAKE

  # The one in the repository runs for minutes; test_predeploy_check.sh covers it.
  cat > "$T/scripts/predeploy-check.sh" <<'FAKE'
#!/usr/bin/env bash
echo "predeploy-check $*" >> "$FAKE_T/calls.log"
[ -z "${FAKE_CHECK_FAIL:-}" ] || { echo "fake check: apps/x.py is wrong" >&2; exit 1; }
FAKE

  cat > "$T/bin/df" <<'FAKE'
#!/usr/bin/env bash
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "x 1 1 ${FAKE_FREE_KB:-99999999} 1% /"
FAKE

  chmod +x "$T"/bin/* "$T"/scripts/*
}

new_case() {
  finish_case
  CASE=$1
  T=$(mktemp -d)
  mkdir "$T/bin" "$T/home" "$T/scripts" "$T/vps" "$T/vps/.git"
  : > "$T/calls.log"
  : > "$T/marks.log"
  write_fakes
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

# run_script <name in scripts/> [args…]: sets STATUS, writes $T/output. The host does not exist,
# so even a missing ssh fake could not reach the real VPS.
run_script() {
  local script=$1
  shift
  STATUS=0
  (
    cd "$T"
    PATH="$T/bin:$PATH" FAKE_T="$T" FAKE_ROOT="$ROOT" HOME="$T/home" DEPLOY_DIR="$T/vps" CF_LOG="$T/cf.log" \
      DEPLOY_HOST=fake-vps.invalid \
      bash -c 'echo $$ > "$FAKE_T/pid"; exec bash "$@"' - "${SCRIPTS:-$ROOT/scripts}/$script" "$@"
  ) > "$T/output" 2>&1 < /dev/null || STATUS=$?
  [ -n "${FAKE_SSH_DEAD:-}" ] || [ ! -e "$T/vps/.git/sparktal-deploying" ] \
    || fail "left the deploy marker on the VPS"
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
expect_no_output() { ! grep -qF -- "$1" "$T/output" || fail "output has: $1"; }
expect_call() { grep -qF -- "$1" "$T/calls.log" || fail "never called: $1"; }
expect_no_call() { ! grep -qF -- "$1" "$T/calls.log" || fail "called: $1"; }

# expect_marks <line>…: marks.log is exactly these lines.
expect_marks() {
  [ "$(cat "$T/marks.log")" = "$(printf '%s\n' "$@")" ] || fail "marks.log is: $(tr '\n' ',' < "$T/marks.log")"
}
expect_last_line() { [[ "$(tail -n 1 "$T/output")" == *"$1"* ]] || fail "the last line lacks: $1"; }

# expect_order A B C…: A is called, then B on a later line, then C after that B. Repeat a text to
# ask for a second call. Commands of one pipeline (docker save | … docker load) log in any order.
expect_order() {
  local text line last=0
  for text in "$@"; do
    line=$(tail -n "+$((last + 1))" "$T/calls.log" | grep -nF -- "$text" | sed -n '1s/:.*//p') \
      || fail "not called in this order: $text"
    last=$((last + line))
  done
}

# The database dumps the deploy left on the VPS, one path per line.
dumps() { find "$T/home" -name 'pre-deploy-*'; }

new_case "a deploy goes live"
run_script deploy.sh
expect_success
expect_output "WARNING Cloudflare IP refresher: log $T/cf.log does not exist yet"
expect_output "newsha1 is live"
expect_call "--build-arg GIT_SHA=newsha1234567"
expect_order "docker build" "docker tag sha256:running sparktal-be:previous" "docker load" \
  "up -d --no-build" "docker image prune -f"

new_case "stopped service is still kept"
FAKE_STOPPED=api run_script deploy.sh
expect_success
expect_call "docker tag sha256:running sparktal-be:previous"

new_case "a container that never started is not kept as the previous image"
FAKE_CREATED=api run_script deploy.sh
expect_success
expect_no_call "docker tag sha256:never-started"
! grep -q "^docker tag .* sparktal-be:previous$" "$T/calls.log" || fail "replaced the previous image"

new_case "a leftover one-off container is not the one to keep"
FAKE_ONEOFF=api run_script deploy.sh
expect_success
expect_no_call "docker tag sha256:oneoff"
expect_call "docker tag sha256:running sparktal-be:previous"

new_case "manual rollback restores the previous image"
run_script deploy.sh rollback
expect_success
expect_output "rolled back to the previous image"
expect_no_call "docker load"
expect_order "docker tag sparktal-be:previous sparktal-be:prod" "up -d --no-build --remove-orphans"

new_case "no pending migrations: checkout first, no dump"
run_script deploy.sh
expect_success
expect_order "git reset -q --keep newsha1234567" "docker load" "showmigrations --plan" \
  "up -d --no-build"
expect_output "deploy: no pending migrations"
expect_no_call "pg_dump"
[[ "$(tail -n 1 "$T/output")" == *"is live" ]] || fail "the last line is not 'is live'"

# The fake `compose run` and `compose exec` empty their stdin: a remote script that let them read
# its own would lose the dump and the swap.
new_case "pending migrations: dump before the swap"
FAKE_PENDING=1 run_script deploy.sh
expect_success
expect_order "showmigrations --plan" "pg_dump" "up -d --no-build"
dump=$(dumps)
case "$dump" in
  *$'\n'*) fail "more than one dump: $dump" ;;
  "$T/home/backups/pre-deploy-newsha1-"*.sql.gz) ;;
  *) fail "no dump in home/backups: $dump" ;;
esac
[ "$(ls -l "$dump" | cut -c 1-10)" = "-rw-------" ] || fail "others can read the dump"
expect_output "deploy: dumped the database to $dump"

new_case "pending migrations: only the newest 5 dumps stay"
mkdir "$T/home/backups"
for day in 1 2 3 4 5 6; do
  touch -t "2026010${day}0000" "$T/home/backups/pre-deploy-aaaaaaa-2026010${day}T000000Z.sql.gz"
done
touch -t 202501010000 "$T/home/backups/by-hand.sql.gz"
FAKE_PENDING=1 run_script deploy.sh
expect_success
[ "$(dumps | wc -l)" -eq 5 ] || fail "expected 5 dumps: $(dumps)"
dumps | grep -q newsha1 || fail "the new dump is gone"
dumps | grep -q 20260103T || fail "a newer dump went before an older one: $(dumps)"
[ -e "$T/home/backups/by-hand.sql.gz" ] || fail "removed a backup that is not its own"

# Whatever stops a deploy before the swap: nothing restarts, the tag and the checkout go back.
expect_nothing_swapped() {
  expect_failure
  expect_no_call "up -d --no-build"
  expect_order "docker tag sparktal-be:previous sparktal-be:prod" \
    "git reset -q --keep oldsha1234567"
  expect_output "the running containers are untouched"
  [ -z "$(dumps)" ] || fail "left a dump behind: $(dumps)"
}

new_case "preflight fails: the settings do not load"
FAKE_SETTINGS_ERROR=1 run_script deploy.sh
expect_nothing_swapped
expect_output "ImproperlyConfigured"

new_case "preflight fails: the database cannot be dumped"
FAKE_DUMP_FAIL=1 FAKE_PENDING=1 run_script deploy.sh
expect_nothing_swapped
expect_call "pg_dump"

new_case "the image does not load"
FAKE_LOAD_FAIL=1 run_script deploy.sh
expect_nothing_swapped
expect_no_call "showmigrations"

for service in worker worker-io; do
  new_case "an override of the $service command: the image is not shipped"
  FAKE_STALE_OVERRIDE=$service run_script deploy.sh
  expect_nothing_swapped
  expect_output "compose.vps.yaml still overrides the command of worker or worker-io"
  expect_no_call "docker load"
done

# With the block, no rollback to a release from before the split could read the project.
for block in '  worker-io:' '    "worker-io" :  # memory' '  worker-io: {mem_limit: 512m}'; do
  new_case "a worker-io block in the override ('$block'): the image is not shipped"
  printf '%s\n' 'services:' "$block" > "$T/vps/compose.vps.yaml"
  run_script deploy.sh
  expect_nothing_swapped
  expect_output "compose.vps.yaml has a worker-io block"
  expect_no_output "still overrides"
  expect_no_call "docker load"
done

new_case "an override that only mentions worker-io ships"
printf '%s\n' '# worker-io: see IO_WORKER_MEM_LIMIT' 'services:' '  worker:' '    mem_limit: 512m # not worker-io:' \
  > "$T/vps/compose.vps.yaml"
run_script deploy.sh
expect_success
expect_output "newsha1 is live"

new_case "the connection drops during the override check: not reported as an override"
FAKE_SSH_DROP='config=$(compose config)' run_script deploy.sh
expect_nothing_swapped
expect_output "lost the SSH connection while checking compose.vps.yaml"
expect_no_output "still overrides"
expect_no_call "docker load"

new_case "an older commit without worker-io ships"
FAKE_OLD_COMMIT=1 run_script deploy.sh
expect_success
expect_output "newsha1 is live"
expect_order "docker load" "up -d --no-build --remove-orphans"

new_case "an older commit with an override naming worker-io: nothing is swapped"
printf '%s\n' 'services:' '  worker-io:' '    mem_limit: 384m' > "$T/vps/compose.vps.yaml"
FAKE_OLD_COMMIT=1 run_script deploy.sh
expect_nothing_swapped
expect_output "a worker-io block with an older one"
expect_no_call "docker load"

new_case "compose cannot read the project: not reported as an override"
FAKE_DOCKER_FAIL="compose.prod.yaml config" run_script deploy.sh
expect_nothing_swapped
expect_output "docker compose could not read the project on the VPS"
expect_no_output "still overrides"
expect_no_call "docker load"

new_case "swap fails: image and compose files go back, migrations are reported"
FAKE_UNHEALTHY=worker FAKE_PENDING=1 run_script deploy.sh
expect_failure
expect_order "up -d --no-build --remove-orphans" "docker tag sparktal-be:prod sparktal-be:failed" \
  "docker tag sparktal-be:previous sparktal-be:prod" "git reset -q --keep oldsha1234567" \
  "up -d --no-build --remove-orphans"
expect_output "not healthy after 80 checks: worker"
expect_output "WARNING migrations"
expect_no_output "is live"

new_case "swap fails without migrations: no warning about them"
FAKE_UNHEALTHY=worker-io run_script deploy.sh
expect_failure
expect_order "up -d --no-build" "docker tag sparktal-be:previous sparktal-be:prod" \
  "git reset -q --keep oldsha1234567" "up -d --no-build"
expect_no_call "sparktal-be:failed"
expect_no_output "WARNING migrations"

# A deploy cut off between the checkout and the swap leaves the checkout on the new commit while
# the old image still runs. The next failed deploy must go by the image, not by the checkout.
new_case "interrupted earlier deploy: a failed swap goes back to the kept image's commit"
FAKE_VPS_HEAD=newsha1234567 FAKE_REV=abc999 FAKE_UNHEALTHY=worker run_script deploy.sh
expect_failure
expect_order "up -d --no-build" "docker tag sparktal-be:previous sparktal-be:prod" \
  "git reset -q --keep abc999" "up -d --no-build"
expect_no_output "has no usable revision label"

new_case "interrupted earlier deploy: a failed preflight goes back to the kept image's commit"
FAKE_VPS_HEAD=newsha1234567 FAKE_REV=abc999 FAKE_SETTINGS_ERROR=1 run_script deploy.sh
expect_failure
expect_no_call "up -d --no-build"
expect_order "docker tag sparktal-be:previous sparktal-be:prod" "git reset -q --keep abc999"

new_case "no label on the previous image: a failed swap goes back to the checkout's commit"
FAKE_VPS_HEAD=def456 FAKE_REV='' FAKE_UNHEALTHY=worker run_script deploy.sh
expect_failure
expect_output "sparktal-be:previous has no usable revision label; a rollback returns the checkout to def456"
expect_order "up -d --no-build" "docker tag sparktal-be:previous sparktal-be:prod" \
  "git reset -q --keep def456" "up -d --no-build"

# The new commit is in the VPS repository, through another branch, but not in its origin/main.
new_case "stale origin/main on the VPS: a failed swap can still go back"
FAKE_OFF_MAIN=newsha1234567 FAKE_UNHEALTHY=worker run_script deploy.sh
expect_failure
expect_order "git reset -q --keep newsha1234567" "up -d --no-build" \
  "git reset -q --keep oldsha1234567" "up -d --no-build"
expect_output "rolled back; newsha1 is not live"
expect_no_output "local commits"

new_case "local commits on the VPS stop the deploy"
FAKE_VPS_HEAD=local12 FAKE_OFF_MAIN=local12 run_script deploy.sh
expect_failure
expect_output "the VPS checkout has local commits"
expect_no_call "git reset"
expect_no_call "docker load"
expect_no_call "up -d --no-build"

new_case "the previous image's label cannot be read: stop, do not guess"
FAKE_LABEL_FAIL=1 run_script deploy.sh
expect_failure
expect_output "Cannot connect to the Docker daemon"
expect_no_output "has no usable revision label"
expect_no_call "git reset"
expect_no_call "up -d --no-build"

new_case "manual rollback restores the previous image and its compose files"
FAKE_REV=abc999 run_script deploy.sh rollback
expect_success
expect_output "rolled back to the previous image"
expect_output "migrations already applied stay applied"
expect_no_call "docker load"
expect_order "git reset -q --keep abc999" "docker tag sparktal-be:previous sparktal-be:prod" \
  "up -d --no-build"

new_case "manual rollback to an image without a revision label"
FAKE_REV='' run_script deploy.sh rollback
expect_success
expect_output "the compose files stay as they are"
expect_no_call "git reset"
expect_order "docker tag sparktal-be:previous sparktal-be:prod" "up -d --no-build"

# A dropped connection says nothing about the swap, which goes on without it: hands off.
expect_swap_unknown() {
  expect_failure
  [ "$(grep -cF "up -d --no-build" "$T/calls.log")" -eq 1 ] || fail "started containers again"
  expect_no_call "docker tag sparktal-be:previous sparktal-be:prod"
  expect_no_call "sparktal-be:failed"
  expect_no_call "git reset -q --keep oldsha1234567"
  expect_output "lost the connection to the VPS during the swap"
  expect_output "newsha1 may be live"
  expect_output "If CREATED of api is older than this run, nothing was started"
  expect_output "compose.prod.yaml ps -a"
  expect_no_output "swap failed"
  expect_no_output "rolling back"
  expect_no_output "rolled back"
  expect_no_output "is live"
  expect_no_output "not live"
}

new_case "the connection drops during the swap: the result is unknown, touch nothing"
FAKE_SSH_DROP="up -d --no-build" run_script deploy.sh
expect_swap_unknown
expect_output "run the deploy again or scripts/deploy.sh rollback"

new_case "the connection drops during the swap and stays down"
FAKE_SSH_DROP="up -d --no-build" FAKE_SSH_DEAD=1 run_script deploy.sh
expect_swap_unknown
expect_no_output "no sparktal-be:previous image"

new_case "a remote command that exits 255 is a failed swap, not a lost connection"
FAKE_DOCKER_FAIL="config --services" FAKE_DOCKER_STATUS=255 run_script deploy.sh
expect_failure
expect_output "swap failed"
expect_no_output "lost the connection"
expect_call "docker tag sparktal-be:previous sparktal-be:prod"

new_case "swap fails, then the VPS cannot say whether there is a previous image"
FAKE_UNHEALTHY=worker FAKE_SSH_DROP="image ls -q sparktal-be:previous" FAKE_SSH_DEAD=1 run_script deploy.sh
expect_failure
expect_output "swap failed"
expect_output "could not ask the VPS for the sparktal-be:previous image; nothing was rolled back"
expect_output "scripts/deploy.sh rollback"
expect_no_output "no sparktal-be:previous image"
expect_no_output "rolling back to"
expect_no_call "docker tag sparktal-be:previous sparktal-be:prod"

new_case "a failed swap when no release ever ran: nothing to go back to"
FAKE_CREATED=api FAKE_NO_PREVIOUS=1 FAKE_UNHEALTHY=worker run_script deploy.sh
expect_failure
expect_output "nothing was rolled back"
expect_no_output "rolling back to"
expect_no_call "docker tag sparktal-be:previous sparktal-be:prod"

new_case "swap fails, then the previous image cannot be tagged"
FAKE_UNHEALTHY=worker FAKE_DOCKER_FAIL="tag sparktal-be:previous sparktal-be:prod" run_script deploy.sh
expect_failure
expect_output "automatic rollback failed: could not tag sparktal-be:previous as sparktal-be:prod"
expect_output "scripts/deploy.sh rollback"
expect_no_output "rolled back;"
expect_no_call "git reset -q --keep oldsha1234567"

new_case "swap fails, then the checkout cannot go back"
FAKE_UNHEALTHY=worker FAKE_GIT_FAIL="reset -q --keep oldsha1234567" run_script deploy.sh
expect_failure
expect_output "automatic rollback failed: could not put the VPS checkout back on oldsha1"
expect_output "scripts/deploy.sh rollback"
expect_no_output "rolled back;"
[ "$(grep -cF "up -d --no-build" "$T/calls.log")" -eq 1 ] || fail "started the old image on the new compose files"

new_case "swap fails, then the rollback's own swap fails"
FAKE_DOCKER_FAIL="up -d --no-build" run_script deploy.sh
expect_failure
expect_order "up -d --no-build" "docker tag sparktal-be:previous sparktal-be:prod" \
  "git reset -q --keep oldsha1234567" "up -d --no-build"
expect_output "automatic rollback failed: sparktal-be:previous did not come up healthy"
expect_no_output "rolled back;"

new_case "swap fails, then the connection drops during the rollback's own swap"
FAKE_UNHEALTHY=worker FAKE_SSH_DROP="up -d --no-build" FAKE_SSH_DROP_NTH=2 run_script deploy.sh
expect_failure
expect_output "lost the connection to the VPS during the swap"
expect_output "sparktal-be:previous may be live"
expect_output "run scripts/deploy.sh rollback"
expect_no_output "rollback failed"
expect_no_output "rolled back;"

new_case "manual rollback: the connection drops during the swap"
FAKE_SSH_DROP="up -d --no-build" run_script deploy.sh rollback
expect_failure
expect_output "sparktal-be:previous may be live"
expect_output "run scripts/deploy.sh rollback"
expect_no_output "rolled back to the previous image"

new_case "manual rollback: the previous image does not come up"
FAKE_DOCKER_FAIL="up -d --no-build" run_script deploy.sh rollback
expect_failure
expect_output "sparktal-be:previous did not come up healthy"
expect_no_output "rolled back to the previous image"

new_case "manual rollback: there is no previous image"
FAKE_NO_PREVIOUS=1 run_script deploy.sh rollback
expect_failure
expect_output "no sparktal-be:previous image on the VPS"
expect_no_call "up -d --no-build"

new_case "manual rollback: the VPS cannot say whether there is a previous image"
FAKE_DOCKER_FAIL="image ls -q" run_script deploy.sh rollback
expect_failure
expect_output "could not ask the VPS for the sparktal-be:previous image; nothing was changed"
expect_no_output "no sparktal-be:previous image"
expect_no_call "up -d --no-build"

new_case "the connection drops during the load and stays down: say what was not undone"
FAKE_SSH_DROP="docker load" FAKE_SSH_DEAD=1 run_script deploy.sh
expect_failure
expect_output "could not ask the VPS for the sparktal-be:previous image"
expect_output "could not put the VPS checkout back on oldsha1"
expect_output "the image did not load on the VPS; the running container"
expect_no_call "up -d --no-build"

# The owner stops the API before a release whose migrations the old code cannot run on: nothing may
# start the old image again, whether this deploy or an earlier attempt brings those migrations.
expect_no_rollback() {
  expect_failure
  expect_no_call "docker tag sparktal-be:previous sparktal-be:prod"
  expect_no_call "git reset -q --keep oldsha1234567"
  expect_no_call "sparktal-be:failed sparktal-be:prod"
  expect_no_call "rmi"
  [ "$(grep -cF "up -d --no-build" "$T/calls.log")" -eq 1 ] || fail "started containers again"
  expect_output "nothing was rolled back"
  expect_output "the API was not running when this deploy started"
  expect_output "The new containers are left as they are, some may be running"
  expect_output "DEPLOY-VPSDIME.md §11"
  expect_no_output "rolling back to"
  expect_no_output "is live"
}
expect_no_rollback_pending() {
  expect_no_rollback
  expect_order "up -d --no-build" "docker tag sparktal-be:prod sparktal-be:failed"
  expect_output "failed image kept as sparktal-be:failed"
  expect_output "the migrations of this deploy may be applied, in part or in full"
  expect_no_output "had no pending migrations"
}
expect_no_rollback_nothing_pending() {
  expect_no_rollback
  expect_no_call "sparktal-be:failed"
  expect_output "this deploy had no pending migrations, but an earlier attempt may have applied some"
  expect_no_output "the migrations of this deploy may be applied"
}

new_case "API stopped, migrations pending: a failed swap does not start the old release"
FAKE_STOPPED=api FAKE_PENDING=1 FAKE_UNHEALTHY=worker run_script deploy.sh
expect_no_rollback_pending

new_case "API stopped, migrations pending: a failed migrate does not start the old release"
FAKE_STOPPED=api FAKE_PENDING=1 FAKE_MIGRATE_FAIL=1 run_script deploy.sh
expect_no_rollback_pending

new_case "API never started, migrations pending: a second failure still does not start the old release"
FAKE_CREATED=api FAKE_PENDING=1 FAKE_MIGRATE_FAIL=1 run_script deploy.sh
expect_no_rollback_pending
expect_no_call "docker tag sha256:never-started"

new_case "API stopped, nothing pending: a failed swap does not start the old release"
FAKE_STOPPED=api FAKE_UNHEALTHY=worker run_script deploy.sh
expect_no_rollback_nothing_pending

# The first attempt applied every migration, but its API container was never started: the kept image
# is still the old release and nothing is pending any more.
new_case "second attempt after all migrations ran: a failed swap does not start the old release"
FAKE_CREATED=api FAKE_UNHEALTHY=worker run_script deploy.sh
expect_no_rollback_nothing_pending
expect_no_call "docker tag"

new_case "API running, migrations pending: a failed migrate rolls back"
FAKE_PENDING=1 FAKE_MIGRATE_FAIL=1 run_script deploy.sh
expect_failure
expect_order "up -d --no-build" "docker tag sparktal-be:prod sparktal-be:failed" \
  "docker tag sparktal-be:previous sparktal-be:prod" "git reset -q --keep oldsha1234567" \
  "up -d --no-build"
expect_output "rolled back; newsha1 is not live"
expect_output "failed image kept as sparktal-be:failed"

new_case "API stopped, migrations pending: the connection drops during the swap"
FAKE_STOPPED=api FAKE_PENDING=1 FAKE_SSH_DROP="up -d --no-build" run_script deploy.sh
expect_swap_unknown
expect_output "do not run scripts/deploy.sh rollback"
expect_output "DEPLOY-VPSDIME.md §11"

new_case "API stopped, nothing pending: the connection drops during the swap"
FAKE_STOPPED=api FAKE_SSH_DROP="up -d --no-build" run_script deploy.sh
expect_swap_unknown
expect_output "do not run scripts/deploy.sh rollback"
expect_no_output "or scripts/deploy.sh rollback"
expect_output "DEPLOY-VPSDIME.md §11"

new_case "migrations pending: the connection drops during the swap"
FAKE_PENDING=1 FAKE_SSH_DROP="up -d --no-build" run_script deploy.sh
expect_swap_unknown
expect_output "scripts/deploy.sh rollback"
expect_output "DEPLOY-VPSDIME.md §10"

new_case "swap fails, then the failed image cannot be tagged: do not say it was kept"
FAKE_PENDING=1 FAKE_UNHEALTHY=worker FAKE_DOCKER_FAIL="tag sparktal-be:prod sparktal-be:failed" \
  run_script deploy.sh
expect_failure
expect_output "could not tag sparktal-be:prod as sparktal-be:failed"
expect_no_output "kept as sparktal-be:failed"
expect_output "WARNING migrations"
expect_output "rolled back; newsha1 is not live"

new_case "manual rollback when the checkout is not on the origin/main known on the VPS: fetch first"
FAKE_VPS_HEAD=abc FAKE_OFF_MAIN=abc run_script deploy.sh rollback
expect_success
expect_order "git fetch -q origin main" "git reset -q --keep oldsha1234567" "up -d --no-build"

new_case "manual rollback works on a full disk"
FAKE_FREE_KB=1000 run_script deploy.sh rollback
expect_success
expect_output "rolled back to the previous image"

new_case "the final prune fails: warn, the release is live"
FAKE_DOCKER_FAIL="image prune" run_script deploy.sh
expect_success
expect_output "WARNING could not remove the old images"
[[ "$(tail -n 1 "$T/output")" == *"newsha1 is live" ]] || fail "the last line is not 'is live'"

# ssh gives up after a minute without an answer instead of hanging on a dead connection.
new_case "every ssh call notices a dead connection"
run_script deploy.sh
expect_success
[ "$(grep -c "^ssh " "$T/calls.log")" -eq \
  "$(grep -c "^ssh .*-o ServerAliveInterval=15 -o ServerAliveCountMax=4" "$T/calls.log")" ] \
  || fail "an ssh call lacks the keepalive options"

# The deploy sees the refresher's log, not its exit status: only its last line counts, and only a
# success line is quiet.
for line in "curl: (6) Could not resolve host: www.cloudflare.com" \
  "curl: (28) Operation timed out after 30000 milliseconds"; do
  new_case "the refresher log ends in '$line': warn"
  printf '%s\n' "2026-12-14T20:20:01+00:00 unchanged (15 IPv4, 7 IPv6)" "$line" > "$T/cf.log"
  run_script deploy.sh
  expect_success
  expect_output "WARNING Cloudflare IP refresher: the last log line is not a success line: $line"
done

for line in "2026-12-21T20:20:01+00:00 unchanged (15 IPv4, 7 IPv6)" \
  "2026-12-21T20:20:01+00:00 updated (15 IPv4, 7 IPv6), caddy reloaded"; do
  new_case "the refresher log ends in '$line': no warning"
  printf '%s\n' "curl: (6) Could not resolve host: www.cloudflare.com" "$line" > "$T/cf.log"
  run_script deploy.sh
  expect_success
  expect_no_output "WARNING Cloudflare IP refresher"
done

new_case "low disk: the deploy stops before it changes anything on the VPS"
FAKE_FREE_KB=1000 run_script deploy.sh
expect_failure
expect_output "deploy: only 0 MB free on the VPS; run: docker image prune -f && docker builder prune -af (never --volumes)"
expect_call "docker build"
expect_no_call "docker tag"
expect_no_call "git reset"
expect_no_call "docker load"
expect_no_call "up -d"

new_case "3 GB free is enough"
FAKE_FREE_KB=3145728 run_script deploy.sh
expect_success
expect_output "newsha1 is live"

new_case "1 KB under 3 GB is not"
FAKE_FREE_KB=3145727 run_script deploy.sh
expect_failure
expect_output "only 3071 MB free on the VPS"
expect_no_call "docker load"

new_case "MIN_FREE_KB overrides the 3 GB"
MIN_FREE_KB=500 FAKE_FREE_KB=1000 run_script deploy.sh
expect_success
expect_output "newsha1 is live"

new_case "df says nothing: stop, do not guess"
printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$T/bin/df"
run_script deploy.sh
expect_failure
expect_output "could not read the free disk space on the VPS"
expect_no_call "docker tag"
expect_no_call "docker load"

# --- the checks before a deploy (scripts/predeploy-check.sh)
new_case "the commit is checked before anything is built"
run_script deploy.sh
expect_success
expect_order "predeploy-check newsha1234567" "docker build"

new_case "the checks fail: nothing is built and nothing on the VPS changes"
FAKE_CHECK_FAIL=1 run_script deploy.sh
expect_failure
expect_output "apps/x.py is wrong"
expect_output "deploy: the checks failed"
expect_output "DEPLOY_SKIP_CHECKS=1"
expect_no_call "docker build"
expect_no_call "docker tag"
expect_no_call "docker load"
expect_marks ""

# Going back must work at once, also when the old commit fails today's checks.
new_case "a commit older than the running release is not checked"
FAKE_OLDER=1 FAKE_CHECK_FAIL=1 run_script deploy.sh
expect_success
expect_output "newsha1 is older than the release that runs now"
expect_no_call "predeploy-check"
expect_call "git merge-base --is-ancestor newsha1234567 oldsha1234567"

# As for a rollback: the running image says which commit runs, not the checkout.
new_case "older is measured by the running image, not by the checkout"
FAKE_VPS_HEAD=newsha1234567 FAKE_REV=abc999 FAKE_OLDER=1 run_script deploy.sh
expect_success
expect_call "git merge-base --is-ancestor newsha1234567 abc999"
expect_no_call "predeploy-check"

new_case "older is measured by the checkout when the running image has no label"
FAKE_VPS_HEAD=def456 FAKE_REV='' FAKE_OLDER=1 run_script deploy.sh
expect_success
expect_call "git merge-base --is-ancestor newsha1234567 def456"
expect_no_call "predeploy-check"

new_case "the commit that runs now is checked like a new one"
FAKE_REV=newsha1234567 FAKE_OLDER=1 run_script deploy.sh
expect_success
expect_call "predeploy-check newsha1234567"

new_case "the VPS cannot say what runs now: the commit is checked"
FAKE_SSH_DROP="image inspect -f" run_script deploy.sh
expect_success
expect_order "predeploy-check newsha1234567" "docker build"

new_case "a rollback is not checked"
FAKE_CHECK_FAIL=1 run_script deploy.sh rollback
expect_success
expect_no_call "predeploy-check"

# --- the deploy marker, which keeps the watchdog on the VPS quiet
new_case "marker: there before the checkout moves, renewed for the swap, gone at the end"
run_script deploy.sh
expect_success
expect_marks "reset fresh" "up fresh"

new_case "marker: gone after a deploy that stops at the checkout"
FAKE_GIT_FAIL="reset -q --keep newsha1234567" run_script deploy.sh
expect_failure
expect_marks "reset fresh"

new_case "marker: gone after a deploy aborted before the swap"
FAKE_LOAD_FAIL=1 run_script deploy.sh
expect_failure
expect_marks "reset fresh" "reset old"

new_case "marker: gone after a failed swap and its rollback, renewed for both swaps"
FAKE_UNHEALTHY=worker run_script deploy.sh
expect_failure
expect_output "rolled back; newsha1 is not live"
expect_marks "reset fresh" "up fresh" "reset old" "up fresh"

new_case "marker: gone after an automatic rollback that fails"
FAKE_DOCKER_FAIL="config --services" run_script deploy.sh
expect_failure
expect_output "automatic rollback failed"
expect_marks "reset fresh" "up fresh" "reset old" "up fresh"

new_case "marker: gone after a manual rollback"
run_script deploy.sh rollback
expect_success
expect_marks "reset fresh" "up fresh"

new_case "marker: gone after a manual rollback that fails"
FAKE_DOCKER_FAIL="config --services" run_script deploy.sh rollback
expect_failure
expect_marks "reset fresh" "up fresh"

new_case "marker: a rollback with nothing to go back to writes none"
FAKE_NO_PREVIOUS=1 run_script deploy.sh rollback
expect_failure
[ ! -s "$T/marks.log" ] || fail "changed something"

new_case "marker: gone after the connection dropped during the swap"
FAKE_SSH_DROP="up -d --no-build" run_script deploy.sh
expect_swap_unknown
[ "$STATUS" -eq 1 ] || fail "expected exit 1, got $STATUS"
expect_marks "reset fresh" "up fresh"

new_case "marker: gone after the connection dropped during a manual rollback"
FAKE_SSH_DROP="up -d --no-build" run_script deploy.sh rollback
expect_failure
expect_last_line "run scripts/deploy.sh rollback again"
expect_marks "reset fresh" "up fresh"

# Nothing can remove it then: the watchdog ignores it after 30 minutes.
new_case "marker: the connection stays down: same message, same exit code"
FAKE_SSH_DROP="up -d --no-build" FAKE_SSH_DEAD=1 run_script deploy.sh
expect_swap_unknown
[ "$STATUS" -eq 1 ] || fail "expected exit 1, got $STATUS"
expect_last_line "deploy: lost the connection to the VPS during the swap"
[ -e "$T/vps/.git/sparktal-deploying" ] || fail "the case does not leave a marker, so it proves nothing"

new_case "marker: gone after the deploy was killed"
FAKE_KILL=1 run_script deploy.sh
[ "$STATUS" -eq 143 ] || fail "expected exit 143, got $STATUS"
expect_marks "reset fresh"

new_case "marker: removing it waits 10 seconds for a connection, not until TCP gives up"
run_script deploy.sh
expect_success
[[ "$(grep "^ssh " "$T/calls.log" | tail -n 1)" == *"-o ConnectTimeout=10"* ]] || fail "no time limit"
[ "$(grep -c "ConnectTimeout" "$T/calls.log")" -eq 1 ] || fail "other calls have it too"

# An unset variable ends bash 3.2 with status 0 when there is an EXIT trap.
new_case "marker: a bug in the script itself is not a success"
mkdir "$T/broken"
# shellcheck disable=SC2016  # not for this shell
sed 's/^checkout_release "$sha"$/echo "$NOT_SET"/' "$ROOT/scripts/deploy.sh" > "$T/broken/deploy.sh"
SCRIPTS="$T/broken" run_script deploy.sh
expect_output "NOT_SET"
expect_failure

new_case "marker: it cannot be written: a warning, and the release goes live"
rmdir "$T/vps/.git"
run_script deploy.sh
expect_success
expect_output "deploy: WARNING cannot write $T/vps/.git/sparktal-deploying"
expect_last_line "newsha1 is live"

new_case "marker: it cannot be written: a failed swap is still a failed swap"
rmdir "$T/vps/.git"
FAKE_UNHEALTHY=worker run_script deploy.sh
expect_failure
expect_output "WARNING cannot write"
expect_last_line "rolled back; newsha1 is not live"

new_case "marker: the connection drops while it is written: a warning, and the release goes live"
FAKE_SSH_DROP=$'main() {\nmark_deploying' run_script deploy.sh
expect_success
expect_output "deploy: WARNING could not mark the deploy on the VPS"
expect_last_line "newsha1 is live"

new_case "marker: gone after a failed swap that nothing rolls back"
FAKE_STOPPED=api FAKE_UNHEALTHY=worker run_script deploy.sh
expect_no_rollback_nothing_pending
expect_marks "reset fresh" "up fresh"

# deploy-staging.sh reads .env.production on the VPS before it builds. compose.prod.yaml is the
# one of the last deploy.
staging_env() {
  printf '%s\n' STACK_NAME=sparktal-stg IMAGE_TAG=stg > "$T/vps/.env.production"
  echo old > "$T/vps/compose.prod.yaml"
}

expect_compose_file() {
  [ "$(cat "$T/vps/compose.prod.yaml")" = "$1" ] || fail "compose.prod.yaml on the VPS is not '$1'"
  [ ! -e "$T/vps/compose.prod.yaml.check" ] || fail "left the temporary compose file on the VPS"
}

# A stopped check: nothing shipped, overwritten or started.
expect_staging_untouched() {
  expect_failure
  expect_compose_file old
  expect_no_call "docker load"
  expect_no_call "up -d"
  expect_no_output "is live"
}

new_case "a staging deploy goes live"
staging_env
run_script deploy-staging.sh
expect_success
expect_output "newsha1 is live on staging"
expect_order "docker build" "compose.prod.yaml.check config" "docker load" \
  "up -d --no-build --remove-orphans"
expect_compose_file "$(cat "$ROOT/compose.prod.yaml")"
expect_call "-o ServerAliveInterval=15 -o ServerAliveCountMax=4"

new_case "an older commit without worker-io ships to staging"
staging_env
FAKE_OLD_COMMIT=1 run_script deploy-staging.sh
expect_success
expect_output "newsha1 is live on staging"
expect_order "compose.prod.yaml.check config" "docker load" "up -d --no-build --remove-orphans"
expect_compose_file "$(printf '%s\n' 'services:' '  worker:' '  beat:')"

new_case "an older commit with an override naming worker-io on staging: nothing changes"
staging_env
printf '%s\n' 'services:' '  worker-io:' '    mem_limit: 384m' > "$T/vps/compose.vps.yaml"
FAKE_OLD_COMMIT=1 run_script deploy-staging.sh
expect_staging_untouched
expect_output "a worker-io block with an older one"

new_case "staging checks the new compose file together with the VPS's override"
staging_env
echo "services: {}" > "$T/vps/compose.vps.yaml"
run_script deploy-staging.sh
expect_success
expect_call "-f compose.prod.yaml.check -f compose.vps.yaml config"

for service in worker worker-io; do
  new_case "an override of the $service command on staging: nothing changes"
  staging_env
  FAKE_STALE_OVERRIDE=$service run_script deploy-staging.sh
  expect_staging_untouched
  expect_output "deploy-staging: fix compose.vps.yaml first"
done

new_case "a worker-io block in the override on staging: nothing changes"
staging_env
printf '%s\n' 'services:' '  worker-io:' '    mem_limit: 384m' > "$T/vps/compose.vps.yaml"
run_script deploy-staging.sh
expect_staging_untouched
expect_output "deploy-staging: compose.vps.yaml has a worker-io block"
expect_no_output "fix compose.vps.yaml first"

new_case "an override on staging that only mentions worker-io ships"
staging_env
printf '%s\n' '# worker-io: see IO_WORKER_MEM_LIMIT' 'services: {}' > "$T/vps/compose.vps.yaml"
run_script deploy-staging.sh
expect_success

new_case "the connection drops during the check on staging: not reported as an override"
staging_env
FAKE_SSH_DROP="compose.prod.yaml.check" run_script deploy-staging.sh
expect_staging_untouched
expect_output "deploy-staging: lost the SSH connection while checking compose.vps.yaml"
expect_no_output "fix compose.vps.yaml first"

new_case "compose cannot read the project on staging: nothing changes"
staging_env
FAKE_DOCKER_FAIL="compose.prod.yaml.check config" run_script deploy-staging.sh
expect_staging_untouched
expect_output "docker compose could not read the project on the VPS"
expect_no_output "fix compose.vps.yaml first"

new_case "a staging deploy is not checked, writes no marker and ends with how to stop staging"
staging_env
FAKE_CHECK_FAIL=1 run_script deploy-staging.sh
expect_success
expect_no_call "predeploy-check"
expect_marks "up none"
expect_last_line "it is running until you stop it: scripts/staging.sh stop"
# The cron job for that is a file in ops/, not installed yet.
expect_no_output "night"

new_case "a staging deploy whose swap fails: how to stop staging comes last, the exit code stays"
staging_env
FAKE_DOCKER_FAIL="up -d" FAKE_DOCKER_STATUS=17 run_script deploy-staging.sh
[ "$STATUS" -eq 17 ] || fail "expected exit 17, got $STATUS"
expect_no_output "is live"
expect_last_line "what runs on staging now stays until you stop it: scripts/staging.sh stop"

new_case "a staging deploy whose final prune fails: warn, the release is live"
staging_env
FAKE_DOCKER_FAIL="image prune" run_script deploy-staging.sh
expect_success
expect_output "deploy-staging: WARNING could not remove the old images"
expect_output "newsha1 is live on staging"

new_case "low disk: a staging deploy stops before it changes anything on the VPS"
staging_env
FAKE_FREE_KB=1000 run_script deploy-staging.sh
expect_failure
expect_output "deploy-staging: only 0 MB free on the VPS"
expect_call "docker build"
expect_no_call "docker load"
expect_no_call "git show" # compose.prod.yaml is not copied either
expect_no_call "up -d"

finish_case
echo "$PASSED cases passed"
