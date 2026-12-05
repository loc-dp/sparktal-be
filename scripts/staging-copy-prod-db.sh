#!/usr/bin/env bash
# Replace the STAGING database with a copy of production, on the VPS. Production is only read
# (pg_dump). Staging's API, worker and beat are stopped while the copy is restored, then the
# migrations of the code staging runs are applied and the services start again.
#
#   scripts/staging-copy-prod-db.sh
#
# Login sessions are deleted from the copy: a production session cookie must not open staging.
# Uploaded files (CVs, logos, chat files) are copied from production's bucket into staging's own,
# so the copied rows find their files; `backups/` is skipped. Staging's R2 key must be able to
# read production's bucket (today both stacks use the same key). Nothing is deleted from either.
set -euo pipefail

HOST="${DEPLOY_HOST:-root@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"

# The script reaches bash on its stdin, so every `docker compose exec` below reads /dev/null or
# a file: an exec left on stdin would swallow the rest of the script.
ssh -i "$KEY" -o BatchMode=yes "$HOST" bash -s <<'REMOTE'
set -euo pipefail
PROD=/srv/sparktal/sparktal-be
STG=/srv/sparktal-stg/sparktal-be
getv() { grep -m1 "^$2=" "$1/.env.production" | cut -d= -f2-; }
[ "$(getv "$STG" STACK_NAME)" = sparktal-stg ] || { echo "staging env must set STACK_NAME=sparktal-stg" >&2; exit 1; }
SRC_BUCKET=$(getv "$PROD" AWS_STORAGE_BUCKET_NAME); DST_BUCKET=$(getv "$STG" AWS_STORAGE_BUCKET_NAME)
[ -n "$DST_BUCKET" ] && [ "$DST_BUCKET" != "$SRC_BUCKET" ] \
  || { echo "staging must use its own bucket (AWS_STORAGE_BUCKET_NAME), not $SRC_BUCKET" >&2; exit 1; }

prod() { (cd "$PROD" && docker compose --env-file .env.production -f compose.prod.yaml "$@"); }
stg() {
  local files=(-f compose.prod.yaml)
  [ -f "$STG/compose.vps.yaml" ] && files+=(-f compose.vps.yaml)
  (cd "$STG" && docker compose --env-file .env.production "${files[@]}" "$@")
}

DUMP=$(mktemp /tmp/sparktal-prod-copy.XXXXXX)
trap 'rm -f "$DUMP"' EXIT
echo "copy: dumping production"
prod exec -T postgres pg_dump -U "$(getv "$PROD" POSTGRES_USER)" -d "$(getv "$PROD" POSTGRES_DB)" \
  --no-owner --no-acl < /dev/null > "$DUMP"
[ -s "$DUMP" ] || { echo "empty dump" >&2; exit 1; }

U=$(getv "$STG" POSTGRES_USER); D=$(getv "$STG" POSTGRES_DB)
echo "copy: restoring into staging"
stg stop api worker beat
stg up -d postgres redis
for _ in $(seq 1 30); do stg exec -T postgres pg_isready -U "$U" -q < /dev/null && break; sleep 2; done
stg exec -T postgres psql -U "$U" -d postgres -q -v ON_ERROR_STOP=1 \
  -c "DROP DATABASE IF EXISTS \"$D\" WITH (FORCE)" -c "CREATE DATABASE \"$D\"" < /dev/null
stg exec -T postgres psql -U "$U" -d "$D" -q -v ON_ERROR_STOP=1 < "$DUMP" > /dev/null
stg exec -T postgres psql -U "$U" -d "$D" -q -c "DELETE FROM django_session" < /dev/null
stg exec -T redis redis-cli FLUSHALL < /dev/null > /dev/null

echo "copy: copying files $SRC_BUCKET -> $DST_BUCKET"
stg run --rm --no-deps -T -e SRC_BUCKET="$SRC_BUCKET" api python -c '
import os, boto3
s3 = boto3.client("s3", endpoint_url=os.environ["AWS_S3_ENDPOINT_URL"], region_name="auto",
                  aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
                  aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"])
src, dst, n = os.environ["SRC_BUCKET"], os.environ["AWS_STORAGE_BUCKET_NAME"], 0
for page in s3.get_paginator("list_objects_v2").paginate(Bucket=src):
    for obj in page.get("Contents", []):
        if not obj["Key"].startswith("backups/"):
            s3.copy_object(Bucket=dst, Key=obj["Key"], CopySource={"Bucket": src, "Key": obj["Key"]})
            n += 1
print(f"copy: {n} files")
' < /dev/null

echo "copy: migrating and starting staging"
stg up -d --no-build --force-recreate migrate api worker beat
echo "copy: done ($(du -h "$DUMP" | cut -f1) dump)"
REMOTE
