#!/usr/bin/env bash
# Checks production every five minutes and requests a heartbeat address when all is well. The
# monitoring service raises the alarm when the requests stop, so a dead server is noticed as well.
# Installed as /usr/local/bin/sparktal-watchdog, run as root from /etc/cron.d/sparktal-watchdog.
# Test: bash ops/monitor/test_watchdog.sh
#
# A problem: a service of a stack that has no running container or fails its health check, a
# container that Docker restarted (for three runs), a disk that is too full, too little memory, and
# anything that cannot be found out. The services come from the compose files, so a new one is
# watched without a change here.
#
# A service that fails its health check three runs in a row is restarted, once until it is healthy
# again and at most three times in 24 hours. Not while Postgres or Redis of its stack is not healthy:
# it would not help. And never Postgres or Redis: a restart would cut off every user, and could lose
# what they are still writing.
#
# While <stack folder>/.git/sparktal-deploying is there and younger than 30 minutes, the containers of
# that stack may be missing or unhealthy: this is logged, and is no problem. scripts/deploy.sh of that
# stack's repository writes the file on the server when it begins and removes it when it ends.
#
# Exit: 0 all is well and the heartbeat was requested; 1 otherwise, with a log line per problem.
# Settings: /root/.config/sparktal-monitor.env (0600), see ops/monitor/monitor.env.example.
set -euo pipefail

NAME=sparktal-watchdog
ENV_FILE=${SPARKTAL_MONITOR_ENV:-/root/.config/sparktal-monitor.env}

# --- shared (start): the same lines in sparktal-backup.sh, sparktal-restore.sh and
# sparktal-watchdog.sh, each of which is installed as a single file; the harnesses compare them ---
export LC_ALL=C
umask 077
trap '' PIPE # a reader that went away must not keep the clean-up from running

# Never fails: a log on a full disk must not stop a failure from being reported.
log() { printf '%s %s: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$NAME" "$*" >&2 2> /dev/null || true; }
fail() { # <exit code> <reason>
  local code=$1
  shift
  log "FAILED: $*"
  exit "$code"
}

# read_env <file> <name>...: sets these variables from the NAME=value lines of the file, or to
# nothing. It does not source the file: bash would run a damaged line and print it, secret included.
# What is wrong ends up in ENV_ERRORS, by line number; the good lines are set all the same.
read_env() {
  local file=$1 names line name value number=0
  shift
  names=" $* "
  ENV_ERRORS=
  for name in "$@"; do printf -v "$name" '%s' ''; done
  if [ ! -f "$file" ] || [ ! -r "$file" ]; then ENV_ERRORS="cannot read $file"; return 0; fi
  # shellcheck disable=SC2012  # one known file, and only its mode
  case "$(ls -ld "$file")" in
    ????------*) ;;
    *) ENV_ERRORS="others can read $file, chmod 600 it; " ;;
  esac
  while IFS= read -r line || [ -n "$line" ]; do
    number=$((number + 1))
    line=${line%$'\r'}
    case "$line" in '' | '#'*) continue ;; esac
    name=${line%%=*}
    value=${line#*=}
    case "$value" in
      \"*\" | \'*\') value=${value:1:${#value}-2} ;;
      *[\"\']*) name= ;; # an open quote: the rest of the line is missing
    esac
    case "$line" in *=*) ;; *) name= ;; esac
    case "$name" in
      '' | *[!A-Z0-9_]*) ENV_ERRORS="${ENV_ERRORS}line $number of $file is not NAME=value; "; continue ;;
    esac
    case "$names" in
      *" $name "*) printf -v "$name" '%s' "$value" ;;
      *) ENV_ERRORS="${ENV_ERRORS}line $number of $file sets an unknown name; " ;;
    esac
  done < "$file"
}

# missing <name>...: prints the names among these that have no value.
missing() {
  local name
  for name in "$@"; do [ -n "${!name:-}" ] || printf '%s ' "$name"; done
}

# request <url>: the address is a secret, so curl reads it from stdin (`ps` shows arguments) and its
# messages are dropped.
request() {
  case "$1" in http://* | https://*) ;; *) return 1 ;; esac
  case "$1" in *[[:space:]\"\\]*) return 1 ;; esac
  { printf 'url = "%s"\n' "$1" | curl -fsS -m 10 --retry 3 -o /dev/null -K -; } > /dev/null 2>&1
}

# compose <stack folder> <arguments>
compose() (
  cd "$1" || exit 1
  shift
  files=(-f compose.prod.yaml)
  [ ! -f compose.vps.yaml ] || files+=(-f compose.vps.yaml)
  exec docker compose --env-file .env.production "${files[@]}" "$@"
)

# take_lock <file>: 1 when another run holds it, 2 when the file cannot be opened. The lock ends with
# the process. Without flock (macOS, for the harness) there is no lock.
take_lock() {
  { : >> "$1"; } 2> /dev/null || return 2
  exec 9>> "$1"
  ! command -v flock > /dev/null || flock -n 9 || return 1
}
# --- shared (end) ---

PROBLEMS=0
problem() {
  PROBLEMS=$((PROBLEMS + 1))
  log "PROBLEM: $*"
}

# number <name> <default>: puts the default into a setting that is empty, or not a number, which
# the comparisons below would silently pass over.
number() {
  case "${!1}" in
    '') ;;
    *[!0-9]*) problem "$1 is not a number; using $2" ;;
    *) return 0 ;;
  esac
  printf -v "$1" '%s' "$2"
}

# --- What the last run saw, a line per service:
#   <stack folder>/<service> <container> <its restarts> <runs unhealthy> <runs left to report a restart>
# a line per restart in the last 24 hours, and one per problem that was logged during a deploy:
#   restarted <stack folder>/<service> <time>
#   deploy <the problem>
STATE= # of the last run
NEW_STATE= # of this one
RESTARTS= # to do once NEW_STATE is saved: lines of <stack folder> <service> <container>
MAX_RESTARTS=3 # of one service in 24 hours
remember() { NEW_STATE="$NEW_STATE$*"$'\n'; }
last_state() { # <stack folder>/<service>: the other four fields, if that line is whole
  awk -v key="$1" '$1 == key && NF == 5 && ($3 $4 $5) ~ /^[0-9]+$/ {print $2, $3, $4, $5; exit}' <<< "$STATE"
}
save_state() {
  { printf '%s' "$NEW_STATE" > "$WATCHDOG_STATE_DIR/services.new" \
    && mv -f "$WATCHDOG_STATE_DIR/services.new" "$WATCHDOG_STATE_DIR/services"; } 2> /dev/null
}

# --- Deploys
# A deploy takes minutes. A mark that is older was left by one that was cut off, and must not keep
# the watchdog quiet for good.
DEPLOY_MINUTES=30
DEPLOYING= # 1 while the stack being checked is deployed
# marker_age <stack folder>: seconds since its deploy began; nothing without a mark.
marker_age() {
  local began
  began=$(date -r "$1/.git/sparktal-deploying" +%s 2> /dev/null) || return 0
  echo $(($(date +%s) - began))
}
is_deploying() { [ -n "$1" ] && [ "$1" -ge 0 ] && [ "$1" -lt $((DEPLOY_MINUTES * 60)) ]; } # <age>

# container_problem <text>: a problem, unless a deploy explains it; then it is logged once.
container_problem() {
  if [ -z "$DEPLOYING" ]; then problem "$*"; return 0; fi
  grep -qxF -- "deploy $*" <<< "$STATE" || log "during a deploy: $*"
  remember "deploy $*"
}

# look <container>: its status, health, number of restarts by Docker, and whether it is a one-off;
# 1 when Docker does not say, 2 when there is no such container.
look() {
  local info
  if info=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{index .Config.Labels "com.docker.compose.oneoff"}}' "$1" 2>&1); then
    echo "${info##*$'\n'}" # after a warning, if there is one
    return 0
  fi
  case "$info" in *[Nn]"o such "*) return 2 ;; esac
  return 1
}

# check_service <stack folder> <service>: sets SERVICE_OK=1 when it is up and healthy.
check_service() {
  local key="$1/$2" stack="${1##*/}" last ids each info failure
  local id='' status='' health='' restarts=0
  local seen_status seen_health seen_restarts one_off
  local last_id='' last_restarts=0 unhealthy=0 report=0
  SERVICE_OK=
  last=$(last_state "$key")
  [ -z "$last" ] || read -r last_id last_restarts unhealthy report <<< "$last"

  failure=0
  ids=$(compose "$1" ps -a -q "$2" 2> /dev/null) || failure=1
  for each in $ids; do
    info=$(look "$each") || failure=$?
    if [ "$failure" -eq 2 ]; then failure=0; continue; fi # removed since `ps`
    [ "$failure" -eq 0 ] || break
    read -r seen_status seen_health seen_restarts one_off <<< "$info"
    # A leftover `compose run` is not the service. A failed swap leaves a container that never
    # started beside the one that runs.
    [ "$one_off" != True ] || continue
    if [ -z "$id" ] || { [ "$status" != running ] && [ "$seen_status" = running ]; }; then
      id=$each status=$seen_status health=$seen_health restarts=$seen_restarts
    fi
  done
  if [ "$failure" -ne 0 ]; then
    problem "$stack: cannot ask Docker about $2"
    [ -z "$last" ] || remember "$key $last"
    return 0
  fi
  if [ -z "$id" ]; then container_problem "$stack: $2 has no container"; return 0; fi

  # A container seen for the first time ever may have old restarts; one that replaced another has not.
  if [ -z "$last" ]; then
    last_restarts=$restarts
  elif [ "$id" != "$last_id" ]; then
    last_restarts=0 unhealthy=0 report=0
  fi
  [ "$restarts" -le "$last_restarts" ] || report=3
  if [ "$report" -gt 0 ]; then
    container_problem "$stack: $2 was restarted by Docker, $restarts times by now"
    report=$((report - 1))
    [ -z "$DEPLOYING" ] || report=0
  fi

  case "$status $health" in
    "running healthy" | "running none") unhealthy=0 SERVICE_OK=1 ;;
    "running starting") ;; # says nothing yet, so the count stays: also after our own restart
    "running "*)
      if [ -n "$DEPLOYING" ]; then
        container_problem "$stack: $2 is $health"
        unhealthy=0
      elif [ -n "$DOWN" ]; then
        # It cannot get healthy, so a restart would only cut off what it still does.
        problem "$stack: $2 is $health; not counted, for this is not healthy either:$DOWN"
        unhealthy=0
      else
        unhealthy=$((unhealthy + 1))
        problem "$stack: $2 is $health, for $unhealthy runs now"
        if [ "$unhealthy" -eq 3 ]; then plan_restart "$1" "$2" "$id"; fi
      fi
      ;;
    *) container_problem "$stack: $2 is $status"; unhealthy=0 ;;
  esac
  remember "$key $id $restarts $unhealthy $report"
}

plan_restart() { # <stack folder> <service> <container>
  local before
  case "$2" in postgres | redis) return 0 ;; esac
  before=$(awk -v key="$1/$2" '$1 == "restarted" && $2 == key {n++} END {print n + 0}' <<< "$NEW_STATE")
  if [ "$before" -ge "$MAX_RESTARTS" ]; then
    log "${1##*/}: not restarting $2: $before restarts in 24 hours are the limit"
    return 0
  fi
  remember "restarted $1/$2 $(date +%s)"
  RESTARTS="$RESTARTS$*"$'\n'
}

restart() { # <stack folder> <service> <container>
  local stack="${1##*/}" info
  # Since the check, someone may have stopped it on purpose, or a deploy may have begun.
  info=$(look "$3") || info=
  case "$info" in
    "running unhealthy "*) ;;
    *) log "$stack: $2 is no longer running and unhealthy: left alone"; return 0 ;;
  esac
  if is_deploying "$(marker_age "$1")"; then log "$stack: a deploy began: $2 is left alone"; return 0; fi
  log "$stack: restarting $2"
  docker restart -t 60 "$3" > /dev/null 2>&1 < /dev/null || problem "$stack: could not restart $2"
}

check_stack() { # <stack folder>
  local services service age stores others
  DEPLOYING=
  age=$(marker_age "$1")
  if is_deploying "$age"; then
    DEPLOYING=1
  elif [ -n "$age" ] && [ "$age" -lt 0 ]; then
    log "$1/.git/sparktal-deploying has a time in the future: ignored"
  elif [ -n "$age" ]; then
    log "$1/.git/sparktal-deploying is older than $DEPLOY_MINUTES minutes: ignored"
  fi

  services=$(compose "$1" config --services 2> /dev/null) || services=
  if [ -z "$services" ]; then
    problem "cannot read the services of $1"
    NEW_STATE="$NEW_STATE$(awk -v prefix="$1/" 'index($1, prefix) == 1' <<< "$STATE")"$'\n'
    return 0
  fi
  # Postgres and Redis go first: while one of them is down, no other service is restarted.
  stores=$(grep -xE 'postgres|redis' <<< "$services") || true
  others=$(grep -vxE 'postgres|redis|migrate' <<< "$services") || true # migrate runs once and ends
  DOWN=
  for service in $stores; do
    check_service "$1" "$service"
    [ -n "$SERVICE_OK" ] || DOWN="$DOWN $service"
  done
  for service in $others; do check_service "$1" "$service"; done
}

check_disk() {
  local used
  used=$(df -P / | awk 'NR == 2 {sub(/%/, "", $5); print $5}') || used=
  case "$used" in '' | *[!0-9]*) problem "cannot read the disk usage"; return 0 ;; esac
  [ "$used" -le "$DISK_MAX_PCT" ] || problem "the disk is $used% full, more than $DISK_MAX_PCT%"
}

check_memory() {
  local free
  free=$(awk '$1 == "MemAvailable:" {print int($2 / 1024)}' "$WATCHDOG_MEMINFO" 2> /dev/null) || free=
  case "$free" in '' | *[!0-9]*) problem "cannot read the available memory"; return 0 ;; esac
  [ "$free" -ge "$MEM_MIN_MB" ] || problem "only $free MB of memory available, less than $MEM_MIN_MB"
}

read_env "$ENV_FILE" WATCHDOG_HEARTBEAT_URL WATCHDOG_FAIL_URL CF_IPS_HEARTBEAT_URL WATCHDOG_STACKS \
  DISK_MAX_PCT MEM_MIN_MB WATCHDOG_STATE_DIR WATCHDOG_MEMINFO
[ -z "$ENV_ERRORS" ] || problem "${ENV_ERRORS%; }"
[ -r "$ENV_FILE" ] || exit 1 # nobody to tell, and nothing to check by
[ -n "$WATCHDOG_HEARTBEAT_URL" ] || problem "$ENV_FILE has no value for WATCHDOG_HEARTBEAT_URL"
WATCHDOG_STACKS=${WATCHDOG_STACKS:-/srv/sparktal/sparktal-be /srv/sparktal/sparktal-fe}
WATCHDOG_STATE_DIR=${WATCHDOG_STATE_DIR:-/var/lib/sparktal-watchdog}
WATCHDOG_MEMINFO=${WATCHDOG_MEMINFO:-/proc/meminfo}
number DISK_MAX_PCT 80
number MEM_MIN_MB 400

# A folder that cannot be used shows below, when the state is written.
if mkdir -p "$WATCHDOG_STATE_DIR" 2> /dev/null; then
  status=0
  take_lock "$WATCHDOG_STATE_DIR/lock" || status=$?
  if [ "$status" -eq 1 ]; then
    # Docker hangs, or a restart takes long. No request: the missing heartbeat tells.
    log "the last run is still running"
    exit 1
  fi
fi
STATE=$(cat "$WATCHDOG_STATE_DIR/services" 2> /dev/null) || STATE=
while IFS= read -r line; do
  [ -z "$line" ] || remember "$line"
done <<< "$(awk -v now="$(date +%s)" '$1 == "restarted" && NF == 3 && $3 ~ /^[0-9]+$/ \
  && $3 <= now && now - $3 < 86400' <<< "$STATE")"

for stack in $WATCHDOG_STACKS; do check_stack "$stack"; done
check_disk
check_memory

# Saved before anything is restarted: a run that does not know of a restart would repeat it.
if save_state; then
  while read -r folder service container; do
    [ -z "$folder" ] || restart "$folder" "$service" "$container"
  done <<< "$RESTARTS"
else
  problem "cannot write $WATCHDOG_STATE_DIR/services, so nothing is restarted"
fi

if [ "$PROBLEMS" -gt 0 ]; then
  [ -z "$WATCHDOG_FAIL_URL" ] || request "$WATCHDOG_FAIL_URL" || log "the failure request failed too"
  exit 1
fi
request "$WATCHDOG_HEARTBEAT_URL" || { log "the heartbeat request failed"; exit 1; }
