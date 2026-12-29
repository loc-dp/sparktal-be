#!/usr/bin/env bash
# Backs up production: the database, and the files people uploaded, to a bucket that the app's own
# key cannot reach. Installed as /usr/local/bin/sparktal-backup.sh, run as root from
# /etc/cron.d/sparktal-backup. Restoring: sparktal-restore.sh. Test: bash ops/backup/test_backup.sh
#
#   db/daily/sparktal-<UTC time>.dump     pg_dump -Fc, with .counts beside it: one line per table with
#                                         its rows before and after the dump
#   db/monthly/sparktal-<year-month>.*    the first dump of the month
#   objects/<key in the app's bucket>     the uploads
#
# The heartbeat is requested only after every check has passed. Any failure requests BACKUP_FAIL_URL
# instead. Nothing is ever deleted or replaced in the bucket: its lifecycle rules expire old dumps.
#
# Exit: 0 ok, 2 configuration, 3 dump, 4 upload, 5 files, 6 already running, 1 stopped by a signal.
# Settings: /root/.config/sparktal-backup.env (0600), see ops/backup/backup.env.example.
set -euo pipefail

NAME=sparktal-backup
ENV_FILE=${SPARKTAL_BACKUP_ENV:-/root/.config/sparktal-backup.env}
LOCK=${SPARKTAL_BACKUP_LOCK:-/var/lock/sparktal-backup.lock}
WORK=${TMPDIR:-/var/tmp}
# Counted before and after the dump, and again in the restore drill. Each holds something people
# would miss. A table that is not there fails the backup: it would be the wrong database.
TABLES="accounts_user candidates_application candidates_candidate chat_channel chat_message
  companies_company companies_companymembership companies_office companies_team django_migrations
  hiring_approvalrequest hiring_candidatenote hiring_feedback hiring_interview hiring_placement
  jobs_job jobs_jobassignment jobs_jobchangerequest jobs_jobcomment recruiters_recruiterprofile"
# Counted when they exist: production may still run a release from before them. Move them up once
# it does not.
NEWER_TABLES="hiring_stageaction jobs_jobviewer"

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

TMP=
DONE=0
BACKUP_FAIL_URL=
finish() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  [ "$DONE" = 1 ] || [ "$status" -ne 0 ] || status=1
  [ -z "$TMP" ] || rm -rf "${TMP:?}"
  if [ "$status" -ne 0 ] && [ -n "$BACKUP_FAIL_URL" ]; then
    request "$BACKUP_FAIL_URL" || log "WARNING the failure request failed too"
  fi
  exit "$status"
}
trap finish EXIT
trap 'log "stopped by a signal"; exit 1' HUP INT TERM

# --- Configuration
read_config "$ENV_FILE"
[ -z "$ENV_ERRORS" ] || fail 2 "${ENV_ERRORS%; }"
absent=$(missing BACKUP_S3_ENDPOINT BACKUP_S3_BUCKET BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY \
  SOURCE_S3_BUCKET SOURCE_S3_ACCESS_KEY_ID SOURCE_S3_SECRET_ACCESS_KEY)
[ -z "$absent" ] || fail 2 "$ENV_FILE has no value for: $absent"
[ "$SOURCE_S3_BUCKET" != "$BACKUP_S3_BUCKET" ] || fail 2 "the backup bucket is the app's own bucket"
MIN_BYTES=${BACKUP_MIN_BYTES:-20000}
case "$MIN_BYTES" in *[!0-9]*) fail 2 "BACKUP_MIN_BYTES is not a number" ;; esac
KNOWN_MISSING=${BACKUP_KNOWN_MISSING_CVS:-0}
case "$KNOWN_MISSING" in *[!0-9]*) fail 2 "BACKUP_KNOWN_MISSING_CVS is not a whole number" ;; esac
KNOWN_MISSING=$((10#$KNOWN_MISSING)) # 08 would be read as octal
for file in compose.prod.yaml .env.production; do
  [ -r "$BACKUP_STACK_DIR/$file" ] || fail 2 "cannot read $BACKUP_STACK_DIR/$file"
done
DB_USER=$(stack_value POSTGRES_USER)
DB_NAME=$(stack_value POSTGRES_DB)
[ -z "$(missing DB_USER DB_NAME)" ] || fail 2 "$BACKUP_STACK_DIR/.env.production lacks POSTGRES_USER or POSTGRES_DB"
for tool in docker rclone curl; do
  command -v "$tool" > /dev/null || fail 2 "$tool is not installed"
done
remote SRC "$SOURCE_S3_ENDPOINT" "$SOURCE_S3_ACCESS_KEY_ID" "$SOURCE_S3_SECRET_ACCESS_KEY"
remote DST "$BACKUP_S3_ENDPOINT" "$BACKUP_S3_ACCESS_KEY_ID" "$BACKUP_S3_SECRET_ACCESS_KEY"

status=0
take_lock "$LOCK" || status=$?
[ "$status" -ne 1 ] || fail 6 "another backup is running"
[ "$status" -eq 0 ] || fail 2 "cannot open the lock file $LOCK"

# A run that was killed outright leaves its dump behind; with the lock held, no other run needs it.
rm -rf "${WORK:?}/${NAME:?}".??????
TMP=$(mktemp -d "$WORK/$NAME.XXXXXX") || fail 3 "cannot make a temporary folder in $WORK"

# --- Dump
# shellcheck disable=SC2086  # split into names, here and below
newer_list=$(printf "'%s'," $NEWER_TABLES)
newer=$(production_query "SELECT t FROM unnest(ARRAY[${newer_list%,}]) t WHERE to_regclass('public.' || t) IS NOT NULL") \
  || fail 3 "cannot query the database"
# shellcheck disable=SC2086
COUNT_SQL=$(count_sql $TABLES $newer)
# shellcheck disable=SC2086
table_count=$(set -- $TABLES $newer; echo $#)

production_query "$COUNT_SQL" > "$TMP/before.raw" || fail 3 "cannot count the rows"
quietly pg_dump compose "$BACKUP_STACK_DIR" exec -T postgres pg_dump -U "$DB_USER" -d "$DB_NAME" \
  -Fc --no-owner --no-acl \
  < /dev/null > "$TMP/dump" || fail 3 "pg_dump failed"
production_query "$COUNT_SQL" > "$TMP/after.raw" || fail 3 "cannot count the rows after the dump"

{ sort "$TMP/before.raw" > "$TMP/before" && sort "$TMP/after.raw" > "$TMP/after" \
  && join "$TMP/before" "$TMP/after" > "$TMP/counts"; } || fail 3 "cannot write the row counts"
awk -v tables="$table_count" '
  NF != 3 || $2 !~ /^[0-9]+$/ || $3 !~ /^[0-9]+$/ {bad = 1}
  ($1 == "accounts_user" || $1 == "django_migrations") && ($2 == 0 || $3 == 0) {bad = 1}
  END {exit bad || NR != tables}' "$TMP/counts" \
  || fail 3 "the row counts are incomplete, or the database has no users or no migrations"

bytes=$(local_size "$TMP/dump")
[ "$bytes" -ge "$MIN_BYTES" ] || fail 3 "the dump has only $bytes bytes (BACKUP_MIN_BYTES is $MIN_BYTES)"
# Reads the dump to its end. `pg_restore -l` would read only the table of contents, and a full disk
# can cut a dump short without pg_dump or docker failing.
quietly pg_restore compose "$BACKUP_STACK_DIR" exec -T postgres pg_restore -f /dev/null < "$TMP/dump" \
  || fail 3 "pg_restore cannot read the dump"

# --- Upload
# put <file> <key>: uploads it and compares the size of what is there now.
put() {
  local size
  run_rclone copyto --ignore-existing "$1" "DST:$BACKUP_S3_BUCKET/$2" || return 1
  size=$(remote_size "DST:$BACKUP_S3_BUCKET/$2") || return 1
  [ "$size" = "$(local_size "$1")" ] || { log "$2 has '$size' bytes in storage"; return 1; }
}

now=$(date -u +%Y%m%dT%H%M%SZ)
daily="db/daily/sparktal-$now"
monthly="db/monthly/sparktal-${now:0:4}-${now:4:2}"
# The counts go first: a dump in db/daily/ then always has them.
put "$TMP/counts" "$daily.counts" || fail 4 "could not upload $daily.counts"
put "$TMP/dump" "$daily.dump" || fail 4 "could not upload $daily.dump"

# Here the dump goes first: counts without a dump would be paired with tomorrow's.
size=$(remote_size "DST:$BACKUP_S3_BUCKET/$monthly.dump") || fail 4 "cannot look for $monthly.dump"
if [ -z "$size" ]; then
  put "$TMP/dump" "$monthly.dump" || fail 4 "could not upload $monthly.dump"
  put "$TMP/counts" "$monthly.counts" || fail 4 "could not upload $monthly.counts"
else
  size=$(remote_size "DST:$BACKUP_S3_BUCKET/$monthly.counts") || fail 4 "cannot look for $monthly.counts"
  [ -n "$size" ] || log "WARNING $monthly.dump has no counts: it can be restored, but not drilled"
fi

# --- Files
# One folder that fails does not keep the others from being copied.
cv_files=0
failed=
for prefix in $PREFIXES; do
  list="$TMP/list"
  if ! list_files "SRC:$SOURCE_S3_BUCKET/$prefix" "$list"; then failed="$failed $prefix"; continue; fi
  count=$(wc -l < "$list")
  log "$prefix $((count)) files"
  [ "$prefix" != cvs/ ] || cv_files=$((count))
  [ "$count" -gt 0 ] || continue
  copy_listed "SRC:$SOURCE_S3_BUCKET/$prefix" "DST:$BACKUP_S3_BUCKET/objects/$prefix" "$list" \
    || failed="$failed $prefix"
done
[ -z "$failed" ] || fail 5 "not every file was copied:$failed"
# Every application has a file of its own in cvs/, stored before its row and deleted after it. Fewer
# files: some are lost, or the app keeps them elsewhere now. Those known to be lost do not count, or
# the alarm would never end; no file at all is never right.
applications=$(awk '$1 == "candidates_application" {print $3}' "$TMP/counts")
[ "$applications" -eq 0 ] \
  || { [ "$cv_files" -gt 0 ] && [ "$cv_files" -ge $((applications - KNOWN_MISSING)) ]; } \
  || fail 5 "cvs/ has $cv_files files, but there are $applications applications (BACKUP_KNOWN_MISSING_CVS is $KNOWN_MISSING)"

log "backup ok: $daily.dump ($bytes bytes)"
DONE=1
if [ -z "$BACKUP_HEARTBEAT_URL" ]; then
  log "WARNING BACKUP_HEARTBEAT_URL is not set: nobody hears about a backup that stops running"
else
  request "$BACKUP_HEARTBEAT_URL" || log "WARNING the heartbeat request failed; the backup itself is good"
fi
