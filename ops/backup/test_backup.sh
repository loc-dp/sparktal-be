#!/usr/bin/env bash
# Runs sparktal-backup.sh and sparktal-restore.sh against stand-ins for docker, rclone, curl, flock
# and sleep, found first on PATH: no network, no storage and no Docker daemon is needed.
#
#   bash ops/backup/test_backup.sh     stops, non-zero, at the first failed case
#
# A case is: new_case "name", then [FAKE_X=1] run_backup or run_restore <arguments>, then expect_*
# lines. Everything it touches lives in $T: bin/ (the fakes), stack/ (the checkout on the VPS),
# db/<table> (row counts of production), store/<bucket>/ (the buckets), tmp/ ($TMPDIR), backup.env,
# container (exists while the drill's container does), pid (the script's), calls.log (one line per
# command, with its arguments), pings (the URLs requested) and output (what the script printed).
#
# After every case: no secret in calls.log (`ps` would show it) or in the output, nothing personal in
# the output (the fakes quote rows, marked PERSON, and file names in their messages, as the real tools
# do), no temporary file and no container left, and no command the fakes do not know, such as one that
# deletes from storage.
#
# Switches, set in front of run_*. Where a switch takes text, it applies to calls or names with it:
#   FAKE_DUMP=fail|short|truncated   pg_dump fails half-way, dumps next to nothing, or loses the end
#                                    of the dump and still exits 0 (a full disk can look like that)
#   FAKE_GROW=1                      a user signs up while pg_dump runs
#   FAKE_PSQL_FAIL=1                 production's Postgres does not answer
#   FAKE_KILL=pg_dump|drill          the script gets SIGTERM during the dump, or the drill's restore
#   FAKE_RCLONE_FAIL=<text>          the rclone calls with that text in their arguments fail
#   FAKE_SHORT_UPLOAD=<text>         a copy to such a name arrives one byte short
#   FAKE_SKIP=<name>                 rclone passes over this file and still exits 0
#   FAKE_GONE=<name>                 the app deletes this file right after it was listed
#   FAKE_LOCKED=1                    another run holds the lock
#   FAKE_CURL_FAIL=1                 the monitoring service does not answer
#   FAKE_RUN_FAIL=1 FAKE_NEVER_READY=1 FAKE_RESTORE_FAIL=1 FAKE_RM_FAIL=1   steps of the drill
#   FAKE_LOST=<table>                the restored database lacks a row of this table
#   FAKE_NO_EXTENSION=<name>         the restored database lacks this extension
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
BACKUP="$ROOT/ops/backup/sparktal-backup.sh"
RESTORE="$ROOT/ops/backup/sparktal-restore.sh"
T=
CASE=
STATUS=0
PASSED=0
LEFT_ON_PURPOSE=
trap '[ -z "$T" ] || rm -rf "${T:?}"' EXIT

write_fakes() {
  cat > "$T/bin/docker" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "docker $*" | tr '\n' ' ' >> "$FAKE_T/calls.log"; echo >> "$FAKE_T/calls.log"
unexpected() { echo "docker $*" >> "$FAKE_T/unexpected"; exit 64; }
# What the script keeps in its temporary folder is production's data.
others=$(find "$FAKE_T/tmp" -mindepth 1 -type d ! -perm 700 -o -mindepth 1 -type f ! -perm 600)
[ -z "$others" ] || echo "readable by others: $others" >> "$FAKE_T/unexpected"

counts() { # <sql> <table with a lost row>: one line per table named in the query
  local table n
  for table in $(grep -oE 'FROM public\.[a-z_]+' <<< "$1" | sed 's/.*\.//'); do
    [ -f "$FAKE_T/db/$table" ] || pg_error psql "relation \"public.$table\" does not exist"
    n=$(cat "$FAKE_T/db/$table")
    [ "$table" != "$2" ] || n=$((n - 1))
    echo "$table $n"
  done
}
whole() { [ "$(tail -n 1)" = END-OF-DUMP ]; }
# <tool> <message>: fails the way Postgres does, quoting the row it stopped at.
pg_error() {
  printf '%s\n' "$1: error: $2" \
    'DETAIL:  Key (email)=(PERSON-mail' 'ERROR:  relation "PERSON-second-line") already exists.' \
    'CONTEXT:  COPY candidates_candidate, line 5: "7	PERSON-name	PERSON-phone"' \
    'HINT:  PERSON-hint' "Command was: INSERT INTO candidates_candidate VALUES ('PERSON-name')" >&2
  exit 1
}
COPY_FAILED='COPY failed for table "candidates_candidate": ERROR:  invalid input syntax for type integer: "PERSON-value table "PERSON_table""'
killed_at() { [ "${FAKE_KILL:-}" != "$1" ] || kill -TERM "$(cat "$FAKE_T/pid")"; }

if [ "$1" = compose ]; then
  [ "$PWD" = "$(cd "$FAKE_T/stack" && pwd)" ] || unexpected "compose in $PWD"
  [ "$2 $3 $4 $5" = "--env-file .env.production -f compose.prod.yaml" ] || unexpected "$@"
  shift 5
  if [ "$1" = -f ]; then [ "$2" = compose.vps.yaml ] || unexpected "$@"; shift 2; fi
  [ "$1 $2" = "exec -T" ] || unexpected "$@"
  shift 2
  readonly=
  if [ "$1" = -e ]; then
    [ "$2" != "PGOPTIONS=-c default_transaction_read_only=on" ] || readonly=1
    shift 2
  fi
  [ "$1" = postgres ] || unexpected "$@"
  case "$2" in
    psql)
      [ -n "$readonly" ] || unexpected "psql on production without read-only: $*"
      [ -z "${FAKE_PSQL_FAIL:-}" ] || pg_error psql "connection to server failed: Connection refused"
      [[ " $* " == *" -U prod_user -d prod_db "* ]] || unexpected "$@"
      sql="${*: -1}"
      if [[ "$sql" == *to_regclass* ]]; then
        for table in $(grep -oE "'[a-z_]+'" <<< "$sql" | tr -d "'"); do
          [ ! -f "$FAKE_T/db/$table" ] || echo "$table"
        done
      else
        counts "$sql" ""
      fi
      ;;
    pg_dump)
      [ "${*:2}" = "pg_dump -U prod_user -d prod_db -Fc --no-owner --no-acl" ] || unexpected "$@"
      [ -z "${FAKE_GROW:-}" ] || echo 6 > "$FAKE_T/db/accounts_user"
      killed_at pg_dump
      echo "pg_dump: warning: PERSON-warning" >&2
      echo PGDMP
      [ "${FAKE_DUMP:-}" = short ] || head -c 30000 /dev/zero | tr '\0' 'x'
      echo
      [ "${FAKE_DUMP:-}" != fail ] || pg_error pg_dump "$COPY_FAILED"
      [ "${FAKE_DUMP:-}" = truncated ] || echo END-OF-DUMP
      ;;
    pg_restore)
      [ "${*:2}" = "pg_restore -f /dev/null" ] || unexpected "pg_restore on production: $*"
      whole || pg_error pg_restore "could not read from input file: end of file"
      ;;
    *) unexpected "$@" ;;
  esac
  exit 0
fi

NAME=sparktal-restore-drill
case "$1" in
  run)
    [ "${*:2}" = "-d --name $NAME --network none --memory 384m -e POSTGRES_PASSWORD=drill postgres:18-trixie@sha256:abc" ] \
      || unexpected "$@"
    [ ! -e "$FAKE_T/container" ] || { echo "Conflict. The container name is already in use" >&2; exit 125; }
    touch "$FAKE_T/container"
    [ -z "${FAKE_RUN_FAIL:-}" ] || exit 125 # created, but it did not start
    ;;
  rm)
    [ "$*" = "rm -f -v $NAME" ] || unexpected "$@"
    [ -z "${FAKE_RM_FAIL:-}" ] || exit 1
    rm -f "${FAKE_T:?}/container"
    ;;
  exec)
    shift
    [ "$1" != -i ] || shift
    { [ "$1" = "$NAME" ] && [ -e "$FAKE_T/container" ]; } || unexpected "exec $*"
    case "${*:2}" in
      "pg_isready -h 127.0.0.1"*) [ -z "${FAKE_NEVER_READY:-}" ] || exit 1 ;;
      "createdb -U postgres drill") ;;
      "pg_restore -U postgres -d drill --no-owner --no-acl --exit-on-error")
        killed_at drill
        { whole && [ -z "${FAKE_RESTORE_FAIL:-}" ]; } || pg_error pg_restore "$COPY_FAILED"
        ;;
      "psql -U postgres -d drill "*pg_extension*)
        printf '%s\n' pg_trgm plpgsql unaccent | grep -vxF "${FAKE_NO_EXTENSION:-none}"
        ;;
      "psql -U postgres -d drill "*) counts "${*: -1}" "${FAKE_LOST:-}" ;;
      *) unexpected "exec $*" ;;
    esac
    ;;
  *) unexpected "$@" ;;
esac
FAKE

  # Buckets are folders. Each key opens one bucket, and the backup's key for production only reads.
  # Like the real one, it exits 0 for a source file that is not there and for an empty listing.
  cat > "$T/bin/rclone" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "rclone $*" >> "$FAKE_T/calls.log"
unexpected() { echo "rclone $*" >> "$FAKE_T/unexpected"; exit 64; }
# What the script keeps in its temporary folder is production's data.
others=$(find "$FAKE_T/tmp" -mindepth 1 -type d ! -perm 700 -o -mindepth 1 -type f ! -perm 600)
[ -z "$others" ] || echo "readable by others: $others" >> "$FAKE_T/unexpected"
call="$*"
verb=$1
shift
files= json= paths=()
while [ $# -gt 0 ]; do
  case "$1" in
    --files-from-raw) files=$2; shift 2 ;;
    --transfers | --s3-upload-concurrency) shift 2 ;;
    --json) json=1; shift ;;
    --ignore-existing | --one-way | --size-only | -R | --files-only) shift ;;
    -*) unexpected "$call" ;;
    *) paths+=("$1"); shift ;;
  esac
done
case "$verb" in
  copy | copyto) [[ "$call" == *" --ignore-existing "* ]] || unexpected "may overwrite: $call" ;;
esac
if [ -n "${FAKE_RCLONE_FAIL:-}" ] && [[ "$call" == *"$FAKE_RCLONE_FAIL"* ]]; then
  printf '2026/12/29 01:02:03 ERROR : %s\n' \
    "2026/10/PERSON-van-a_0123456789abcdef.pdf: Failed to copy: Put \"https://r2.invalid/b/cvs/PERSON-van-a.pdf\": api error AccessDenied: Access Denied" \
    "2026/10/CV PERSON van a.pdf: Failed to copy: connection reset by peer" >&2
  exit 1
fi
echo "2026/12/29 01:02:03 NOTICE: 2026/10/CV PERSON van a.pdf: some notice" >&2

folder() { # <path> <read|write>: the local folder behind a remote path
  local name=${1%%:*} path=${1#*:} id secret endpoint kind
  case "$1" in SRC:* | DST:* | PROD:*) ;; *) echo "$1"; return ;; esac
  eval "id=\${RCLONE_CONFIG_${name}_ACCESS_KEY_ID:-} secret=\${RCLONE_CONFIG_${name}_SECRET_ACCESS_KEY:-}"
  eval "endpoint=\${RCLONE_CONFIG_${name}_ENDPOINT:-}"
  eval "kind=\"\${RCLONE_CONFIG_${name}_TYPE:-} \${RCLONE_CONFIG_${name}_PROVIDER:-} \${RCLONE_CONFIG_${name}_NO_CHECK_BUCKET:-}\""
  [ "$RCLONE_CONFIG $endpoint $kind" = "/dev/null https://r2.invalid s3 Cloudflare true" ] \
    || unexpected "remote $name: $kind"
  case "${path%%/*} $id $secret $2" in
    "b-backups K3YID-backups S3CRET-backups "*) ;;
    "b-prod K3YID-readonly S3CRET-readonly read" | "b-prod K3YID-restore S3CRET-restore "*) ;;
    *) echo "2026/12/29 01:02:03 ERROR : AccessDenied" >&2; return 1 ;;
  esac
  echo "$FAKE_T/store/$path"
}
names() { (cd "$1" 2> /dev/null && find . -type f | sed 's|^\./||' | sort) || true; }
size() { echo $(($(wc -c < "$1"))); }

case "$verb" in
  copyto)
    { from=$(folder "${paths[0]}" read) && to=$(folder "${paths[1]}" write); } || exit 1
    { [ -f "$from" ] && [ ! -e "$to" ]; } || exit 0
    mkdir -p "${to%/*}"
    cp "$from" "$to"
    if [ -n "${FAKE_SHORT_UPLOAD:-}" ] && [[ "$to" == *"$FAKE_SHORT_UPLOAD"* ]]; then
      head -c "$(($(size "$from") - 1))" "$from" > "$to"
    fi
    ;;
  copy)
    { from=$(folder "${paths[0]}" read) && to=$(folder "${paths[1]}" write); } || exit 1
    while IFS= read -r name; do
      { [ -f "$from/$name" ] && [ ! -e "$to/$name" ]; } || continue
      [ "${name##*/}" != "${FAKE_SKIP:-}" ] || continue
      mkdir -p "$(dirname "$to/$name")"
      cp "$from/$name" "$to/$name"
    done < "$files"
    ;;
  check)
    { from=$(folder "${paths[0]}" read) && to=$(folder "${paths[1]}" read); } || exit 1
    while IFS= read -r name; do
      [ -f "$from/$name" ] || continue
      [ "${name##*/}" != "${FAKE_SKIP:-}" ] || continue
      { [ -f "$to/$name" ] && [ "$(size "$from/$name")" = "$(size "$to/$name")" ]; } || exit 1
    done < "$files"
    ;;
  lsl)
    at=$(folder "${paths[0]}" read) || exit 1
    if [ -f "$at" ]; then
      echo "   $(size "$at") 2026-12-29 01:02:03.000000000 ${at##*/}"
    else
      names "$at" | while IFS= read -r name; do
        echo "   $(size "$at/$name") 2026-12-29 01:02:03.000000000 $name"
      done
    fi
    ;;
  lsf)
    at=$(folder "${paths[0]}" read) || exit 1
    names "$at"
    if [ -n "${FAKE_GONE:-}" ] && [ -d "$at" ]; then find "$at" -name "$FAKE_GONE" -delete; fi
    ;;
  size)
    [ -n "$json" ] || unexpected "$call"
    at=$(folder "${paths[0]}" read) || exit 1
    echo "{\"count\":$(($(names "$at" | wc -l))),\"bytes\":$(($(find "$at" -type f -exec cat {} + | wc -c))),\"sizeless\":0}"
    ;;
  *) unexpected "$call" ;;
esac
FAKE

  cat > "$T/bin/curl" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "curl $*" >> "$FAKE_T/calls.log"
[ "$*" = "-fsS -m 10 --retry 3 -o /dev/null -K -" ] || { echo "curl $*" >> "$FAKE_T/unexpected"; exit 64; }
url=$(sed -n 's/^url = "\(.*\)"$/\1/p')
echo "$url" >> "$FAKE_T/pings"
[ -z "${FAKE_CURL_FAIL:-}" ] || { echo "curl: (22) failed for $url" >&2; exit 22; }
FAKE

  cat > "$T/bin/flock" <<'FAKE'
#!/usr/bin/env bash
printf '%s\n' "flock $*" >> "$FAKE_T/calls.log"
[ -z "${FAKE_LOCKED:-}" ]
FAKE

  printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$T/bin/sleep"
  chmod +x "$T"/bin/*
}

# The counted tables; a case below compares them with the script's and with the models.
TABLES="accounts_user candidates_application candidates_candidate chat_channel chat_message
  companies_company companies_companymembership companies_office companies_team django_migrations
  hiring_approvalrequest hiring_candidatenote hiring_feedback hiring_interview hiring_placement
  jobs_job jobs_jobassignment jobs_jobchangerequest jobs_jobcomment recruiters_recruiterprofile"
NEWER_TABLES="hiring_stageaction jobs_jobviewer"

add_file() { # <path under store/> <content>
  mkdir -p "$(dirname "$T/store/$1")"
  printf '%s\n' "$2" > "$T/store/$1"
}

write_world() { # with a CV for each of the five applications
  local table name
  printf '%s\n' "POSTGRES_USER=prod_user" "POSTGRES_DB='prod_db'" "POSTGRES_PASSWORD=S3CRET-pg" \
    > "$T/stack/.env.production"
  printf '%s\n' "services:" "  postgres:" "    image: postgres:18-trixie@sha256:abc" \
    "  redis:" "    image: redis:8" > "$T/stack/compose.prod.yaml"
  for table in $TABLES $NEWER_TABLES; do echo 5 > "$T/db/$table"; done
  mkdir -p "$T/store/b-backups"
  add_file "b-prod/pool-cvs/2026/10/a_0123456789abcdef.pdf" one
  add_file "b-prod/cvs/2026/10/b_0123456789abcdef.pdf" two
  add_file "b-prod/cvs/2026/11/# c .pdf" three
  for name in d e f; do add_file "b-prod/cvs/2026/12/${name}_0123456789abcdef.pdf" "$name"; done
  add_file "b-prod/companies/logos/d.webp" four
  add_file "b-prod/cv-parses/2026/10/e.pdf" transient
  cat > "$T/backup.env" <<ENV
# a comment

BACKUP_S3_ENDPOINT=https://r2.invalid
BACKUP_S3_BUCKET=b-backups
BACKUP_S3_ACCESS_KEY_ID=K3YID-backups
BACKUP_S3_SECRET_ACCESS_KEY="S3CRET-backups"
SOURCE_S3_BUCKET=b-prod
SOURCE_S3_ACCESS_KEY_ID=K3YID-readonly
SOURCE_S3_SECRET_ACCESS_KEY=S3CRET-readonly
BACKUP_STACK_DIR=$T/stack
BACKUP_HEARTBEAT_URL=https://ping.invalid/S3CRET-ok
BACKUP_FAIL_URL=https://ping.invalid/S3CRET-ok/fail
RESTORE_HEARTBEAT_URL=https://ping.invalid/S3CRET-drill
ENV
  chmod 600 "$T/backup.env"
}

# set_env NAME=value: replaces a line of backup.env; NAME alone removes it.
set_env() {
  grep -v "^${1%%=*}=" "$T/backup.env" > "$T/new.env" || true
  case "$1" in *=*) printf '%s\n' "$1" >> "$T/new.env" ;; esac
  cat "$T/new.env" > "$T/backup.env"
}

new_case() {
  finish_case
  CASE=$1
  T=$(mktemp -d)
  mkdir "$T/bin" "$T/stack" "$T/db" "$T/store" "$T/tmp"
  : > "$T/calls.log"
  : > "$T/pings"
  : > "$T/output"
  write_fakes
  write_world
}

finish_case() {
  [ -n "$CASE" ] || return 0
  [ ! -e "$T/unexpected" ] || fail "a command the script must not run: $(cat "$T/unexpected")"
  ! grep -qE 'S3CRET|K3YID' "$T/calls.log" || fail "a secret on a command line"
  ! grep -qE 'S3CRET|K3YID' "$T/output" || fail "a secret in the output"
  ! grep -qE 'PERSON|van.a' "$T/output" || fail "something personal in the output"
  [ -z "$(ls "$T/tmp")" ] || fail "temporary files left: $(ls "$T/tmp")"
  [ ! -e "$T/container" ] || [ -n "$LEFT_ON_PURPOSE" ] || fail "the drill's container is still there"
  LEFT_ON_PURPOSE=
  echo "ok - $CASE"
  PASSED=$((PASSED + 1))
  rm -rf "${T:?}"
  CASE=
  T=
}

run() {
  STATUS=0
  PATH="$T/bin:$PATH" FAKE_T="$T" TMPDIR="$T/tmp" SPARKTAL_BACKUP_ENV="$T/backup.env" \
    SPARKTAL_BACKUP_LOCK="$T/backup.lock" SPARKTAL_RESTORE_LOCK="$T/restore.lock" \
    bash "$@" > "$T/output" 2>&1 < /dev/null &
  echo $! > "$T/pid"
  wait $! || STATUS=$?
}
run_backup() { run "$BACKUP"; }
run_restore() { run "$RESTORE" "$@"; }

fail() {
  {
    echo "FAIL - $CASE: $*"
    echo "--- output (exit $STATUS)"
    cat "$T/output"
    echo "--- calls.log"
    cut -c1-300 "$T/calls.log"
    echo "--- pings"
    cat "$T/pings"
  } >&2
  exit 1
}

expect_exit() { [ "$STATUS" -eq "$1" ] || fail "expected exit $1, got $STATUS"; }
expect_output() { grep -qF -- "$1" "$T/output" || fail "output lacks: $1"; }
expect_no_output() { ! grep -qF -- "$1" "$T/output" || fail "output has: $1"; }
expect_call() { grep -qF -- "$1" "$T/calls.log" || fail "never called: $1"; }
expect_no_call() { ! grep -qF -- "$1" "$T/calls.log" || fail "called: $1"; }
# shellcheck disable=SC2012  # one known file, and only its mode
expect_mode() { [ "$(ls -ld "$2" | cut -c1-10)" = "$1" ] || fail "mode of $2: $(ls -ld "$2")"; }
# expect_pings [url…]: exactly these requests, in this order.
expect_pings() {
  [ "$(cat "$T/pings")" = "$(for url in "$@"; do echo "$url"; done)" ] \
    || fail "expected the requests: ${*:-none}"
}
stored() { (cd "$T/store/$1" 2> /dev/null && find . -type f | sed 's|^\./||' | LC_ALL=C sort) || true; }
expect_stored() { [ -f "$T/store/$1" ] || fail "not in storage: $1"; }
expect_not_stored() { [ ! -e "$T/store/$1" ] || fail "in storage: $1"; }
OK_URL=https://ping.invalid/S3CRET-ok
FAIL_URL=https://ping.invalid/S3CRET-ok/fail
DRILL_URL=https://ping.invalid/S3CRET-drill
# expect_failed <code>: a backup with that exit, the failure reported and never a success.
expect_failed() {
  expect_exit "$1"
  expect_output "FAILED"
  expect_no_output "backup ok"
  expect_pings "$FAIL_URL"
}
# expect_drill_failed <code>: the same for a drill, which has no address for failures.
expect_drill_failed() {
  expect_exit "$1"
  expect_output "FAILED"
  expect_no_output "drill ok"
  expect_pings
}

# ---------------------------------------------------------------- backup

new_case "a backup goes through: dump, counts, monthly copy, files, then one heartbeat"
run_backup
expect_exit 0
expect_pings "$OK_URL"
key=$(stored b-backups | grep '^db/daily/.*\.dump$')
grep -qE '^db/daily/sparktal-[0-9]{8}T[0-9]{6}Z\.dump$' <<< "$key" || fail "key: $key"
grep -qE "backup ok: $key \(300[0-9][0-9] bytes\)" "$T/output" || fail "no closing line"
month=$(date -u +%Y-%m)
cmp "$T/store/b-backups/$key" "$T/store/b-backups/db/monthly/sparktal-$month.dump" \
  || fail "monthly dump differs"
cmp "$T/store/b-backups/${key%.dump}.counts" "$T/store/b-backups/db/monthly/sparktal-$month.counts" \
  || fail "monthly counts differ"
[ "$(cat "$T/store/b-backups/${key%.dump}.counts")" \
  = "$(for t in $TABLES $NEWER_TABLES; do echo "$t 5 5"; done | LC_ALL=C sort)" ] || fail "wrong counts"
[ "$(stored b-backups/objects)" \
  = "$(cd "$T/store/b-prod" && find pool-cvs cvs companies -type f | LC_ALL=C sort)" ] || fail "wrong objects"
[ "$(tail -n 1 "$T/calls.log" | cut -d' ' -f1)" = curl ] || fail "the heartbeat was not the last step"

new_case "a second run in the month adds a daily dump and replaces nothing"
add_file "b-backups/db/monthly/sparktal-$month.dump" "the first dump of the month"
add_file "b-backups/db/monthly/sparktal-$month.counts" "its counts"
add_file "b-backups/objects/cvs/2025/01/deleted-in-prod.pdf" kept
run_backup
expect_exit 0
expect_pings "$OK_URL"
[ "$(cat "$T/store/b-backups/db/monthly/sparktal-$month.dump")" = "the first dump of the month" ] \
  || fail "monthly dump replaced"
[ "$(cat "$T/store/b-backups/db/monthly/sparktal-$month.counts")" = "its counts" ] \
  || fail "monthly counts replaced"
expect_stored b-backups/objects/cvs/2025/01/deleted-in-prod.pdf

new_case "an earlier run stopped before the monthly counts: today's do not stand in for them"
add_file "b-backups/db/monthly/sparktal-$month.dump" "the first dump of the month"
run_backup
expect_exit 0
expect_not_stored "b-backups/db/monthly/sparktal-$month.counts"
expect_output "WARNING db/monthly/sparktal-$month.dump has no counts"

new_case "rows added during the dump show in the counts"
FAKE_GROW=1 run_backup
expect_exit 0
grep -qx "accounts_user 5 6" "$T"/store/b-backups/db/daily/*.counts || fail "counts miss the new user"

new_case "a production from before the newest tables is still backed up"
rm "${T:?}/db/hiring_stageaction" "${T:?}/db/jobs_jobviewer"
run_backup
expect_exit 0
expect_pings "$OK_URL"

new_case "a stack with compose.vps.yaml"
touch "$T/stack/compose.vps.yaml"
run_backup
expect_exit 0
expect_call "-f compose.prod.yaml -f compose.vps.yaml exec -T postgres pg_dump"

for how in fail short truncated; do
  new_case "bad dump ($how): exit 3, nothing uploaded"
  FAKE_DUMP=$how run_backup
  expect_failed 3
  expect_no_call "rclone"
  case "$how" in
    fail) expect_output "pg_dump ended with 1: COPY failed, invalid input syntax; table candidates_candidate" ;;
    truncated) expect_output "pg_restore ended with 1: could not read from input file" ;;
  esac
done

new_case "Postgres does not answer: exit 3"
FAKE_PSQL_FAIL=1 run_backup
expect_failed 3
expect_no_call "pg_dump"

new_case "no users (an empty or wrong database): exit 3"
echo 0 > "$T/db/accounts_user"
run_backup
expect_failed 3
expect_no_call "rclone"

new_case "a counted table is missing: exit 3"
rm "${T:?}/db/jobs_job"
run_backup
expect_failed 3
expect_output "psql ended with 1: does not exist; relation public.jobs_job"
expect_no_call "rclone"

new_case "stopped during the dump (SIGTERM): cleaned up and reported"
FAKE_KILL=pg_dump run_backup
[ "$STATUS" -ne 0 ] || fail "exit 0"
expect_pings "$FAIL_URL"
expect_no_call "rclone"

new_case "the bucket refuses the upload: exit 4"
set_env BACKUP_S3_BUCKET=b-nowhere
run_backup
expect_failed 4

new_case "the dump arrives short: exit 4"
FAKE_SHORT_UPLOAD=db/daily/ run_backup
expect_failed 4
expect_no_call "db/monthly"

new_case "the monthly copy arrives short: exit 4"
FAKE_SHORT_UPLOAD=db/monthly/ run_backup
expect_failed 4

new_case "the monthly folder cannot be read: exit 4"
FAKE_RCLONE_FAIL="DST:b-backups/db/monthly/" run_backup
expect_failed 4

new_case "the file list cannot be read: exit 5, the dump is already safe"
FAKE_RCLONE_FAIL="lsf -R --files-only SRC:b-prod/cvs/" run_backup
expect_failed 5
[ -n "$(stored b-backups/db/daily)" ] || fail "no dump in storage"

new_case "one folder fails to copy: exit 5, the others are still copied"
FAKE_RCLONE_FAIL="1 SRC:b-prod/cvs/" run_backup
expect_failed 5
expect_stored b-backups/objects/pool-cvs/2026/10/a_0123456789abcdef.pdf
expect_stored b-backups/objects/companies/logos/d.webp
expect_output "rclone copy ended with 1: AccessDenied, connection reset; key part 0123456789abcdef"

new_case "rclone check fails: exit 5"
FAKE_RCLONE_FAIL="check --one-way" run_backup
expect_failed 5

new_case "rclone passes over a file and says nothing: exit 5"
FAKE_SKIP="# c .pdf" run_backup
expect_failed 5
expect_output "1 of the listed files did not arrive"

new_case "a file the app deletes while the copy runs is no failure"
FAKE_GONE=b_0123456789abcdef.pdf run_backup
expect_exit 0
expect_pings "$OK_URL"

new_case "no files at all in the source while there are applications: exit 5"
rm -r "${T:?}/store/b-prod"
mkdir "$T/store/b-prod"
run_backup
expect_failed 5

new_case "no CVs of applications, but other files: exit 5"
rm -r "${T:?}/store/b-prod/cvs"
run_backup
expect_failed 5
expect_output "cvs/ has 0 files, but there are 5 applications (BACKUP_KNOWN_MISSING_CVS is 0)"
expect_stored b-backups/objects/pool-cvs/2026/10/a_0123456789abcdef.pdf

new_case "one CV fewer than applications: exit 5"
rm "${T:?}/store/b-prod/cvs/2026/12/d_0123456789abcdef.pdf"
run_backup
expect_failed 5
expect_output "cvs/ has 4 files, but there are 5 applications (BACKUP_KNOWN_MISSING_CVS is 0)"

new_case "as many CVs missing as BACKUP_KNOWN_MISSING_CVS says: a good backup; one more: exit 5"
set_env BACKUP_KNOWN_MISSING_CVS=2
rm "${T:?}/store/b-prod/cvs/2026/12/d_0123456789abcdef.pdf" "${T:?}/store/b-prod/cvs/2026/12/e_0123456789abcdef.pdf"
run_backup
expect_exit 0
expect_pings "$OK_URL"
rm "${T:?}/store/b-prod/cvs/2026/12/f_0123456789abcdef.pdf"
: > "$T/pings"
run_backup
expect_failed 5
expect_output "cvs/ has 2 files, but there are 5 applications (BACKUP_KNOWN_MISSING_CVS is 2)"

new_case "no CVs at all: exit 5, whatever BACKUP_KNOWN_MISSING_CVS says"
rm -r "${T:?}/store/b-prod/cvs"
for number in 5 99; do
  set_env "BACKUP_KNOWN_MISSING_CVS=$number"
  : > "$T/pings"
  run_backup
  expect_failed 5
  expect_output "cvs/ has 0 files, but there are 5 applications (BACKUP_KNOWN_MISSING_CVS is $number)"
done

for value in two -1 1.5 08x; do
  new_case "BACKUP_KNOWN_MISSING_CVS=$value: exit 2"
  set_env "BACKUP_KNOWN_MISSING_CVS=$value"
  run_backup
  expect_failed 2
  expect_output "BACKUP_KNOWN_MISSING_CVS is not a whole number"
done

new_case "BACKUP_KNOWN_MISSING_CVS=08 is eight, and the restore script knows the setting"
set_env BACKUP_KNOWN_MISSING_CVS=08
rm "${T:?}/store/b-prod/cvs/2026/12/d_0123456789abcdef.pdf"
run_backup
expect_exit 0
run_restore list
expect_exit 0

new_case "no applications and no files yet"
echo 0 > "$T/db/candidates_application"
rm -r "${T:?}/store/b-prod"
mkdir "$T/store/b-prod"
run_backup
expect_exit 0
expect_pings "$OK_URL"

for name in BACKUP_S3_ENDPOINT BACKUP_S3_BUCKET BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY \
  SOURCE_S3_BUCKET SOURCE_S3_ACCESS_KEY_ID SOURCE_S3_SECRET_ACCESS_KEY; do
  new_case "$name is missing, then empty: exit 2"
  set_env "$name"
  run_backup
  expect_failed 2
  expect_output "$name"
  expect_no_call docker
  set_env "$name="
  : > "$T/pings"
  run_backup
  expect_failed 2
done

new_case "a half-written config file: exit 2, naming the line and not its text"
printf '%s' 'SOURCE_S3_SECRET_ACCESS_KEY="S3CRET-cut-of' >> "$T/backup.env"
run_backup
expect_failed 2
expect_output "line 14"

new_case "a stray line in the config file is not run: exit 2"
printf '%s\n' "touch $T/ran S3CRET" >> "$T/backup.env"
run_backup
expect_failed 2
[ ! -e "$T/ran" ] || fail "the config file was executed"

new_case "a config file others can read: exit 2"
chmod 644 "$T/backup.env"
run_backup
expect_failed 2

new_case "no config file: exit 2, and no address to report to"
rm "${T:?}/backup.env"
run_backup
expect_exit 2
expect_pings

new_case "source and backup are the same bucket: exit 2"
set_env SOURCE_S3_BUCKET=b-backups
run_backup
expect_failed 2

new_case "BACKUP_MIN_BYTES is not a number: exit 2, instead of a check that never fails"
set_env BACKUP_MIN_BYTES=20kB
run_backup
expect_failed 2

new_case "the stack folder has no .env.production: exit 2"
rm "${T:?}/stack/.env.production"
run_backup
expect_failed 2

new_case "another run holds the lock: exit 6"
FAKE_LOCKED=1 run_backup
expect_failed 6
expect_no_call docker

new_case "the lock file cannot be made: exit 2"
mkdir "$T/backup.lock"
run_backup
expect_failed 2

new_case "no temporary folder can be made: exit 3"
chmod 500 "$T/tmp"
run_backup
chmod 700 "$T/tmp"
expect_failed 3

new_case "no monitoring configured: the backup still runs, and still fails when it should"
set_env BACKUP_HEARTBEAT_URL
set_env BACKUP_FAIL_URL
run_backup
expect_exit 0
expect_output "backup ok"
FAKE_DUMP=fail run_backup
expect_exit 3
expect_pings

new_case "the heartbeat request fails: the backup is good, the log says so without the URL"
FAKE_CURL_FAIL=1 run_backup
expect_exit 0
expect_output "backup ok"
expect_output "WARNING the heartbeat request failed"

new_case "the failure request fails: the exit code stays"
FAKE_CURL_FAIL=1 FAKE_DUMP=fail run_backup
expect_failed 3

new_case "leftovers of a killed run are cleared"
mkdir "$T/tmp/sparktal-backup.AAAAAA"
touch "$T/tmp/sparktal-backup.AAAAAA/dump"
run_backup
expect_exit 0

# ---------------------------------------------------------------- restore

DUMP=db/daily/sparktal-20261228T191700Z.dump
# A backup in storage, and an older one.
with_backup() {
  local table key
  for key in db/daily/sparktal-20261227T191700Z "${DUMP%.dump}"; do
    add_file "b-backups/$key.dump" "PGDMP"
    echo END-OF-DUMP >> "$T/store/b-backups/$key.dump"
    for table in $TABLES; do echo "$table 4 6"; done > "$T/store/b-backups/$key.counts"
  done
}

new_case "drill: the newest dump is restored and compared"
with_backup
run_restore drill
expect_exit 0
expect_pings "$DRILL_URL"
expect_output "drill ok: $DUMP"
grep -qE '^table +restored +production-now$' "$T/output" || fail "no table header"
grep -qE '^accounts_user +5 +5$' "$T/output" || fail "no row for accounts_user"
expect_call "docker rm -f -v sparktal-restore-drill"

new_case "drill of a named dump: no heartbeat, which stands for the monthly drill of the newest"
with_backup
run_restore drill db/daily/sparktal-20261227T191700Z.dump
expect_exit 0
expect_pings
expect_output "drill ok: db/daily/sparktal-20261227T191700Z.dump"

new_case "drill: what a backup wrote can be drilled"
run_backup
expect_exit 0
: > "$T/pings"
run_restore drill
expect_exit 0
expect_pings "$DRILL_URL"

new_case "drill: production is down, which does not matter"
with_backup
FAKE_PSQL_FAIL=1 run_restore drill
expect_exit 0
grep -qE '^accounts_user +5 +-$' "$T/output" || fail "no row for accounts_user"

new_case "drill: leftovers of a killed drill do not stop it"
with_backup
touch "$T/container"
mkdir "$T/tmp/sparktal-drill.AAAAAA"
run_restore drill
expect_exit 0

new_case "drill: a row is missing: exit 7"
with_backup
echo 4 > "$T/db/jobs_job"
FAKE_LOST=jobs_job run_restore drill
expect_drill_failed 7
expect_output "jobs_job"

new_case "drill: more rows than there ever were: exit 7"
with_backup
echo 7 > "$T/db/jobs_job"
run_restore drill
expect_drill_failed 7

new_case "drill: a table that shrank during the dump"
with_backup
for table in $TABLES; do echo "$table 6 4"; done > "$T/store/b-backups/${DUMP%.dump}.counts"
run_restore drill
expect_exit 0

for name in pg_trgm unaccent; do
  new_case "drill: $name is missing: exit 7"
  with_backup
  FAKE_NO_EXTENSION=$name run_restore drill
  expect_drill_failed 7
  expect_output "$name"
done

for step in RUN_FAIL NEVER_READY RESTORE_FAIL; do
  new_case "drill: $step: exit 7"
  with_backup
  export "FAKE_$step=1"
  run_restore drill
  unset "FAKE_$step"
  expect_drill_failed 7
  [ "$step" != RESTORE_FAIL ] \
    || expect_output "pg_restore ended with 1: COPY failed, invalid input syntax; table candidates_candidate"
done

new_case "drill: stopped during the restore (SIGTERM): the container goes"
with_backup
FAKE_KILL=drill run_restore drill
[ "$STATUS" -ne 0 ] || fail "exit 0"
expect_pings

new_case "drill: the container cannot be removed: exit 7"
with_backup
FAKE_RM_FAIL=1 run_restore drill
expect_drill_failed 7
expect_output "docker rm -f -v sparktal-restore-drill"
LEFT_ON_PURPOSE=1

for content in "" "accounts_user 5" "accounts_user 0 0" "jobs_job 4 6" "accounts_user 4 6; DROP"; do
  new_case "drill: unusable counts ('$content'): exit 7"
  with_backup
  printf '%s\n' "$content" > "$T/store/b-backups/${DUMP%.dump}.counts"
  run_restore drill
  expect_drill_failed 7
  expect_no_call "docker run"
done

new_case "drill: no counts next to the dump: exit 4"
with_backup
rm "${T:?}/store/b-backups/${DUMP%.dump}.counts"
run_restore drill
expect_drill_failed 4

new_case "drill: no backup at all: exit 4"
run_restore drill
expect_drill_failed 4

new_case "drill: storage does not answer: exit 4"
with_backup
FAKE_RCLONE_FAIL=lsf run_restore drill
expect_drill_failed 4

new_case "drill: a legacy dump has no counts to compare: exit 2"
run_restore drill db/legacy/old.sql.gz
expect_drill_failed 2

new_case "drill: another drill is running: exit 6, and its container is left alone"
with_backup
touch "$T/container"
FAKE_LOCKED=1 run_restore drill
expect_drill_failed 6
[ -e "$T/container" ] || fail "removed the other drill's container"
LEFT_ON_PURPOSE=1

new_case "drill: no postgres image in compose.prod.yaml: exit 2"
with_backup
echo "services: {}" > "$T/stack/compose.prod.yaml"
run_restore drill
expect_drill_failed 2

new_case "drill: the heartbeat request fails: the drill is still good"
with_backup
FAKE_CURL_FAIL=1 run_restore drill
expect_exit 0
expect_output "WARNING the heartbeat request failed"

new_case "list shows what is in storage"
with_backup
run_restore list
expect_exit 0
expect_output "daily/sparktal-20261228T191700Z.dump"
expect_output "daily/sparktal-20261228T191700Z.counts"
expect_pings

new_case "list with nothing in storage: exit 4"
run_restore list
expect_exit 4

new_case "fetch writes the file"
with_backup
run_restore fetch "$DUMP" "$T/out.dump"
expect_exit 0
cmp "$T/out.dump" "$T/store/b-backups/$DUMP" || fail "content differs"
expect_mode -rw------- "$T/out.dump"

new_case "fetch does not overwrite a file: exit 2"
with_backup
echo mine > "$T/out.dump"
run_restore fetch "$DUMP" "$T/out.dump"
expect_exit 2
[ "$(cat "$T/out.dump")" = mine ] || fail "overwritten"

new_case "fetch of a key that is not there: exit 4, no file"
run_restore fetch "$DUMP" "$T/out.dump"
expect_exit 4
[ ! -e "$T/out.dump" ] || fail "left a file"

new_case "fetch that arrives short: exit 4, no file"
with_backup
FAKE_SHORT_UPLOAD=out.dump run_restore fetch "$DUMP" "$T/out.dump"
expect_exit 4
[ ! -e "$T/out.dump" ] || fail "left a file"

new_case "fetch works with the backup keys alone, on a new server"
with_backup
set_env SOURCE_S3_ACCESS_KEY_ID
set_env SOURCE_S3_SECRET_ACCESS_KEY
set_env SOURCE_S3_BUCKET
rm -r "${T:?}/stack"
run_restore fetch "$DUMP" "$T/out.dump"
expect_exit 0

restore_objects() {
  export RESTORE_S3_ACCESS_KEY_ID=K3YID-restore RESTORE_S3_SECRET_ACCESS_KEY=S3CRET-restore
  run_restore restore-objects "$@"
  unset RESTORE_S3_ACCESS_KEY_ID RESTORE_S3_SECRET_ACCESS_KEY
}

new_case "restore-objects puts back what is missing and changes nothing else"
add_file "b-backups/objects/cvs/2026/10/lost.pdf" lost
add_file "b-backups/objects/cvs/2026/10/b_0123456789abcdef.pdf" two
add_file "b-backups/objects/chat/2026/10/other.pdf" other
restore_objects cvs/
expect_exit 0
expect_stored b-prod/cvs/2026/10/lost.pdf
expect_not_stored b-prod/chat/2026/10/other.pdf

new_case "restore-objects of one month"
add_file "b-backups/objects/cvs/2026/10/lost.pdf" lost
add_file "b-backups/objects/cvs/2026/11/lost.pdf" lost
restore_objects cvs/2026/10
expect_exit 0
expect_stored b-prod/cvs/2026/10/lost.pdf
expect_not_stored b-prod/cvs/2026/11/lost.pdf

new_case "restore-objects without the write key: exit 2"
run_restore restore-objects cvs/
expect_exit 2
expect_output "RESTORE_S3_ACCESS_KEY_ID"

for prefix in "" / ../ cvs/../db other/ cvsx; do
  new_case "restore-objects refuses the prefix '$prefix': exit 2"
  restore_objects "$prefix"
  expect_exit 2
  expect_no_call rclone
done

new_case "restore-objects with nothing under the prefix: exit 4"
restore_objects chat/
expect_exit 4

new_case "restore-objects: a copy that fails: exit 4"
add_file "b-backups/objects/cvs/2026/10/lost.pdf" lost
FAKE_RCLONE_FAIL="check --one-way" restore_objects cvs/
expect_exit 4

new_case "import-legacy copies the old backups"
add_file "b-prod/backups/old-1.sql.gz" 12345
add_file "b-prod/backups/old-2.sql.gz" 123
run_restore import-legacy
expect_exit 0
expect_stored b-backups/db/legacy/old-1.sql.gz
expect_stored b-prod/backups/old-1.sql.gz
expect_output "source: 2 files, 10 bytes"
expect_output "db/legacy/: 2 files, 10 bytes"

new_case "import-legacy with nothing to copy, then with a failing check: exit 4"
run_restore import-legacy
expect_exit 4
add_file "b-prod/backups/old-1.sql.gz" 12345
FAKE_RCLONE_FAIL="check --one-way" run_restore import-legacy
expect_exit 4

for arguments in "list" "fetch $DUMP out" "drill" "restore-objects cvs/" "import-legacy"; do
  new_case "${arguments%% *} clears what killed runs left more than a day ago, and nothing else"
  with_backup
  add_file "b-backups/objects/cvs/2026/10/lost.pdf" lost
  add_file "b-prod/backups/old-1.sql.gz" 12345
  mkdir -m 700 "$T/tmp/sparktal-restore.OLDone" "$T/tmp/sparktal-drill.OLDone" "$T/tmp/sparktal-restore.NEWone" \
    "$T/tmp/sparktal-restore.OLD" "$T/tmp/other.OLDone" "$T/tmp/other.OLDone/sparktal-restore.OLDone"
  for name in sparktal-restore.OLDone sparktal-drill.OLDone sparktal-restore.OLD \
    other.OLDone/sparktal-restore.OLDone other.OLDone; do
    [ "$name" = other.OLDone ] || (umask 077; echo PERSON > "$T/tmp/$name/list")
    touch -t 202601010000 "$T/tmp/$name"
  done
  (umask 077; echo mine > "$T/tmp/sparktal-restore.FILEaa")
  touch -t 202601010000 "$T/tmp/sparktal-restore.FILEaa"
  ln -s "$T/tmp/other.OLDone" "$T/tmp/sparktal-restore.LINKaa"
  touch -h -t 202601010000 "$T/tmp/sparktal-restore.LINKaa"
  if [ "${arguments%% *}" = fetch ]; then
    run_restore fetch "$DUMP" "$T/out"
  elif [ "${arguments%% *}" = restore-objects ]; then
    restore_objects cvs/
  else
    run_restore "$arguments"
  fi
  expect_exit 0
  [ "$(cd "$T/tmp" && find . -mindepth 1 | LC_ALL=C sort | tr '\n' ' ')" = "./other.OLDone \
./other.OLDone/sparktal-restore.OLDone ./other.OLDone/sparktal-restore.OLDone/list ./sparktal-restore.FILEaa \
./sparktal-restore.LINKaa ./sparktal-restore.NEWone ./sparktal-restore.OLD ./sparktal-restore.OLD/list " ] \
    || fail "in the temporary folder: $(ls "$T/tmp")"
  rm -r "${T:?}/tmp"
  mkdir "$T/tmp"
done

for arguments in "" "nonsense" "fetch only-a-key" "drill a b"; do
  new_case "usage: '$arguments': exit 2"
  # shellcheck disable=SC2086  # split into arguments
  run_restore $arguments
  expect_exit 2
  expect_output "usage:"
  expect_no_call rclone
done

# ---------------------------------------------------------------- the files themselves

new_case "backup.env.example: every line is valid and the required values are left blank"
cat "$ROOT/ops/backup/backup.env.example" > "$T/backup.env"
run_backup
expect_exit 2
expect_no_output "line "
for name in BACKUP_S3_ENDPOINT BACKUP_S3_ACCESS_KEY_ID BACKUP_S3_SECRET_ACCESS_KEY \
  SOURCE_S3_ACCESS_KEY_ID SOURCE_S3_SECRET_ACCESS_KEY; do
  expect_output "$name"
done

# block <file> <name>: the lines between its markers.
block() { sed -n "/^# --- $2 (start)/,/^# --- $2 (end)/p" "$1"; }
new_case "both scripts have the same shared parts"
for part in "shared" "database and storage"; do
  [ -n "$(block "$BACKUP" "$part")" ] || fail "no part $part"
  [ "$(block "$BACKUP" "$part")" = "$(block "$RESTORE" "$part")" ] || fail "the part $part differs"
done

new_case "every folder the models upload to is copied, or known to be transient"
prefixes=$(sed -n 's/^PREFIXES="\(.*\)"$/\1/p' "$BACKUP")
folders=$(grep -rhoE --include='models.py' "upload_to=[^,)]*" "$ROOT/apps" | sort -u)
[ -n "$folders" ] || fail "no upload_to found"
while IFS= read -r folder; do
  folder=${folder#upload_to=}
  folder=${folder//\"/}
  case " $prefixes cv-parses/ jd-parses/ cv-exports/ " in
    *" ${folder%%/*}/ "*) ;;
    *) fail "not in PREFIXES: $folder" ;;
  esac
done <<< "$folders"
# The backup expects a file in cvs/ for each application.
application=$(awk '/^class / {on = /^class Application\(/} on' "$ROOT/apps/candidates/models.py")
grep -qxF '    cv_file = models.FileField(upload_to="cvs/%Y/%m/")' <<< "$application" \
  || fail "an application's CV is optional now, or elsewhere"

new_case "every counted table belongs to a model"
listed=$(awk '/^(NEWER_)?TABLES="/ {on = 1} on {print} /"$/ {on = 0}' "$BACKUP" | sed 's/^[A-Z_]*=//' | tr -d '"')
words() { tr -s ' \n' '\n' <<< "$1" | sed '/^$/d' | sort; }
[ "$(words "$listed")" = "$(words "$TABLES $NEWER_TABLES")" ] || fail "this file lists other tables"
for table in $listed; do
  [ "$table" != django_migrations ] || continue
  grep -qiE "^class ${table#*_}\(" "$ROOT/apps/${table%%_*}/models.py" || fail "no model for $table"
done

new_case "the scripts and cron files in ops/manifest"
while IFS='|' read -r id repo vps mode _ kind extra; do
  case "$kind" in shell | cron) ;; *) continue ;; esac
  [ -f "$ROOT/$repo" ] || fail "$id: no file $repo"
  { [ -z "$extra" ] && [[ "$vps" == /* ]]; } || fail "$id: bad line"
  if [ "$kind" = shell ]; then
    [ "$mode" = 0755 ] || fail "$id: mode $mode"
    bash -n "$ROOT/$repo" || fail "$id: syntax"
  else
    [ "$mode" = 0644 ] || fail "$id: mode $mode"
    [ -z "$(tail -c 1 "$ROOT/$repo")" ] || fail "$id: no newline at the end"
    grep -q '^PATH=.*/usr/local/bin.*/usr/bin' "$ROOT/$repo" || fail "$id: no PATH"
    line=$(grep -E '^[0-9*]' "$ROOT/$repo")
    case "$line" in
      *" root umask 077; "*) ;;
      *"/var/log/sparktal-"*) fail "$id: everybody could read its log" ;;
    esac
  fi
done < "$ROOT/ops/manifest"
for line in "backup-script|ops/backup/sparktal-backup.sh|/usr/local/bin/sparktal-backup.sh|" \
  "restore-script|ops/backup/sparktal-restore.sh|/usr/local/bin/sparktal-restore.sh|" \
  "cron-backup|ops/cron/sparktal-backup|/etc/cron.d/sparktal-backup|" \
  "cron-restore|ops/cron/sparktal-restore-drill|/etc/cron.d/sparktal-restore-drill|"; do
  grep -qF "$line" "$ROOT/ops/manifest" || fail "not in the manifest: $line"
done

# run_cron <cron file> <script> <log>: its command as cron runs it, with sh, the script replaced by a
# stand-in and the log by one in $T.
run_cron() {
  local command
  printf '%s\n' '#!/bin/sh' 'echo "ran $*"' > "$T/bin/job"
  chmod +x "$T/bin/job"
  command=$(grep -E '^[0-9]' "$ROOT/ops/cron/$1" | sed -E 's/^([^ ]+ ){6}//' \
    | sed -e "s#/usr/local/bin/$2#$T/bin/job#" -e "s#/var/log/$3#$T/$3#g")
  case "$command" in *%* | */var/log/* | */usr/local/*) fail "$1: $command" ;; esac
  (umask 022; sh -c "$command") > "$T/output" 2>&1 < /dev/null || fail "$1: the command failed"
  [ ! -s "$T/output" ] || fail "$1: cron would mail this output"
  expect_mode -rw------- "$T/$3"
}
new_case "cron: only root can read the logs, also one that the old weekly job made"
run_cron sparktal-backup sparktal-backup.sh sparktal-backup.log
[ "$(cat "$T/sparktal-backup.log")" = "ran " ] || fail "log: $(cat "$T/sparktal-backup.log")"
chmod 644 "$T/sparktal-backup.log"
run_cron sparktal-backup sparktal-backup.sh sparktal-backup.log
run_cron sparktal-restore-drill sparktal-restore.sh sparktal-restore.log
[ "$(cat "$T/sparktal-restore.log")" = "ran drill" ] || fail "log: $(cat "$T/sparktal-restore.log")"

finish_case
echo "$PASSED cases passed"
