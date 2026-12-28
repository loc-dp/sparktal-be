#!/usr/bin/env bash
# Replace the STAGING database with a scrubbed copy of production, on the VPS. Production is only
# read (pg_dump). Staging's API and workers are stopped while the copy is restored, then the
# migrations of the code staging runs are applied, `manage.py scrub_staging` rewrites every
# personal field, and only then do the services start again: staging never serves raw prod data.
# A failure between the restore and the end of the scrub drops staging's database and recreates
# it empty.
#
#   scripts/staging-copy-prod-db.sh      (test: bash scripts/tests/test_staging_copy.sh)
#
# Guards (checked before anything is dumped): staging's env must set STAGING_SCRUB_ALLOWED=true,
# EMAIL_BACKEND=apps.core.mail.AllowListEmailBackend, STAGING_KEEP_EMAILS, STAGING_STAFF_PASSWORD,
# its own bucket and its own R2 key; production's env must not set STAGING_SCRUB_ALLOWED.
#
# Login sessions are deleted from the copy. Files: only company logos and banners are copied from
# production's bucket into staging's (CVs, chat files and exports are personal; the scrub points
# them at one placeholder PDF). The copy runs in a production container, reading with production's
# key and writing with staging's, so staging's env never holds a key that can read production.
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"

# The script reaches bash on its stdin, so every `docker compose exec` below reads /dev/null or
# a file: an exec left on stdin would swallow the rest of the script.
ssh -i "$KEY" -o BatchMode=yes "$HOST" bash -s <<'REMOTE'
set -euo pipefail
PROD="${STAGING_COPY_PROD_DIR:-/srv/sparktal/sparktal-be}"
STG="${STAGING_COPY_STG_DIR:-/srv/sparktal-stg/sparktal-be}"
# Prefixes copied from production's bucket: company images only (see the models' upload_to).
COPY_PREFIXES="companies/logos/ companies/banners/"

getv() { grep -m1 "^$2=" "$1/.env.production" | cut -d= -f2- || true; }
die() { echo "copy: $*" >&2; exit 1; }

[ "$(getv "$STG" STACK_NAME)" = sparktal-stg ] || die "staging env must set STACK_NAME=sparktal-stg"
[ "$(getv "$STG" STAGING_SCRUB_ALLOWED)" = true ] || die "staging env must set STAGING_SCRUB_ALLOWED=true"
[ "$(getv "$STG" EMAIL_BACKEND)" = apps.core.mail.AllowListEmailBackend ] \
  || die "staging env must set EMAIL_BACKEND=apps.core.mail.AllowListEmailBackend"
[ -n "$(getv "$STG" STAGING_KEEP_EMAILS)" ] || die "staging env must set STAGING_KEEP_EMAILS"
[ -n "$(getv "$STG" STAGING_STAFF_PASSWORD)" ] || die "staging env must set STAGING_STAFF_PASSWORD"
[ -z "$(getv "$PROD" STAGING_SCRUB_ALLOWED)" ] || die "production env must not set STAGING_SCRUB_ALLOWED"
SRC_BUCKET=$(getv "$PROD" AWS_STORAGE_BUCKET_NAME); DST_BUCKET=$(getv "$STG" AWS_STORAGE_BUCKET_NAME)
[ -n "$DST_BUCKET" ] && [ "$DST_BUCKET" != "$SRC_BUCKET" ] \
  || die "staging must use its own bucket (AWS_STORAGE_BUCKET_NAME), not $SRC_BUCKET"
[ "$(getv "$STG" AWS_ACCESS_KEY_ID)" != "$(getv "$PROD" AWS_ACCESS_KEY_ID)" ] \
  || die "staging must use its own R2 key, not production's"

prod() { (cd "$PROD" && docker compose --env-file .env.production -f compose.prod.yaml "$@"); }
stg() {
  local files=(-f compose.prod.yaml)
  [ -f "$STG/compose.vps.yaml" ] && files+=(-f compose.vps.yaml)
  (cd "$STG" && docker compose --env-file .env.production "${files[@]}" "$@")
}

U=$(getv "$STG" POSTGRES_USER); D=$(getv "$STG" POSTGRES_DB)
DUMP=$(mktemp /tmp/sparktal-prod-copy.XXXXXX)

RAW=0 # 1 while staging's database may hold unscrubbed production rows
recreate_db() {
  stg exec -T postgres psql -U "$U" -d postgres -q -v ON_ERROR_STOP=1 \
    -c "DROP DATABASE IF EXISTS \"$D\" WITH (FORCE)" -c "CREATE DATABASE \"$D\"" < /dev/null
}
cleanup() {
  local status=$?
  set +e
  if [ "$RAW" = 1 ]; then
    if recreate_db > /dev/null 2>&1; then
      echo "copy: failed before the scrub finished; staging's database is now empty" >&2
    else
      echo "copy: COULD NOT DROP $D on staging: it holds unscrubbed production data, drop it before anything starts there" >&2
    fi
  fi
  rm -f "$DUMP"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
trap '' PIPE # a dropped SSH session must still reach cleanup

echo "copy: dumping production"
prod exec -T postgres pg_dump -U "$(getv "$PROD" POSTGRES_USER)" -d "$(getv "$PROD" POSTGRES_DB)" \
  --no-owner --no-acl < /dev/null > "$DUMP"
[ -s "$DUMP" ] || die "empty dump"

echo "copy: restoring into staging"
stg stop api worker worker-io
stg up -d postgres redis
for _ in $(seq 1 30); do stg exec -T postgres pg_isready -U "$U" -q < /dev/null && break; sleep 2; done
recreate_db
RAW=1
stg exec -T postgres psql -U "$U" -d "$D" -q -v ON_ERROR_STOP=1 < "$DUMP" > /dev/null
stg exec -T postgres psql -U "$U" -d "$D" -q -c "DELETE FROM django_session" < /dev/null
stg exec -T redis redis-cli FLUSHALL < /dev/null > /dev/null

echo "copy: migrating and scrubbing"
stg run --rm --no-deps -T migrate < /dev/null
stg run --rm --no-deps -T api python manage.py scrub_staging < /dev/null
RAW=0

echo "copy: copying company images $SRC_BUCKET -> $DST_BUCKET"
# Staging's key and bucket travel as environment variables named on the command line without
# their values (`-e NAME` reads this shell's value), so no secret appears in the process list.
STG_KEY_ID=$(getv "$STG" AWS_ACCESS_KEY_ID) STG_SECRET=$(getv "$STG" AWS_SECRET_ACCESS_KEY) \
STG_ENDPOINT=$(getv "$STG" AWS_S3_ENDPOINT_URL) STG_BUCKET="$DST_BUCKET" PREFIXES="$COPY_PREFIXES" \
  prod run --rm --no-deps -T -e STG_KEY_ID -e STG_SECRET -e STG_ENDPOINT -e STG_BUCKET -e PREFIXES \
  api python -c '
import os, boto3
src = boto3.client("s3", endpoint_url=os.environ["AWS_S3_ENDPOINT_URL"], region_name="auto",
                   aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
                   aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"])
dst = boto3.client("s3", endpoint_url=os.environ["STG_ENDPOINT"], region_name="auto",
                   aws_access_key_id=os.environ["STG_KEY_ID"],
                   aws_secret_access_key=os.environ["STG_SECRET"])
bucket, n = os.environ["AWS_STORAGE_BUCKET_NAME"], 0
for prefix in os.environ["PREFIXES"].split():
    for page in src.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            body = src.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
            dst.put_object(Bucket=os.environ["STG_BUCKET"], Key=obj["Key"], Body=body)
            n += 1
print(f"copy: {n} files")
' < /dev/null

echo "copy: starting staging"
stg up -d --no-build --force-recreate api worker worker-io
echo "copy: done ($(du -h "$DUMP" | cut -f1) dump)"
REMOTE
