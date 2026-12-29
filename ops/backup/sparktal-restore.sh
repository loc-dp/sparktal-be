#!/usr/bin/env bash
# Reads the backups that sparktal-backup.sh made. Installed as /usr/local/bin/sparktal-restore.sh,
# run as root; cron runs `drill` once a month. Test: bash ops/backup/test_backup.sh
#
#   sparktal-restore.sh list                       the dumps in storage
#   sparktal-restore.sh fetch <key> <file>         download one, for a real restore
#   sparktal-restore.sh drill [<key>]              restore a dump (default: the newest daily one) into a
#                                                  throwaway Postgres without a network, compare its row
#                                                  counts and remove it. Production is only read.
#                                                  Without a key, success requests the heartbeat.
#   sparktal-restore.sh restore-objects <prefix>   copy uploads (cvs/, or cvs/2026/10/) back to
#                                                  production's bucket. Files that are there stay as they
#                                                  are; files the app deleted on purpose come back too.
#   sparktal-restore.sh import-legacy              once: copy the old backups/ folder of production's
#                                                  bucket to db/legacy/
#
# restore-objects needs a key that may write to production's bucket. It is not kept on the server;
# give it for the one call, from a root shell, so that it reaches neither the history nor `ps`:
#   read -r  RESTORE_S3_ACCESS_KEY_ID;     export RESTORE_S3_ACCESS_KEY_ID
#   read -rs RESTORE_S3_SECRET_ACCESS_KEY; export RESTORE_S3_SECRET_ACCESS_KEY
#
# Exit: 0 ok, 2 configuration or usage, 4 storage, 6 another drill is running, 7 the drill failed,
# 1 stopped by a signal. Settings: /root/.config/sparktal-backup.env, the ones of the backup.
set -euo pipefail

NAME=sparktal-restore
ENV_FILE=${SPARKTAL_BACKUP_ENV:-/root/.config/sparktal-backup.env}
LOCK=${SPARKTAL_RESTORE_LOCK:-/var/lock/sparktal-restore.lock}
WORK=${TMPDIR:-/var/tmp}
CONTAINER=sparktal-restore-drill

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

# --- database and storage (start): the same lines in sparktal-backup.sh and sparktal-restore.sh ---
# The folders of the bucket that hold what people uploaded: every `upload_to` of the models except
# cv-parses/, jd-parses/ and cv-exports/, which the app deletes again by itself.
PREFIXES="pool-cvs/ cvs/ chat/ companies/"
CONFIG_NAMES="BACKUP_S3_ENDPOINT BACKUP_S3_BUCKET BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY
  SOURCE_S3_ENDPOINT SOURCE_S3_BUCKET SOURCE_S3_ACCESS_KEY_ID SOURCE_S3_SECRET_ACCESS_KEY
  BACKUP_STACK_DIR BACKUP_MIN_BYTES BACKUP_KNOWN_MISSING_CVS
  BACKUP_HEARTBEAT_URL BACKUP_FAIL_URL RESTORE_HEARTBEAT_URL"

# read_config <file>: CONFIG_NAMES, with the defaults filled in.
read_config() {
  # shellcheck disable=SC2086  # split into names
  read_env "$1" $CONFIG_NAMES
  BACKUP_STACK_DIR=${BACKUP_STACK_DIR:-/srv/sparktal/sparktal-be}
  SOURCE_S3_ENDPOINT=${SOURCE_S3_ENDPOINT:-$BACKUP_S3_ENDPOINT}
}

# remote <name> <endpoint> <key id> <secret>: an rclone remote that exists only in the environment.
# NO_CHECK_BUCKET: a key for one bucket may not create buckets, which rclone would otherwise try.
remote() {
  export RCLONE_CONFIG=/dev/null
  export "RCLONE_CONFIG_$1_TYPE=s3" "RCLONE_CONFIG_$1_PROVIDER=Cloudflare" "RCLONE_CONFIG_$1_REGION=auto" \
    "RCLONE_CONFIG_$1_NO_CHECK_BUCKET=true" "RCLONE_CONFIG_$1_ENDPOINT=$2" \
    "RCLONE_CONFIG_$1_ACCESS_KEY_ID=$3" "RCLONE_CONFIG_$1_SECRET_ACCESS_KEY=$4"
}

# What a failed command may say in a log. Postgres quotes rows and rclone names files after people, so
# nothing is quoted from a message except these words, names from the database's schema, and the
# random part of a file's name, which finds the object in the bucket.
SAFE_WORDS="could not (read from input file|open file|write|execute query|connect|translate host name)|end of file\
|unexpected end|did not find magic string|unsupported version|COPY failed|query failed|server closed the connection\
|connection (refused|reset|timed out)|does not exist|already exists|duplicate key|violates [a-z-]+( [a-z]+)? constraint\
|invalid input syntax|invalid byte sequence|value too long|permission denied|must be owner|authentication failed\
|read-only transaction|out of memory|no space left on device|(lock|statement) timeout|too many clients\
|is (starting up|shutting down|not running)|No such container|No such file or directory|Cannot connect to the Docker daemon\
|pull access denied|manifest unknown|AccessDenied|Forbidden|NoSuchBucket|NoSuchKey|SignatureDoesNotMatch\
|InvalidAccessKeyId|SlowDown|status ?code: [0-9]{3}|no such host|i/o timeout|TLS handshake|x509|deadline exceeded\
|directory not found|corrupted on transfer|[0-9]+ (differences|errors)"

# joined <count>: that many different lines of the input, in one line.
joined() { awk -v most="$1" '!seen[$0]++ && ++n <= most {printf "%s%s", sep, $0; sep = ", "}'; }

# summary <file>: the safe part of the messages in it. Of a Postgres tool that is the first error line
# up to a quoted value; DETAIL, CONTEXT, HINT and the statement come after it.
summary() {
  local error words names='' keys
  error=$(grep -aEm 1 '^([a-z_]+: )?(error|ERROR|FATAL|PANIC):|^Error response from daemon:' "$1" | sed 's/: ".*//') || true
  if [ -n "$error" ]; then
    words=$(grep -aioE "$SAFE_WORDS" <<< "$error" | joined 4) || true
    names=$(grep -aoE '(table|relation|column|constraint|index|extension) "[A-Za-z_][A-Za-z0-9_.]*"' <<< "$error" \
      | tr -d '"' | joined 2) || true
  else
    words=$(grep -aioE "$SAFE_WORDS" "$1" | joined 4) || true
  fi
  keys=$(grep -aoE '_[0-9a-f]{16}\.[A-Za-z]' "$1" | cut -c 2-17 | grep '[a-f]' | joined 3) || true
  echo "${words:-a message that may not be logged}${names:+; $names}${keys:+; key part $keys}"
}

# quietly <label> <command>...: its messages go to a private file, and a summary to the log if it
# fails. For the whole message: `fetch` a dump and run pg_restore by hand, in a terminal.
quietly() {
  local label=$1 status=0
  shift
  "$@" 2> "$TMP/stderr" || status=$?
  [ "$status" -eq 0 ] || log "$label ended with $status: $(summary "$TMP/stderr")"
  return "$status"
}

run_rclone() { quietly "rclone $1" rclone "$@"; }

# remote_size <remote path>: the size of this one object; nothing when it is not there, which rclone
# does not report as an error.
remote_size() {
  local listing
  listing=$(run_rclone lsl "$1") || return 1
  awk '{size = $1} END {if (NR == 1) print size}' <<< "$listing"
}
local_size() { echo $(($(wc -c < "$1"))); }

# list_files <remote folder> <file>: the names below it, sorted. The empty line at the end can only
# be written while the disk has room, so a list cut short by a full disk is not taken for a list.
list_files() {
  { run_rclone lsf -R --files-only "$1" && echo; } > "$2.raw" || return 1
  sed '/^$/d' "$2.raw" | sort > "$2"
}

# copy_listed <from> <to> <list>: copies the listed files that are not there yet, never replacing or
# deleting one, and proves that they arrived. rclone passes over a listed file it cannot find without
# a word, so the last part looks for names that did not arrive although the source still has them.
copy_listed() {
  local lost
  run_rclone copy --ignore-existing --files-from-raw "$3" --transfers 2 --s3-upload-concurrency 1 "$1" "$2" \
    || return 1
  run_rclone check --one-way --size-only --files-from-raw "$3" "$1" "$2" || return 1
  list_files "$2" "$TMP/arrived" || return 1
  comm -23 "$3" "$TMP/arrived" > "$TMP/absent" || return 1
  [ -s "$TMP/absent" ] || return 0
  list_files "$1" "$TMP/source-now" || return 1
  lost=$(comm -12 "$TMP/absent" "$TMP/source-now" | wc -l) || return 1
  [ "$lost" -eq 0 ] || { log "$((lost)) of the listed files did not arrive"; return 1; }
}

# stack_value <name>: a value of the stack's .env.production.
stack_value() {
  sed -n "s/^$1=//p" "$BACKUP_STACK_DIR/.env.production" | tail -n 1 | tr -d '\r' \
    | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

# production_query <sql>: the session is read-only, whatever the SQL is.
production_query() {
  quietly psql compose "$BACKUP_STACK_DIR" exec -T -e "PGOPTIONS=-c default_transaction_read_only=on" postgres \
    psql -U "$DB_USER" -d "$DB_NAME" -XAt -F ' ' -v ON_ERROR_STOP=1 -c "$1" < /dev/null
}

# count_sql <table>...: one row per table, its name and its number of rows.
count_sql() {
  local table union=
  for table in "$@"; do
    printf "%sSELECT '%s', count(*) FROM public.%s" "$union" "$table" "$table"
    union=" UNION ALL "
  done
}
# --- database and storage (end) ---

usage() {
  echo "usage: sparktal-restore.sh list | fetch <key> <file> | drill [<key>] | restore-objects <prefix> | import-legacy" >&2
  exit 2
}

TMP=
DONE=0
CONTAINER_OURS=0 # 1 while a container of that name can only be this run's
remove_container() { docker rm -f -v "$CONTAINER" > /dev/null 2>&1; }
finish() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  [ "$DONE" = 1 ] || [ "$status" -ne 0 ] || status=1
  if [ "$CONTAINER_OURS" = 1 ]; then
    remove_container || log "a copy of production's data is left, remove it: docker rm -f -v $CONTAINER"
  fi
  [ -z "$TMP" ] || rm -rf "${TMP:?}"
  exit "$status"
}

# download <key> <file>: fails unless the whole object is there afterwards.
download() {
  local size
  size=$(remote_size "DST:$BACKUP_S3_BUCKET/$1") || return 1
  [ -n "$size" ] || { log "$1 is not in storage"; return 1; }
  run_rclone copyto --ignore-existing "DST:$BACKUP_S3_BUCKET/$1" "$2" || return 1
  { [ -f "$2" ] && [ "$(local_size "$2")" = "$size" ]; } || { log "$1 did not arrive whole"; return 1; }
}

list() {
  local listing
  listing=$(run_rclone lsl "DST:$BACKUP_S3_BUCKET/db/") || fail 4 "cannot list the backups"
  [ -n "$listing" ] || fail 4 "there are no backups in storage"
  printf '%s\n' "$listing"
}

fetch() { # <key> <file>
  [ ! -e "$2" ] || fail 2 "$2 exists already"
  download "$1" "$2" || { rm -f "${2:?}"; fail 4 "could not download $1"; }
  log "wrote $2"
}

drill_query() {
  quietly psql docker exec "$CONTAINER" psql -U postgres -d drill -XAt -F ' ' -v ON_ERROR_STOP=1 -c "$1" < /dev/null
}

# drill [<key>]: runs with the drill's lock held.
drill() {
  local key=${1:-} image tables sql ready='' extension extensions wrong

  case "$key" in
    '' | db/daily/*.dump | db/monthly/*.dump) ;;
    *) fail 2 "only a .dump in db/daily/ or db/monthly/ has counts to compare" ;;
  esac
  image=$(sed -n 's/^ *image: *\(postgres:[^ ]*\) *$/\1/p' "$BACKUP_STACK_DIR/compose.prod.yaml" | head -n 1) || true
  [ -n "$image" ] || fail 2 "no postgres image in $BACKUP_STACK_DIR/compose.prod.yaml"

  if [ -z "$key" ]; then
    list_files "DST:$BACKUP_S3_BUCKET/db/daily/" "$TMP/daily" || fail 4 "cannot list the backups"
    key=$(grep '\.dump$' "$TMP/daily" | tail -n 1) || fail 4 "there is no daily backup"
    key="db/daily/$key"
  fi
  download "${key%.dump}.counts" "$TMP/counts" || fail 4 "could not download the counts of $key"
  download "$key" "$TMP/dump" || fail 4 "could not download $key"
  # The table names go into SQL.
  awk 'NF != 3 || $1 !~ /^[a-z_]+$/ || $2 !~ /^[0-9]+$/ || $3 !~ /^[0-9]+$/ {bad = 1}
       $1 == "accounts_user" && $2 > 0 {users = 1}
       END {exit bad || !users}' "$TMP/counts" || fail 7 "the counts of $key are damaged"
  tables=$(cut -d' ' -f1 "$TMP/counts")
  # shellcheck disable=SC2086  # split into names
  sql=$(count_sql $tables)

  # With the lock held, a container of this name is left from a drill that was killed outright.
  CONTAINER_OURS=1
  remove_container || true
  quietly "docker run" docker run -d --name "$CONTAINER" --network none --memory 384m \
    -e POSTGRES_PASSWORD=drill "$image" > /dev/null || fail 7 "could not start $image"
  # Over TCP: the server that initialises the data folder, and then stops, listens on the socket only.
  for _ in $(seq 1 60); do
    if docker exec "$CONTAINER" pg_isready -h 127.0.0.1 -U postgres -q < /dev/null 2> /dev/null; then ready=1; break; fi
    sleep 2
  done
  [ -n "$ready" ] || fail 7 "the drill's Postgres did not start within two minutes"
  quietly createdb docker exec "$CONTAINER" createdb -U postgres drill < /dev/null \
    || fail 7 "could not create the database"
  quietly pg_restore docker exec -i "$CONTAINER" pg_restore -U postgres -d drill \
    --no-owner --no-acl --exit-on-error < "$TMP/dump" || fail 7 "pg_restore of $key failed"

  extensions=$(drill_query "SELECT extname FROM pg_extension") || fail 7 "cannot read the extensions"
  for extension in unaccent pg_trgm; do
    grep -qx "$extension" <<< "$extensions" || fail 7 "the restored database has no extension $extension"
  done
  drill_query "$sql" > "$TMP/restored" || fail 7 "cannot count the restored rows"
  [ "$(wc -l < "$TMP/restored")" -eq "$(wc -l < "$TMP/counts")" ] || fail 7 "cannot count every restored table"

  # For the reader only: rows written since the dump make a difference, and production may be gone.
  : > "$TMP/production"
  if [ -r "$BACKUP_STACK_DIR/.env.production" ]; then
    DB_USER=$(stack_value POSTGRES_USER)
    DB_NAME=$(stack_value POSTGRES_DB)
    production_query "$sql" > "$TMP/production" 2> /dev/null || : > "$TMP/production"
  fi
  awk 'BEGIN {printf "%-32s %10s %15s\n", "table", "restored", "production-now"}
       FILENAME == ARGV[1] {now[$1] = $2; next}
       {printf "%-32s %10s %15s\n", $1, $2, ($1 in now) ? now[$1] : "-"}' "$TMP/production" "$TMP/restored"

  wrong=$(awk 'FILENAME == ARGV[1] {rows[$1] = $2; next}
    {low = $2 + 0; high = $3 + 0; if (low > high) {low = $3 + 0; high = $2 + 0}
     if (!($1 in rows) || rows[$1] + 0 < low || rows[$1] + 0 > high)
       printf "%s has %s rows, not %d to %d; ", $1, rows[$1], low, high}' "$TMP/restored" "$TMP/counts") \
    || fail 7 "cannot compare the counts"
  [ -z "$wrong" ] || fail 7 "$key: ${wrong%; }"

  remove_container || fail 7 "the drill passed, but its container is still there"
  CONTAINER_OURS=0
  log "drill ok: $key"
  # The heartbeat says that the newest backup can be restored, not that this one can.
  [ -z "${1:-}" ] || return 0
  if [ -z "$RESTORE_HEARTBEAT_URL" ]; then
    log "WARNING RESTORE_HEARTBEAT_URL is not set: nobody hears about a drill that stops running"
  else
    request "$RESTORE_HEARTBEAT_URL" || log "WARNING the heartbeat request failed; the drill itself is good"
  fi
}

restore_objects() { # <prefix>
  local prefix=${1%/}/ absent
  case " $PREFIXES " in *" ${prefix%%/*}/ "*) ;; *) fail 2 "the prefix must start with one of: $PREFIXES" ;; esac
  case "$prefix" in *..* | *//* | *[!A-Za-z0-9/_-]*) fail 2 "not a folder: $prefix" ;; esac
  absent=$(missing SOURCE_S3_BUCKET RESTORE_S3_ACCESS_KEY_ID RESTORE_S3_SECRET_ACCESS_KEY)
  [ -z "$absent" ] || fail 2 "no value for: $absent"
  remote PROD "$SOURCE_S3_ENDPOINT" "$RESTORE_S3_ACCESS_KEY_ID" "$RESTORE_S3_SECRET_ACCESS_KEY"

  list_files "DST:$BACKUP_S3_BUCKET/objects/$prefix" "$TMP/names" || fail 4 "cannot list objects/$prefix"
  [ -s "$TMP/names" ] || fail 4 "there is nothing in objects/$prefix"
  sed "s#^#$prefix#" "$TMP/names" > "$TMP/list"
  copy_listed "DST:$BACKUP_S3_BUCKET/objects" "PROD:$SOURCE_S3_BUCKET" "$TMP/list" \
    || fail 4 "not every file was copied back"
  log "$prefix: $(($(wc -l < "$TMP/list"))) files are in $SOURCE_S3_BUCKET again"
}

import_legacy() {
  local absent from to place size
  absent=$(missing SOURCE_S3_BUCKET SOURCE_S3_ACCESS_KEY_ID SOURCE_S3_SECRET_ACCESS_KEY)
  [ -z "$absent" ] || fail 2 "$ENV_FILE has no value for: $absent"
  remote SRC "$SOURCE_S3_ENDPOINT" "$SOURCE_S3_ACCESS_KEY_ID" "$SOURCE_S3_SECRET_ACCESS_KEY"
  from="SRC:$SOURCE_S3_BUCKET/backups/"
  to="DST:$BACKUP_S3_BUCKET/db/legacy/"
  list_files "$from" "$TMP/list" || fail 4 "cannot list the old backups"
  [ -s "$TMP/list" ] || fail 4 "there are no old backups in $SOURCE_S3_BUCKET/backups/"
  copy_listed "$from" "$to" "$TMP/list" || fail 4 "not every old backup was copied"
  for place in "source $from" "db/legacy/ $to"; do
    size=$(run_rclone size --json "${place#* }") || fail 4 "cannot measure ${place%% *}"
    log "${place%% *}: $(sed -E 's/.*"count":([0-9]+).*"bytes":([0-9]+).*/\1 files, \2 bytes/' <<< "$size")"
  done
}

case "${1:-} $#" in
  "list 1" | "fetch 3" | "drill 1" | "drill 2" | "restore-objects 2" | "import-legacy 1") ;;
  *) usage ;;
esac
command=$1
shift

trap finish EXIT
trap 'log "stopped by a signal"; exit 1' HUP INT TERM

read_config "$ENV_FILE"
[ -z "$ENV_ERRORS" ] || fail 2 "${ENV_ERRORS%; }"
absent=$(missing BACKUP_S3_ENDPOINT BACKUP_S3_BUCKET BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY)
[ -z "$absent" ] || fail 2 "$ENV_FILE has no value for: $absent"
command -v rclone > /dev/null || fail 2 "rclone is not installed"
remote DST "$BACKUP_S3_ENDPOINT" "$BACKUP_S3_ACCESS_KEY_ID" "$BACKUP_S3_SECRET_ACCESS_KEY"

work_name=$NAME
if [ "$command" = drill ]; then
  status=0
  take_lock "$LOCK" || status=$?
  [ "$status" -ne 1 ] || fail 6 "another drill is running"
  [ "$status" -eq 0 ] || fail 2 "cannot open the lock file $LOCK"
  # A drill that was killed outright leaves its dump behind; with the lock held, no other needs it.
  work_name=sparktal-drill
  rm -rf "${WORK:?}/${work_name:?}".??????
fi
# Any other call that was killed outright leaves a folder too, in which a list names people's files.
# Younger ones may belong to a call that still runs.
find "$WORK/" -mindepth 1 -maxdepth 1 -type d \( -name 'sparktal-restore.??????' -o -name 'sparktal-drill.??????' \) \
  -user "$(id -u)" -mmin +1440 -exec rm -rf {} + 2> /dev/null || log "WARNING could not clear old folders in $WORK"
TMP=$(mktemp -d "$WORK/$work_name.XXXXXX") || fail 4 "cannot make a temporary folder in $WORK"

case "$command" in
  list) list ;;
  fetch) fetch "$@" ;;
  drill) drill "$@" ;;
  restore-objects) restore_objects "$@" ;;
  import-legacy) import_legacy ;;
esac
DONE=1
