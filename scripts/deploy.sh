#!/usr/bin/env bash
# Deploy the API and the two workers to the VPS: build the image here on the Mac, ship it over SSH,
# check it there (and dump the database when migrations are pending), then swap the containers
# (the one-shot migrate service runs first). The 4GB VPS never builds.
#
#   scripts/deploy.sh             deploy HEAD (it must already be on origin/main)
#   scripts/deploy.sh <commit>    deploy that commit
#   scripts/deploy.sh rollback    put back the image that ran before the last deploy, and its
#                                 compose files; migrations stay applied
#
# <commit> may be from before the queue split (no worker-io in its compose.prod.yaml). The swap then
# removes worker-io, with the beat inside it, and starts `beat` again. Migrations stay applied.
#
# A failed swap rolls back by itself, unless the API was not running when the deploy began: the owner
# stops it before a release whose schema the old code cannot run on, and an earlier attempt may have
# applied that schema already.
#
# Before it builds, scripts/predeploy-check.sh runs what CI runs on that commit; a fault stops the
# deploy. A commit older than the running release and a rollback are not checked: going back must
# work at once. DEPLOY_SKIP_CHECKS=1 skips the checks in an emergency. On the self-hosted runner
# nothing is checked either (the script says why).
#
# .github/workflows/deploy-vps.yml runs this same script on a self-hosted runner on the Mac:
# after CI on main only when the repository variable AUTO_DEPLOY is 'true', or from "Run
# workflow". DEPLOY_HOST and DEPLOY_SSH_KEY point it at another box. It stops when the VPS has
# less than 3 GB free; MIN_FREE_KB overrides that, for tests and emergencies.
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"
DIR="${DEPLOY_DIR:-/srv/sparktal/sparktal-be}"
IMAGE=sparktal-be:prod
PREVIOUS=sparktal-be:previous
# The image of a failed deploy whose migrations may be applied: only it can reverse them.
FAILED=sparktal-be:failed

die() { echo "deploy: $*" >&2; exit 1; }
# A connection that stays silent for a minute counts as dropped; ssh then exits 255. CONNECT_TIMEOUT
# is the number of seconds to wait for a new one; without it the system decides.
CONNECT_TIMEOUT=
vps() {
  ssh -i "$KEY" -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
    ${CONNECT_TIMEOUT:+-o "ConnectTimeout=$CONNECT_TIMEOUT"} "$HOST" "$@"
}

# check_disk: stop, with nothing on the VPS changed yet, unless it has room for one more image next
# to the ones it keeps.
check_disk() {
  local free
  free=$(vps df -Pk / | awk 'NR == 2 {print $4}') || free=
  case "$free" in
    "" | *[!0-9]*) die "could not read the free disk space on the VPS (df -Pk /)" ;;
  esac
  [ "$free" -ge "${MIN_FREE_KB:-3145728}" ] \
    || die "only $((free / 1024)) MB free on the VPS; run: docker image prune -f && docker builder prune -af (never --volumes)"
}

# --- Cloudflare IP refresher check (start) ---
# The origin only accepts Cloudflare addresses; a weekly cron job refreshes that list and logs to
# CF_LOG. Nothing alerts when it fails, so every deploy looks at the log and says so. This only
# prints: a missing log, a failed SSH or a stale refresher never stops the deploy.
CF_LOG="${CF_LOG:-/var/log/update-cloudflare-ips.log}"
# Runs on the VPS as the deploy user with the log path as $1; prints one reason per problem.
# shellcheck disable=SC2016  # runs on the VPS: nothing here may expand on this machine
REFRESHER_CHECK='f=$1
if [ ! -e "$f" ]; then echo "log $f does not exist yet"; exit 0; fi
if [ ! -r "$f" ]; then echo "log $f is not readable by $(id -un)"; exit 0; fi
last=$(tail -n 1 "$f")
# update-cloudflare-ips.sh exits 0 only after a dated "unchanged (" or "updated (" line.
if ! printf "%s\n" "$last" | grep -qE "^[0-9T:+-]+ (unchanged|updated) \("; then
  echo "the last log line is not a success line: $last"
fi
if [ -n "$(find "$f" -mtime +8)" ]; then echo "log not updated for more than 8 days"; fi'
cloudflare_refresher_warning() {
  local out
  out=$(vps bash -s -- "$CF_LOG" <<< "$REFRESHER_CHECK" 2> /dev/null) \
    || out="could not read the refresher log over SSH"
  [ -z "$out" ] || echo "deploy: WARNING Cloudflare IP refresher: $out"
  return 0
}
# --- Cloudflare IP refresher check (end) ---

# What every remote script can call. The VPS adds compose.vps.yaml (not committed) on top of
# compose.prod.yaml when it exists.
#
# release_image prints the image of the current API container, even a stopped one; nothing when there
# is none. A container that never started (status created) is what a failed swap leaves behind, and a
# one-off is a leftover `compose run`: neither shows that its image works.
#
# mark_deploying writes the file that keeps the watchdog (sparktal-be/ops/monitor) away from the
# containers of this folder for 30 minutes, or starts these anew. It never fails: the deploy matters
# more than an alarm.
# shellcheck disable=SC2016  # expands on the VPS
REMOTE_FUNCTIONS='compose() {
  local files=(-f compose.prod.yaml)
  [ -f compose.vps.yaml ] && files+=(-f compose.vps.yaml)
  docker compose --env-file .env.production "${files[@]}" "$@"
}
release_image() {
  local ids id state
  ids=$(compose ps -a -q api) || return 1
  for id in $ids; do
    state=$(docker inspect -f "{{.State.Status}} {{index .Config.Labels \"com.docker.compose.oneoff\"}}" "$id") \
      || return 1
    case "$state" in
      "created "* | *" True") continue ;;
    esac
    docker inspect -f "{{.Image}}" "$id"
    return
  done
}
mark_deploying() {
  touch .git/sparktal-deploying 2> /dev/null \
    || echo "deploy: WARNING cannot write $PWD/.git/sparktal-deploying: the watchdog may report this deploy as a problem" >&2
}'

# Runs the script on stdin on the VPS, in $DIR; its $2, $3… are the arguments given here. The script
# becomes a function fed /dev/null: bash reads it from stdin, where a `compose run` or `exec` would
# otherwise swallow the lines that are still to run, and the deploy would stop halfway with exit 0.
# It never exits 255 itself, so that status always means that ssh got no answer.
remote() {
  local body
  body=$(cat)
  vps bash -s -- "$DIR" "$@" <<< "set -euo pipefail
trap '[ \$? -ne 255 ] || exit 1' EXIT
cd \"\$1\"
$REMOTE_FUNCTIONS
main() {
$body
}
main \"\$@\" < /dev/null"
}

# keep_previous <tag>: tag the image of the current release, so `rollback` can bring it back. Without
# one the tag stays on the image it is on.
keep_previous() {
  remote "$1" <<'REMOTE'
image=$(release_image)
[ -z "$image" ] || docker tag "$image" "$2"
REMOTE
}

# older_than_live: whether the release that runs now already contains the commit to deploy ($sha),
# and is another one. As for a rollback, the revision label of the image says which commit runs: the
# checkout can be ahead of it, and only stands in for a missing label. When the VPS does not say, the
# answer is no, and the commit is checked like any other.
older_than_live() {
  local live
  live=$(remote 2> /dev/null <<'REMOTE'
image=$(release_image)
rev=
[ -z "$image" ] \
  || rev=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
[ -n "$rev" ] || rev=$(git rev-parse HEAD)
echo "$rev"
REMOTE
  ) || return 1
  [ "$live" != "$sha" ] && git merge-base --is-ancestor "$sha" "$live" 2> /dev/null
}

# How this script ends once the deploy is marked: "ok" is set only where it is meant to succeed, since
# bash 3.2 (macOS) ends with status 0 after an unset variable when there is a trap.
RESULT=
unmark_deploy() {
  local status=$?
  # The last message is out by now: without a network this must not hang for minutes.
  CONNECT_TIMEOUT=10
  vps "rm -f $DIR/.git/sparktal-deploying" > /dev/null 2>&1 || true
  [ "$RESULT" = ok ] || [ "$status" -ne 0 ] || exit 1
}

# mark_deploy: tell the watchdog on the VPS that a deploy is under way, before anything there changes;
# swap() does it again. From here on every way out of this script removes the mark: the trap covers
# `die`, a failed command and a signal. After a dropped connection that is one more try. When it
# fails too, the mark stays, and the watchdog ignores it once it is 30 minutes old: so it is not worth
# a word, and it must change neither the message above it nor the exit code.
mark_deploy() {
  trap unmark_deploy EXIT
  remote <<< mark_deploying || echo "deploy: WARNING could not mark the deploy on the VPS" >&2
}

# Prints "running" or "stopped": whether the API container runs now.
api_state() {
  remote <<'REMOTE'
id=$(compose ps -q api)
if [ -n "$id" ]; then echo running; else echo stopped; fi
REMOTE
}

# checkout_release <commit>: put the VPS checkout on that commit, forwards or back.
# compose.prod.yaml is read from there, so it has to move together with the image. It fetches unless
# both commits are on the origin/main known there: moving to one that is not (it can be there through
# another branch) would make the way back look like local commits.
checkout_release() {
  remote "$1" <<'REMOTE'
on_main() { git merge-base --is-ancestor "$1" origin/main 2> /dev/null; }
if ! on_main "$2" || ! on_main HEAD; then git fetch -q origin main; fi
if ! on_main HEAD; then
  echo "deploy: the VPS checkout has local commits" >&2
  exit 1
fi
git reset -q --keep "$2"
REMOTE
}

# compose.vps.yaml lives only on the VPS and wins over compose.prod.yaml: a `command:` left in it
# for worker drops -Q, so the new queues would have no consumer, one for worker-io drops beat or the
# restart guard, and a block for a service the release does not have (`beat`, or worker-io before
# the split) stops compose from reading the project. A release that has worker-io ($split) must have
# both commands, and is refused with any worker-io block in the override: going back to a release
# from before the split would then fail. Not part of swap(), where it would also stop the automatic
# rollback. Exit status: 3 for such a command, 4 for such a block, 255 when ssh got no answer,
# anything else when compose could not read the project.
check_split_workers() {
  remote "$split" <<'REMOTE'
config=$(compose config) || exit 2
[ "$2" = yes ] || exit 0
if [ -f compose.vps.yaml ] \
  && grep -qE '^([^#]*[^[:alnum:]_#-])?worker-io[^[:alnum:]_:-]*:([[:space:]]|$)' compose.vps.yaml; then
  exit 4
fi
# Compose may fold a long command over several lines.
config=$(tr -s '[:space:]' ' ' <<< "$config")
grep -q 'default,llm' <<< "$config" || exit 3
grep -q -e "exec celery -A config worker -l info -Q io -P threads --concurrency=[0-9]* -B " <<< "$config" || exit 3
REMOTE
}

# Prints the commit $PREVIOUS was built from, its revision label. Prints nothing when there is no
# such image, it has no label, or the label is not a commit of this repository. Fails when Docker
# cannot answer: `image ls`, unlike `image inspect`, tells that apart from a missing image.
previous_commit() {
  remote "$PREVIOUS" <<'REMOTE'
id=$(docker image ls -q "$2")
[ -n "$id" ] || exit 0
rev=$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$2")
[ -n "$rev" ] || exit 0
git cat-file -e "$rev^{commit}" 2> /dev/null || git fetch -q origin main
if git cat-file -e "$rev^{commit}" 2> /dev/null; then echo "$rev"; fi
REMOTE
}

# preflight <sha7>: with the new image loaded and nothing swapped yet, prove that it starts with
# the settings on the VPS, and dump the database when it brings migrations. Prints what it did.
preflight() {
  remote "$1" <<'REMOTE'
compose up -d --no-recreate --wait postgres
plan=$(compose run --rm --no-deps -T migrate python manage.py showmigrations --plan)
if ! grep -q '^\[ \]' <<< "$plan"; then
  echo "deploy: no pending migrations"
  exit 0
fi

umask 077
mkdir -p "$HOME/backups"
dump="$HOME/backups/pre-deploy-$2-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
# grep -c, not -q: -q stops reading early, and pipefail would report gzip's SIGPIPE.
if ! compose exec -T postgres \
    sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-acl' | gzip > "$dump" \
  || ! gzip -dc "$dump" | grep -c 'PostgreSQL database dump complete' > /dev/null; then
  rm -f "$dump"
  echo "deploy: could not dump the database" >&2
  exit 1
fi
echo "deploy: dumped the database to $dump"
ls -1t "$HOME"/backups/pre-deploy-*.sql.gz | tail -n +6 | while read -r old; do rm -f "$old"; done
REMOTE
}

# Start whatever $IMAGE is now and wait until every service runs and passes its health check, if it
# has one. The worker's first check comes only after 60 seconds. --remove-orphans, here and so in
# every rollback, takes away the service the other side of the queue split had (`beat`, or
# worker-io with its beat): two beats must never run.
swap() {
  remote <<'REMOTE'
mark_deploying
if ! compose up -d --no-build --remove-orphans; then
  compose logs --tail=60 migrate
  exit 1
fi
services=$(compose config --services)
for _ in $(seq 1 80); do
  waiting=()
  for service in $services; do
    [ "$service" != migrate ] || continue
    state=missing
    id=$(compose ps -q "$service")
    if [ -n "$id" ]; then
      state=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id") \
        || state=missing
    fi
    case "$state" in
      "running healthy" | "running none") ;;
      *) waiting+=("$service") ;;
    esac
  done
  [ "${#waiting[@]}" -gt 0 ] || exit 0
  sleep 3
done
compose logs --tail=60 "${waiting[@]}"
echo "deploy: not healthy after 80 checks: ${waiting[*]}" >&2
exit 1
REMOTE
}

# has_previous: 0 when the VPS has a $PREVIOUS image, 1 when it has none, 2 when it could not be asked.
has_previous() {
  local id
  id=$(vps docker image ls -q "$PREVIOUS") || return 2
  [ -n "$id" ]
}

# swap_lost <what was being started> <what to do after looking>: stop after a swap that exited 255.
# The VPS may have finished it, or may still be at it, so nothing here may undo it.
swap_lost() {
  die "lost the connection to the VPS during the swap, so its result is unknown: $1 may be live, only partly started, or not started at all. Look on the VPS first: cd $DIR && docker compose --env-file .env.production -f compose.prod.yaml ps -a. If CREATED of api is older than this run, nothing was started: run the same command again. If it does not become healthy there, $2"
}

# abort_before_swap <reason>: undo the tag and the checkout, then stop. Neither undo step may keep
# the other from running, nor hide the reason.
abort_before_swap() {
  local previous=0
  has_previous || previous=$?
  case "$previous" in
    0) vps docker tag "$PREVIOUS" "$IMAGE" || echo "deploy: could not tag $PREVIOUS as $IMAGE" >&2 ;;
    2) echo "deploy: could not ask the VPS for the $PREVIOUS image; $IMAGE there may be the new one" >&2 ;;
  esac
  checkout_release "$prev_head" \
    || echo "deploy: could not put the VPS checkout back on ${prev_head:0:7}" >&2
  die "$1; the running containers are untouched. Fix the cause above, then run the deploy again"
}

# roll_back: after a failed swap, bring back $PREVIOUS and the checkout it belongs to, then stop.
roll_back() {
  local previous=0 status=0
  local left="the containers are as the failed swap left them"
  local retry="fix the cause above, then run scripts/deploy.sh rollback"
  has_previous || previous=$?
  case "$previous" in
    1) die "no $PREVIOUS image to roll back to; $left — inspect VPS manually" ;;
    2) die "could not ask the VPS for the $PREVIOUS image; nothing was rolled back and $left; $retry" ;;
  esac
  echo "deploy: rolling back to $PREVIOUS and ${prev_head:0:7}" >&2
  vps docker tag "$PREVIOUS" "$IMAGE" \
    || die "automatic rollback failed: could not tag $PREVIOUS as $IMAGE; $left; $retry"
  checkout_release "$prev_head" \
    || die "automatic rollback failed: could not put the VPS checkout back on ${prev_head:0:7}; $left; $retry"
  swap || status=$?
  [ "$status" -ne 255 ] || swap_lost "$PREVIOUS" "run scripts/deploy.sh rollback"
  [ "$status" -eq 0 ] \
    || die "automatic rollback failed: $PREVIOUS did not come up healthy; see the log above and inspect VPS manually"
  die "rolled back; ${sha:0:7} is not live"
}

cloudflare_refresher_warning

if [ "${1:-}" = rollback ]; then
  previous=0
  has_previous || previous=$?
  case "$previous" in
    1) die "no $PREVIOUS image on the VPS; nothing was changed" ;;
    2) die "could not ask the VPS for the $PREVIOUS image; nothing was changed, run this again" ;;
  esac
  rev=$(previous_commit)
  mark_deploy
  if [ -n "$rev" ]; then
    checkout_release "$rev"
  else
    echo "deploy: WARNING $PREVIOUS has no usable revision label; the compose files stay as they are"
  fi
  vps docker tag "$PREVIOUS" "$IMAGE"
  status=0
  swap || status=$?
  [ "$status" -ne 255 ] || swap_lost "$PREVIOUS" "run scripts/deploy.sh rollback again"
  [ "$status" -eq 0 ] \
    || die "$PREVIOUS did not come up healthy; see the log above and inspect VPS manually"
  echo "deploy: rolled back to the previous image (migrations already applied stay applied)"
  RESULT=ok
  exit 0
fi

cd "$(git rev-parse --show-toplevel)"
sha=$(git rev-parse --verify "${1:-HEAD}^{commit}")
git fetch -q origin main
git merge-base --is-ancestor "$sha" origin/main || die "$sha is not on origin/main, push it first"
# Whether this release has the split workers: going back to one that does not must not be refused.
# Read from the commit, not from the rendered project, so compose.vps.yaml cannot switch it off.
compose_file=$(git show "$sha:compose.prod.yaml") || die "could not read compose.prod.yaml of $sha"
split=no
if grep -q '^  worker-io:' <<< "$compose_file"; then split=yes; fi
docker info > /dev/null 2>&1 || die "Docker is not running"

if older_than_live; then
  echo "deploy: ${sha:0:7} is older than the release that runs now, so it is not checked"
else
  scripts/predeploy-check.sh "$sha" \
    || die "the checks failed; nothing was built and nothing on the VPS changed. In an emergency: DEPLOY_SKIP_CHECKS=1 scripts/deploy.sh ${sha:0:7}"
fi

echo "deploy: building ${sha:0:7} for linux/amd64"
git archive --format=tar "$sha" | docker build --platform linux/amd64 --target prod \
  --label org.opencontainers.image.revision="$sha" --build-arg GIT_SHA="$sha" -t "$IMAGE" -

check_disk
api_was=$(api_state)
keep_previous "$PREVIOUS"
# Where a rollback puts the checkout: the commit of the image it brings back. The checkout's own
# HEAD can be ahead of that image, when an earlier deploy was cut off before its swap.
prev_head=$(previous_commit)
if [ -z "$prev_head" ]; then
  prev_head=$(vps git -C "$DIR" rev-parse HEAD)
  echo "deploy: $PREVIOUS has no usable revision label; a rollback returns the checkout to ${prev_head:0:7}, where it is now"
fi
mark_deploy
checkout_release "$sha"
status=0
check_split_workers || status=$?
case "$status" in
  0) ;;
  3) abort_before_swap "compose.vps.yaml still overrides the command of worker or worker-io (DEPLOY-VPSDIME.md §11)" ;;
  4) abort_before_swap "compose.vps.yaml has a worker-io block, with which no rollback to a release from before the queue split can work: remove it and set IO_WORKER_MEM_LIMIT and CELERY_IO_CONCURRENCY in .env.production instead (DEPLOY-VPSDIME.md §11)" ;;
  255) abort_before_swap "lost the SSH connection while checking compose.vps.yaml" ;;
  *) abort_before_swap "docker compose could not read the project on the VPS (error above; in compose.vps.yaml a beat block does this with a new commit, a worker-io block with an older one, DEPLOY-VPSDIME.md §11)" ;;
esac

echo "deploy: shipping the image"
docker save "$IMAGE" | gzip | vps 'gunzip | docker load' \
  || abort_before_swap "the image did not load on the VPS"

echo "deploy: checking the image on the VPS"
checked=yes
out=$(preflight "${sha:0:7}") || checked=no
[ -z "$out" ] || echo "$out"
[ "$checked" = yes ] || abort_before_swap "the check before the swap failed"

pending=no
[[ "$out" != *"dumped the database to"* ]] || pending=yes

status=0
swap || status=$?
if [ "$status" -eq 255 ]; then
  next="run the deploy again or scripts/deploy.sh rollback"
  if [ "$api_was" = stopped ]; then
    next="run the deploy again; do not run scripts/deploy.sh rollback while migrations that the old code cannot run on are applied, see DEPLOY-VPSDIME.md §11"
  elif [ "$pending" = yes ]; then
    next="$next (migrations may be applied and a rollback leaves them applied, see DEPLOY-VPSDIME.md §10)"
  fi
  swap_lost "${sha:0:7}" "$next"
elif [ "$status" -ne 0 ]; then
  echo "deploy: swap failed" >&2
  applied="this deploy had no pending migrations, but an earlier attempt may have applied some"
  if [ "$pending" = yes ]; then
    applied="the migrations of this deploy may be applied, in part or in full"
    if vps docker tag "$IMAGE" "$FAILED"; then
      echo "deploy: failed image kept as $FAILED" >&2
    else
      echo "deploy: could not tag $IMAGE as $FAILED; do not prune images on the VPS: only the image of ${sha:0:7} can reverse its migrations" >&2
    fi
  fi
  # The owner stops the API first when the old code cannot run on the new schema (§11). Pending or
  # not says nothing here: a second attempt finds none when the first one applied them all.
  [ "$api_was" = running ] \
    || die "nothing was rolled back: the API was not running when this deploy started, and $applied, so the old code may not work on this database. The new containers are left as they are, some may be running. What to do next: DEPLOY-VPSDIME.md §11"
  [ "$pending" = no ] \
    || echo "deploy: WARNING migrations may be applied and stay applied; see DEPLOY-VPSDIME.md §10" >&2
  roll_back
fi
vps docker rmi "$FAILED" > /dev/null 2>&1 || true # there is one only after a failed deploy
vps docker image prune -f > /dev/null \
  || echo "deploy: WARNING could not remove the old images; run on the VPS: docker image prune -f" >&2
echo "deploy: ${sha:0:7} is live"
RESULT=ok
