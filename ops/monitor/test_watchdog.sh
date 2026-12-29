#!/usr/bin/env bash
# Runs sparktal-watchdog.sh, and the command of the Cloudflare cron line, against stand-ins for
# docker, df, curl and flock, found first on PATH: no network and no Docker daemon is needed.
#
#   bash ops/monitor/test_watchdog.sh     stops, non-zero, at the first failed case
#
# A case is: new_case "name", changes to the made-up server, run_watchdog, then expect_* lines.
# Everything it touches lives in $T: bin/ (the fakes), be/ and fe/ (the two stacks; services lists
# what their compose file declares), containers (one line per container: id, folder, service, status,
# health, restart count, one-off), disk (percent in use), meminfo, monitor.env, state/, calls.log
# (one line per command, with its arguments), pings (the URLs requested) and output.
#
# Switches, set in front of run_watchdog:
#   FAKE_DOCKER_FAIL=<text>   the docker calls with that text in their arguments fail
#   FAKE_DF_FAIL=1            df fails
#   FAKE_LOCKED=1             another run holds the lock
#   FAKE_CURL_FAIL=1          the monitoring service does not answer
#   FAKE_THEN="<id> <status> <health>"   this container changes right after it was first looked at
#   FAKE_GONE=<id>            this container is removed between `ps` and `inspect`
#   FAKE_THEN_DEPLOY=1        a deploy of be/ starts right after its containers were looked at
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
WATCHDOG="$ROOT/ops/monitor/sparktal-watchdog.sh"
T=
CASE=
STATUS=0
PASSED=0
trap '[ -z "$T" ] || rm -rf "${T:?}"' EXIT

write_fakes() {
  cat > "$T/bin/docker" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "docker $*" >> "$FAKE_T/calls.log"
unexpected() { echo "docker $*" >> "$FAKE_T/unexpected"; exit 64; }
if [ -n "${FAKE_DOCKER_FAIL:-}" ] && [[ "$*" == *"$FAKE_DOCKER_FAIL"* ]]; then
  echo "Cannot connect to the Docker daemon; S3CRET-from-env" >&2
  exit 1
fi
case "$1" in
  compose)
    [ "$2 $3 $4 $5" = "--env-file .env.production -f compose.prod.yaml" ] || unexpected "$@"
    shift 5
    override=
    if [ "$1" = -f ]; then [ "$2" = compose.vps.yaml ] || unexpected "$@"; override=1; shift 2; fi
    [ -n "$override" ] || [ ! -f compose.vps.yaml ] || unexpected "without compose.vps.yaml"
    folder=${PWD##*/}
    case "$*" in
      "config --services") cat services ;;
      "ps -a -q "*) awk -v folder="$folder" -v service="$4" '$2 == folder && $3 == service {print $1}' "$FAKE_T/containers" ;;
      *) unexpected "compose $*" ;;
    esac
    ;;
  inspect)
    [ "$2 $3" = "-f {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{index .Config.Labels \"com.docker.compose.oneoff\"}}" ] \
      || unexpected "$@"
    [ "${FAKE_GONE:-}" != "$4" ] || { echo; echo "error: no such object: $4" >&2; exit 1; }
    line=$(grep "^$4 " "$FAKE_T/containers") || { echo "Error: No such object: $4" >&2; exit 1; }
    echo "$line" | cut -d' ' -f4-
    read -r id status health <<< "${FAKE_THEN:-}"
    if [ "$id" = "$4" ]; then
      sed "s/^\($id [^ ]* [^ ]*\) [^ ]* [^ ]* /\1 $status $health /" "$FAKE_T/containers" > "$FAKE_T/then"
      cat "$FAKE_T/then" > "$FAKE_T/containers"
    fi
    [ -z "${FAKE_THEN_DEPLOY:-}" ] || touch "$FAKE_T/be/.git/sparktal-deploying"
    ;;
  restart)
    [ "$2 $3 $#" = "-t 60 4" ] || unexpected "$@"
    cat "$FAKE_T/state/services" > "$FAKE_T/state-at-restart"
    ;;
  *) unexpected "$@" ;;
esac
FAKE
  cat > "$T/bin/df" <<'FAKE'
#!/usr/bin/env bash
[ "$*" = "-P /" ] || { echo "df $*" >> "$FAKE_T/unexpected"; exit 64; }
[ -z "${FAKE_DF_FAIL:-}" ] || exit 1
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "/dev/x 100 1 1 $(cat "$FAKE_T/disk")% /"
FAKE
  cat > "$T/bin/curl" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "curl $*" >> "$FAKE_T/calls.log"
[ "$*" = "-fsS -m 10 --retry 3 -o /dev/null -K -" ] || { echo "curl $*" >> "$FAKE_T/unexpected"; exit 64; }
url=$(sed -n -e 's/^url = "\(.*\)"$/\1/p' -e 's/^url = \([^"].*\)$/\1/p')
echo "$url" >> "$FAKE_T/pings"
[ -z "${FAKE_CURL_FAIL:-}" ] || { echo "curl: (22) failed for $url" >&2; exit 22; }
FAKE
  cat > "$T/bin/flock" <<'FAKE'
#!/usr/bin/env bash
[ -z "${FAKE_LOCKED:-}" ]
FAKE
  chmod +x "$T"/bin/*
}

# container <id> <folder> <service> <status> <health> <restarts> [<one-off>]: adds it, or replaces
# the one with that id.
container() {
  grep -v "^$1 " "$T/containers" > "$T/containers.new" || true
  echo "$1 $2 $3 $4 $5 $6 ${7:-False}" >> "$T/containers.new"
  cat "$T/containers.new" > "$T/containers"
}
remove_container() {
  grep -v "^$1 " "$T/containers" > "$T/containers.new" || true
  cat "$T/containers.new" > "$T/containers"
}

write_world() {
  mkdir -p "$T/be/.git" "$T/fe/.git"
  touch "$T/be/compose.prod.yaml" "$T/be/compose.vps.yaml" "$T/fe/compose.prod.yaml" "$T/containers"
  printf '%s\n' postgres redis migrate api worker worker-io > "$T/be/services"
  echo web > "$T/fe/services"
  container pg1 be postgres running healthy 0
  container re1 be redis running healthy 0
  container mi1 be migrate exited none 0
  container ap1 be api running healthy 0
  container wo1 be worker running healthy 0
  container io1 be worker-io running healthy 0
  container we1 fe web running healthy 0
  echo 42 > "$T/disk"
  printf '%s\n' "MemTotal: 4000000 kB" "MemFree: 100000 kB" "MemAvailable: 1500000 kB" > "$T/meminfo"
  cat > "$T/monitor.env" <<ENV
WATCHDOG_HEARTBEAT_URL=https://ping.invalid/S3CRET-ok
WATCHDOG_FAIL_URL=https://ping.invalid/S3CRET-ok/fail
CF_IPS_HEARTBEAT_URL=https://ping.invalid/S3CRET-cf
WATCHDOG_STACKS="$T/be $T/fe"
WATCHDOG_STATE_DIR=$T/state
WATCHDOG_MEMINFO=$T/meminfo
ENV
  chmod 600 "$T/monitor.env"
}

set_env() { # NAME=value, or NAME alone to remove it
  grep -v "^${1%%=*}=" "$T/monitor.env" > "$T/new.env" || true
  case "$1" in *=*) printf '%s\n' "$1" >> "$T/new.env" ;; esac
  cat "$T/new.env" > "$T/monitor.env"
}

# marker <folder> <minutes>: the mark of a deploy that began so long ago.
marker() {
  local when
  when=$(date -v"-$2M" +%Y%m%d%H%M.%S 2> /dev/null || date -d "$2 minutes ago" +%Y%m%d%H%M.%S)
  touch -t "$when" "$T/$1/.git/sparktal-deploying"
}

new_case() {
  finish_case
  CASE=$1
  T=$(mktemp -d)
  mkdir "$T/bin"
  : > "$T/calls.log"
  : > "$T/pings"
  : > "$T/output"
  write_fakes
  write_world
}

finish_case() {
  [ -n "$CASE" ] || return 0
  [ ! -e "$T/unexpected" ] || fail "a command the script must not run: $(cat "$T/unexpected")"
  ! grep -q 'S3CRET' "$T/calls.log" || fail "a secret on a command line"
  ! grep -q 'S3CRET' "$T/output" || fail "a secret in the output"
  echo "ok - $CASE"
  PASSED=$((PASSED + 1))
  rm -rf "${T:?}"
  CASE=
  T=
}

# Runs it once; calls.log keeps growing, pings and output are those of this run.
run_watchdog() {
  STATUS=0
  : > "$T/pings"
  PATH="$T/bin:$PATH" FAKE_T="$T" SPARKTAL_MONITOR_ENV="$T/monitor.env" bash "$WATCHDOG" \
    > "$T/output" 2>&1 < /dev/null || STATUS=$?
}

fail() {
  {
    echo "FAIL - $CASE: $*"
    echo "--- output (exit $STATUS)"
    cat "$T/output"
    echo "--- calls.log"
    cat "$T/calls.log"
    echo "--- pings"
    cat "$T/pings"
    echo "--- state"
    cat "$T/state/services" 2> /dev/null || true
  } >&2
  exit 1
}

OK_URL=https://ping.invalid/S3CRET-ok
FAIL_URL=https://ping.invalid/S3CRET-ok/fail
expect_output() { grep -qF -- "$1" "$T/output" || fail "output lacks: $1"; }
expect_pings() {
  [ "$(cat "$T/pings")" = "$(for url in "$@"; do echo "$url"; done)" ] || fail "expected the requests: ${*:-none}"
}
expect_healthy() {
  [ "$STATUS" -eq 0 ] || fail "expected exit 0, got $STATUS"
  [ ! -s "$T/output" ] || fail "expected no output"
  expect_pings "$OK_URL"
}
# expect_problem <text>: exactly one problem, and it says this.
expect_problem() {
  [ "$STATUS" -eq 1 ] || fail "expected exit 1, got $STATUS"
  expect_output "$1"
  [ "$(grep -c 'PROBLEM' "$T/output")" -eq 1 ] || fail "expected one problem"
  expect_pings "$FAIL_URL"
}
# expect_restarts <n> [<id>]
expect_restarts() {
  [ "$(grep -c '^docker restart' "$T/calls.log" || true)" -eq "$1" ] || fail "expected $1 restarts"
  [ "$1" -eq 0 ] || grep -qx "docker restart -t 60 $2" "$T/calls.log" || fail "$2 was not restarted"
}

new_case "all is well: one request, also the second time"
run_watchdog
expect_healthy
run_watchdog
expect_healthy

new_case "an unhealthy worker: a problem at once, one restart on the third run, no second one"
container wo1 be worker running unhealthy 0
run_watchdog
expect_problem "worker is unhealthy"
expect_restarts 0
run_watchdog
expect_restarts 0
run_watchdog
expect_problem "worker is unhealthy"
expect_restarts 1 wo1
for _ in 1 2 3 4; do run_watchdog; done
expect_problem "worker is unhealthy"
expect_restarts 1 wo1

new_case "a restart that did not help is not repeated while the check starts over"
container wo1 be worker running unhealthy 0
for _ in 1 2 3; do run_watchdog; done
container wo1 be worker running starting 0
run_watchdog
container wo1 be worker running unhealthy 0
for _ in 1 2 3; do run_watchdog; done
expect_restarts 1 wo1

new_case "healthy in between starts the count again"
for _ in 1 2; do
  container wo1 be worker running unhealthy 0
  run_watchdog
  run_watchdog
  container wo1 be worker running healthy 0
  run_watchdog
  expect_healthy
done
expect_restarts 0

new_case "a new container starts the count again"
container wo1 be worker running unhealthy 0
run_watchdog
run_watchdog
remove_container wo1
container wo2 be worker running unhealthy 0
run_watchdog
expect_restarts 0

new_case "the count and the restart are saved before the restart"
container wo1 be worker running unhealthy 0
for _ in 1 2 3; do run_watchdog; done
expect_restarts 1 wo1
grep -qx "$T/be/worker wo1 0 3 0" "$T/state-at-restart" || fail "the count was not saved first"
grep -q "^restarted $T/be/worker " "$T/state-at-restart" || fail "the restart was not saved first"

new_case "the state cannot be saved: nothing is restarted, until it can be"
container wo1 be worker running unhealthy 0
run_watchdog
run_watchdog
mkdir "$T/state/services.new"
for _ in 3 4 5 6 7; do run_watchdog; done
expect_restarts 0
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
expect_output "cannot write $T/state/services"
expect_output "worker is unhealthy"
expect_pings "$FAIL_URL"
rmdir "$T/state/services.new"
run_watchdog
run_watchdog
expect_restarts 1 wo1

# sick_again: the worker has been healthy, and then fails for three runs.
sick_again() {
  container wo1 be worker running healthy 0
  run_watchdog
  container wo1 be worker running unhealthy 0
  for _ in 1 2 3; do run_watchdog; done
}
new_case "at most three restarts of a service in 24 hours, then only the problem"
for _ in 1 2 3; do sick_again; done
expect_restarts 3 wo1
sick_again
expect_restarts 3 wo1
expect_problem "worker is unhealthy"
expect_output "the limit"
container ap1 be api running unhealthy 0
for _ in 1 2 3; do run_watchdog; done
grep -qx "docker restart -t 60 ap1" "$T/calls.log" || fail "the limit of one service stopped another"
remove_container wo1
run_watchdog
container wo1 be worker running unhealthy 0
for _ in 1 2 3; do run_watchdog; done
[ "$(grep -c '^docker restart.* wo1$' "$T/calls.log")" -eq 3 ] || fail "the limit was forgotten with the container"
# A day later.
awk '$1 == "restarted" {$3 -= 86400} {print}' "$T/state/services" > "$T/services"
cat "$T/services" > "$T/state/services"
sick_again
[ "$(grep -c '^docker restart.* wo1$' "$T/calls.log")" -eq 4 ] || fail "no restart after 24 hours"

for change in "exited none" "running healthy" "running starting"; do
  new_case "the container is $change right before the restart: left alone"
  container wo1 be worker running unhealthy 0
  run_watchdog
  run_watchdog
  FAKE_THEN="wo1 $change" run_watchdog
  expect_restarts 0
  expect_output "left alone"
done

new_case "a deploy starts right before the restart: left alone"
container wo1 be worker running unhealthy 0
run_watchdog
run_watchdog
FAKE_THEN_DEPLOY=1 run_watchdog
expect_restarts 0
expect_output "left alone"
# The deploy is given up, and the same container is still ill.
run_watchdog
rm "${T:?}/be/.git/sparktal-deploying"
for _ in 1 2 3; do run_watchdog; done
expect_restarts 1 wo1

for how in "redis running unhealthy" "redis exited none" "redis running starting" "redis" "postgres running unhealthy" "postgres"; do
  read -r service state <<< "$how"
  id=re1
  [ "$service" != postgres ] || id=pg1
  new_case "nothing is restarted while $service is ${state:-missing}; three runs after it is back"
  printf '%s\n' worker api redis postgres migrate worker-io > "$T/be/services"
  container wo1 be worker running unhealthy 0
  if [ -n "$state" ]; then container "$id" be "$service" "${state% *}" "${state#* }" 0; else remove_container "$id"; fi
  for _ in 1 2 3 4; do run_watchdog; done
  expect_restarts 0
  expect_output "worker is unhealthy"
  expect_output "$service"
  expect_pings "$FAIL_URL"
  container "$id" be "$service" running healthy 0
  run_watchdog
  run_watchdog
  expect_restarts 0
  run_watchdog
  expect_restarts 1 wo1
done

new_case "Redis of one stack does not hold up another"
container re1 be redis running unhealthy 0
container we1 fe web running unhealthy 0
for _ in 1 2 3; do run_watchdog; done
expect_restarts 1 we1

new_case "a deploy: container problems are logged once, and neither alarm nor count"
marker be 1
remove_container io1
container ap1 be api created none 0
container wo1 be worker running unhealthy 3
run_watchdog
[ "$STATUS" -eq 0 ] || fail "exit $STATUS"
expect_pings "$OK_URL"
expect_output "during a deploy: be: worker-io has no container"
expect_output "during a deploy: be: api is created"
expect_output "during a deploy: be: worker is unhealthy"
[ "$(wc -l < "$T/output")" -eq 3 ] || fail "expected three lines"
for _ in 2 3 4 5; do run_watchdog; done
expect_healthy
expect_restarts 0
rm "${T:?}/be/.git/sparktal-deploying"
container io1 be worker-io running healthy 0
container ap1 be api running healthy 0
run_watchdog
expect_problem "worker is unhealthy"
run_watchdog
expect_restarts 0
run_watchdog
expect_restarts 1 wo1

new_case "a deploy: Docker's restarts in it are no problem afterwards, later ones are"
run_watchdog
marker be 1
container ap1 be api running healthy 2
run_watchdog
[ "$STATUS" -eq 0 ] || fail "exit $STATUS"
rm "${T:?}/be/.git/sparktal-deploying"
run_watchdog
expect_healthy
container ap1 be api running healthy 3
run_watchdog
expect_problem "api was restarted by Docker"

new_case "a deploy: a container that is removed while the watchdog looks"
marker be 1
FAKE_GONE=ap1 run_watchdog
[ "$STATUS" -eq 0 ] || fail "exit $STATUS"
expect_output "during a deploy: be: api has no container"

new_case "a deploy of one stack does not excuse the other"
marker be 1
remove_container we1
run_watchdog
expect_problem "fe: web has no container"

new_case "a deploy: the disk, the memory and Docker count as always"
marker be 1
marker fe 1
echo 85 > "$T/disk"
run_watchdog
expect_problem "the disk is 85% full"
echo 42 > "$T/disk"
FAKE_DOCKER_FAIL="ps -a -q redis" run_watchdog
expect_problem "cannot ask Docker about redis"
FAKE_DOCKER_FAIL=" we1" run_watchdog
expect_problem "cannot ask Docker about web"
echo "MemAvailable: 307200 kB" > "$T/meminfo"
run_watchdog
expect_problem "only 300 MB of memory"

new_case "the mark of a deploy holds for 30 minutes"
remove_container io1
marker be 28
run_watchdog
[ "$STATUS" -eq 0 ] || fail "exit $STATUS"
marker be 31
run_watchdog
expect_problem "worker-io has no container"
expect_output "sparktal-deploying is older than 30 minutes"

new_case "the mark of a deploy has a time in the future: it does not count"
remove_container io1
touch -t 203701010000 "$T/be/.git/sparktal-deploying"
run_watchdog
expect_problem "worker-io has no container"
expect_output "sparktal-deploying has a time in the future"

new_case "only root can read the state"
run_watchdog
expect_healthy
for path in "drwx------ $T/state" "-rw------- $T/state/services" "-rw------- $T/state/lock"; do
  # shellcheck disable=SC2012  # one known file, and only its mode
  [ "$(ls -ld "${path#* }" | cut -c1-10)" = "${path%% *}" ] || fail "mode of ${path#* }"
done

for service in postgres redis; do
  new_case "$service is never restarted"
  container "$([ "$service" = postgres ] && echo pg1 || echo re1)" be "$service" running unhealthy 0
  for _ in 1 2 3 4; do run_watchdog; done
  expect_problem "$service is unhealthy"
  expect_restarts 0
done

new_case "the restart itself fails: said so"
container we1 fe web running unhealthy 0
run_watchdog
run_watchdog
FAKE_DOCKER_FAIL="restart" run_watchdog
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
expect_output "could not restart web"

new_case "a health check that is still starting is no problem"
container ap1 be api running starting 0
run_watchdog
expect_healthy

new_case "a service without a health check"
container we1 fe web running none 0
run_watchdog
expect_healthy

new_case "a service without a container"
remove_container io1
run_watchdog
expect_problem "worker-io has no container"

new_case "a leftover one-off container does not stand in for the service"
remove_container ap1
container ap9 be api running none 0 True
run_watchdog
expect_problem "api has no container"

for state in exited restarting created paused dead; do
  new_case "a container that is $state"
  container ap1 be api "$state" none 0
  for _ in 1 2 3; do run_watchdog; done
  expect_problem "api is $state"
  expect_restarts 0
done

new_case "a leftover of a failed swap beside the running container"
container ap0 be api created none 0
run_watchdog
expect_healthy

new_case "a restart count that rose is a problem for three runs"
container ap1 be api running healthy 2
run_watchdog
expect_healthy
container ap1 be api running healthy 3
for _ in 1 2 3; do
  run_watchdog
  expect_problem "api was restarted by Docker"
done
run_watchdog
expect_healthy

new_case "a new container that already restarted is a problem too"
run_watchdog
remove_container ap1
container ap2 be api running healthy 4
run_watchdog
expect_problem "api was restarted by Docker"

new_case "the disk: 80 % is allowed, 85 % is not"
echo 80 > "$T/disk"
run_watchdog
expect_healthy
echo 85 > "$T/disk"
run_watchdog
expect_problem "the disk is 85% full"

new_case "the disk cannot be read"
FAKE_DF_FAIL=1 run_watchdog
expect_problem "cannot read the disk usage"

new_case "300 MB of memory available"
echo "MemAvailable: 307200 kB" > "$T/meminfo"
run_watchdog
expect_problem "only 300 MB of memory"

new_case "the memory cannot be read"
rm "${T:?}/meminfo"
run_watchdog
expect_problem "cannot read the available memory"

new_case "docker does not answer: a problem per stack, and nothing of its message"
FAKE_DOCKER_FAIL="compose" run_watchdog
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
[ "$(grep -c PROBLEM "$T/output")" -eq 2 ] || fail "expected two problems"
expect_pings "$FAIL_URL"

new_case "docker ps fails for one service: not taken for a missing container"
FAKE_DOCKER_FAIL="ps -a -q redis" run_watchdog
expect_problem "cannot ask Docker about redis"

new_case "docker inspect fails"
FAKE_DOCKER_FAIL=" we1" run_watchdog
expect_problem "cannot ask Docker about web"

new_case "a stack folder that is gone, and one whose compose file lists nothing"
rm -r "${T:?}/fe"
run_watchdog
expect_problem "cannot read the services of $T/fe"
mkdir "$T/fe"
touch "$T/fe/compose.prod.yaml" "$T/fe/services"
run_watchdog
expect_problem "cannot read the services of $T/fe"

new_case "two problems: a line each, one request"
echo 91 > "$T/disk"
container wo1 be worker running unhealthy 0
run_watchdog
[ "$(grep -c PROBLEM "$T/output")" -eq 2 ] || fail "expected two problems"
expect_pings "$FAIL_URL"

new_case "a damaged state file is read as no state"
mkdir "$T/state"
printf '%s\n' "$T/be/api ap1 x" "garbage" "$T/be/worker wo1 0 two 3 4" > "$T/state/services"
run_watchdog
expect_healthy

new_case "the state cannot be written: a problem, for restarts could not be counted"
touch "$T/state"
run_watchdog
expect_problem "cannot write"

new_case "another run is still busy: exit 1 and no request"
FAKE_LOCKED=1 run_watchdog
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
expect_output "still running"
expect_pings

new_case "the heartbeat request fails: exit 1, without the URL"
FAKE_CURL_FAIL=1 run_watchdog
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
expect_output "the heartbeat request failed"

new_case "no address for failures: the problem is still logged"
set_env WATCHDOG_FAIL_URL
echo 85 > "$T/disk"
run_watchdog
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
expect_output "PROBLEM"
expect_pings

new_case "no heartbeat address: nobody is watching, so it is a problem"
set_env WATCHDOG_HEARTBEAT_URL
run_watchdog
expect_problem "WATCHDOG_HEARTBEAT_URL"

new_case "a damaged config file is a problem, by line number"
printf '%s' 'WATCHDOG_HEARTBEAT_URL="https://ping.invalid/S3CR' >> "$T/monitor.env"
run_watchdog
expect_problem "line 7"

new_case "limits that are not numbers are a problem, not a check that never fails"
set_env DISK_MAX_PCT=80%
run_watchdog
expect_problem "DISK_MAX_PCT"
set_env DISK_MAX_PCT
set_env MEM_MIN_MB=0.4G
run_watchdog
expect_problem "MEM_MIN_MB"

new_case "no config file: exit 1 and no request"
rm "${T:?}/monitor.env"
run_watchdog
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
expect_output "PROBLEM"
expect_pings

new_case "monitor.env.example: every line is valid"
cat "$ROOT/ops/monitor/monitor.env.example" > "$T/monitor.env"
set_env "WATCHDOG_STATE_DIR=$T/state"
run_watchdog
[ "$STATUS" -eq 1 ] || fail "exit $STATUS"
! grep -q "line " "$T/output" || fail "a line of the example is not valid"
expect_output "/srv/sparktal/sparktal-be"
expect_output "/srv/sparktal/sparktal-fe"

# ---------------------------------------------------------------- the Cloudflare cron line

LOG_OK="2026-12-28T20:20:01+00:00 unchanged (15 IPv4, 7 IPv6)"
# run_cf_cron <exit code> <line it logs>: the command of the cron file as cron runs it, with sh, the
# script replaced by a stand-in and the paths by ones in $T.
run_cf_cron() {
  local command
  printf '%s\n' '#!/bin/sh' "echo '$2'" "exit $1" > "$T/bin/update-cloudflare-ips"
  chmod +x "$T/bin/update-cloudflare-ips"
  command=$(grep -E '^[0-9]' "$ROOT/ops/cron/update-cloudflare-ips" | sed -E 's/^([^ ]+ ){6}//' \
    | sed -e "s#/usr/local/bin/update-cloudflare-ips#$T/bin/update-cloudflare-ips#" \
      -e "s#/var/log/update-cloudflare-ips.log#$T/cf.log#" -e "s#/root/.config/sparktal-monitor.env#$T/monitor.env#")
  case "$command" in *%*) fail "cron reads an unescaped % as a new line" ;; esac
  : > "$T/pings"
  echo "an older line" > "$T/cf.log"
  STATUS=0
  PATH="$T/bin:$PATH" FAKE_T="$T" sh -c "$command" > "$T/output" 2>&1 < /dev/null || STATUS=$?
}
# What scripts/deploy.sh reads as the refresher's result is the last line of the log.
expect_log() {
  [ "$(cat "$T/cf.log")" = "an older line
$1" ] || fail "log: $(cat "$T/cf.log")"
}

new_case "Cloudflare list refreshed: one request, and the log ends with the script's own line"
run_cf_cron 0 "$LOG_OK"
expect_pings https://ping.invalid/S3CRET-cf
expect_log "$LOG_OK"
[ ! -s "$T/output" ] || fail "cron would mail this output"

new_case "Cloudflare list not refreshed: no request"
run_cf_cron 1 "refusing"
expect_pings
expect_log "refusing"

new_case "Cloudflare list: the heartbeat request fails: the log still ends with the success line"
FAKE_CURL_FAIL=1 run_cf_cron 0 "$LOG_OK"
expect_log "$LOG_OK"
[ ! -s "$T/output" ] || fail "cron would mail this output"

new_case "Cloudflare list: no address, or no config file: it is refreshed all the same"
set_env CF_IPS_HEARTBEAT_URL
run_cf_cron 0 "$LOG_OK"
expect_pings
expect_log "$LOG_OK"
rm "${T:?}/monitor.env"
run_cf_cron 0 "$LOG_OK"
expect_pings
expect_log "$LOG_OK"
[ ! -s "$T/output" ] || fail "cron would mail this output"

new_case "the shared part is the one of the backup script; manifest and cron files"
shared() { sed -n '/^# --- shared (start)/,/^# --- shared (end)/p' "$1"; }
[ -n "$(shared "$WATCHDOG")" ] || fail "no shared part"
[ "$(shared "$WATCHDOG")" = "$(shared "$ROOT/ops/backup/sparktal-backup.sh")" ] || fail "the shared part differs"
for line in "watchdog|ops/monitor/sparktal-watchdog.sh|/usr/local/bin/sparktal-watchdog|0755|root:root|shell" \
  "cron-watchdog|ops/cron/sparktal-watchdog|/etc/cron.d/sparktal-watchdog|0644|root:root|cron" \
  "cron-cf-ips|ops/cron/update-cloudflare-ips|/etc/cron.d/update-cloudflare-ips|0644|root:root|cron"; do
  grep -qxF "$line" "$ROOT/ops/manifest" || fail "not in the manifest: $line"
done
for file in sparktal-watchdog update-cloudflare-ips; do
  [ -z "$(tail -c 1 "$ROOT/ops/cron/$file")" ] || fail "$file: no newline at the end"
  grep -q '^PATH=.*/usr/local/bin.*/usr/bin' "$ROOT/ops/cron/$file" || fail "$file: no PATH"
done

finish_case
echo "$PASSED cases passed"
