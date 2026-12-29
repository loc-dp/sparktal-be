#!/usr/bin/env bash
# Compares the server's configuration with ops/ and installs files from it. Runs on the Mac.
#
#   ops/apply.sh diff [id…]    what differs between the VPS and the repository (default: every file)
#   ops/apply.sh push <id…>    install these files: check them on the VPS, back up what is there,
#                              replace it, print how to go back. It never reloads a service.
#
# The ids are in ops/manifest. ops/README.md says which service to reload after a push.
#
# Exit status of diff: 0 no difference (and no output), 1 there are differences, 2 a file could not be
# looked at, or the call or the manifest is wrong. Without ids it says on stderr how many files it has
# compared, so that a run without any output never passes for "no difference".
# Exit status of push: 0 installed, 1 a file was not installed and the live one is as it was, 2 the
# call or the manifest is wrong, 3 the connection was lost and the result is unknown, 4 the live file is
# damaged. It stops at the first file that fails.
#
# A live file is printed by diff only when none of its own lines looks like a secret, and a path that
# is known to hold secrets cannot be in the manifest.
#
# DEPLOY_HOST and DEPLOY_SSH_KEY point it at another box. Test: bash ops/test_apply.sh
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"
# The folder of the script itself, also when it is called through a link.
self=$0
while [ -L "$self" ]; do
  link=$(readlink "$self")
  case "$link" in /*) self=$link ;; *) self=$(dirname "$self")/$link ;; esac
done
ROOT=$(cd -P "$(dirname "$self")/.." && pwd -P)
MANIFEST="$ROOT/ops/manifest"
BACKUP_ROOT=/var/backups/sparktal-ops
# In /run, where only root can create files.
LOCK=/run/sparktal-apply.lock
KINDS=" caddy compose json shell cron sshd plain "
WORK=
trap '[ -z "$WORK" ] || rm -rf "$WORK"' EXIT

die() { local status=$1; shift; echo "apply: $*" >&2; exit "$status"; }
usage() { die 2 "usage: ops/apply.sh diff [id…] | push <id…>"; }

# Runs the script on stdin as root on the VPS. A connection that stays silent for a minute counts as
# dropped; ssh then exits 255, which the scripts below never do themselves.
as_root() {
  ssh -i "$KEY" -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$HOST" sudo -n bash -s
}
# Values go into the script quoted, not onto the command line, which the login shell would split.
define() { printf '%s=%q\n' "$1" "$2"; }

# --- the manifest ---

# read_line <manifest line>: sets id, repo, dest, mode, owner, kind and rest.
read_line() { IFS='|' read -r id repo dest mode owner kind rest <<< "$1"; }

bad_line() { die 2 "the manifest: $id: $*"; }

# Checks every line, also those of files that were not asked for.
check_manifest() {
  local line id repo dest mode owner kind rest ids=" " dests=" "
  { [ -f "$MANIFEST" ] && [ -r "$MANIFEST" ]; } || die 2 "the manifest $MANIFEST is missing or cannot be read"
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in '' | '#'*) continue ;; esac
    read_line "$line"
    [[ "$id" =~ ^[a-z0-9-]+$ ]] || bad_line "an id has only a-z, 0-9 and -"
    [[ "$repo" =~ ^[A-Za-z0-9_][A-Za-z0-9._/-]*$ ]] || bad_line "not a path in the repository: $repo"
    [[ "$dest" =~ ^(/[A-Za-z0-9._-]+)+$ ]] || bad_line "not a plain absolute path: $dest"
    case "/$repo/$dest/" in */../* | */./*) bad_line "a path has . or .. in it" ;; esac
    [[ "$mode" =~ ^0[0-7]{3}$ ]] || bad_line "not a mode like 0644: $mode"
    [[ "$owner" =~ ^[a-z_][a-z0-9_-]*:[a-z_][a-z0-9_-]*$ ]] || bad_line "not owner:group: $owner"
    case "$KINDS" in *" $kind "*) ;; *) bad_line "unknown kind: $kind" ;; esac
    [ -z "$rest" ] || bad_line "too many fields"
    case "$ids" in *" $id "*) bad_line "the id is there twice" ;; esac
    case "$dests" in *" $dest "*) bad_line "$dest is there twice" ;; esac
    ids="$ids$id "
    dests="$dests$dest "
    case "$dest" in
      */.env* | *.env | /root/* | */.ssh/* | */auth-*.caddy | */origin-ca/* | *.pem | *.key | */ssh_host_* | */shadow* | */gshadow*)
        bad_line "$dest holds secrets, so it cannot be here (ops/env-escrow.sh keeps those)"
        ;;
    esac
    { [ -f "$ROOT/$repo" ] && [ ! -L "$ROOT/$repo" ] && [ -s "$ROOT/$repo" ]; } \
      || bad_line "$repo is missing, empty or not a regular file"
    # shellcheck disable=SC2016  # a pattern
    ! grep -qE 'Basic [A-Za-z0-9+/=]{8,}|\$2[aby]\$|PRIVATE KEY-----' "$ROOT/$repo" \
      || bad_line "$repo holds something that looks like a secret; take it out before anything else"
  done < "$MANIFEST"
  IDS=${ids# }
  [ -n "$IDS" ] || die 2 "the manifest $MANIFEST has no entries"
}

# find_id <id>: sets id, repo, dest, mode, owner and kind.
find_id() {
  local line
  line=$(grep -E "^$1\\|" "$MANIFEST")
  read_line "$line"
}

# --- diff ---

# shellcheck disable=SC2016  # runs on the VPS: nothing here may expand on this machine
FETCH='set -euo pipefail
trap "[ \$? -ne 255 ] || exit 1" EXIT
main() {
  if [ -L "$dest" ] || { [ -e "$dest" ] && [ ! -f "$dest" ]; }; then
    echo "$dest is not a regular file" >&2
    exit 1
  fi
  if [ ! -e "$dest" ]; then echo absent; exit 0; fi
  facts=$(stat -c "%a %U:%G" -- "$dest")
  sum=$(cksum < "$dest")
  echo "file $facts $sum"
  cat "$dest"
}
main < /dev/null'

# secret_lines <live file> <repository file>: the numbers of the live lines that are not in the
# repository and may hold a secret. When in doubt the line counts: that only hides a diff, and costs a
# look on the server. A plain reference to a variable, $NAME or ${NAME}, is no secret, unless something
# follows it directly: $S3cret is a password.
secret_lines() {
  awk '
    NR == FNR { known[$0]; next }
    $0 in known { next }
    {
      line = $0
      gsub(/sha256:[0-9a-f]+/, "", line)
      gsub(/~/, "x", line) # from here on ~ stands for a reference
      hit = line ~ /\$2[aby]\$/
      gsub(/\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Z_][A-Z0-9_]*/, "~", line)
      low = tolower(line)
      if (low ~ /private key-----/) hit = 1
      if (low ~ /basic +[^ ]*[a-z0-9+\/=][a-z0-9+\/=][a-z0-9+\/=][a-z0-9+\/=][a-z0-9+\/=][a-z0-9+\/=]/) hit = 1
      # name=value and name: value, the value not empty and not only a reference.
      if (low ~ /(pass|pwd|secret|token|credential|authorization|cookie|dsn|webhook|heartbeat|key)[a-z0-9_-]*["\047]?[ \t]*[:=][ \t]*["\047]*(~+[^ \t"\047~;,)}]|[^ \t"\047~])/) hit = 1
      # name value.
      if (low ~ /(^|[^a-z0-9_])(password|passwd|passphrase|requirepass|masterauth|secret|token|bearer)[ \t]+["\047]*[^ \t"\047~]/) hit = 1
      # curl -u name:value, and anything in front of the @ of an address.
      if (low ~ /(^|[ \t"\047])(-u|--user)[ \t=]*["\047]?[^ \t:]+:[^ \t]/) hit = 1
      if (line ~ /:\/\/[^ @]*[^ @~:][^ @]*@/) hit = 1
      # Keys and heartbeat addresses: a run of letters and digits.
      n = split(line, words, /[^A-Za-z0-9+=_-]/)
      for (i = 1; i <= n; i++)
        if (length(words[i]) >= 16 && words[i] ~ /[0-9]/ && words[i] ~ /[A-Za-z]/) hit = 1
      if (hit) printf "%s%d", (count++ ? ", " : ""), FNR
    }' "$2" "$1"
}

# diff_one: compares the file of find_id. 0 equal, 1 different, 2 could not look, 255 no connection.
diff_one() {
  local status=0 answer="$WORK/answer" live="$WORK/live" header live_mode live_owner sum secrets
  { define dest "$dest"; printf '%s\n' "$FETCH"; } > "$WORK/script"
  as_root < "$WORK/script" > "$answer" || status=$?
  [ "$status" -ne 255 ] || return 255
  [ "$status" -eq 0 ] || return 2
  IFS= read -r header < "$answer" || return 2
  if [ "$header" = absent ]; then
    echo "$id: $dest is not on the server"
    diff -u --label /dev/null --label "repository: $repo" /dev/null "$ROOT/$repo" || true
    return 1
  fi
  [[ "$header" =~ ^file\ ([0-7]+)\ ([^\ ]+)\ ([0-9]+\ [0-9]+)$ ]] || return 2
  live_mode=${BASH_REMATCH[1]} live_owner=${BASH_REMATCH[2]} sum=${BASH_REMATCH[3]}
  tail -n +2 "$answer" > "$live"
  [ "$(cksum < "$live")" = "$sum" ] || return 2

  if [ "$live_mode $live_owner" != "${mode#0} $owner" ]; then
    echo "$id: $dest is $live_mode $live_owner on the server, ${mode#0} $owner in the manifest"
    status=1
  fi
  if ! cmp -s "$live" "$ROOT/$repo"; then
    status=1
    secrets=$(secret_lines "$live" "$ROOT/$repo") || return 2
    if [ -n "$secrets" ]; then
      echo "$id: $dest differs from $repo. Not shown: line $secrets of the live file may hold a secret"
    else
      diff -u --label "live: $dest" --label "repository: $repo" "$live" "$ROOT/$repo" || [ $? -eq 1 ] || return 2
    fi
  fi
  return "$status"
}

run_diff() {
  local result=0 status name lost='' compared=0 total=$#
  WORK=$(mktemp -d)
  for name in "$@"; do
    if [ -n "$lost" ]; then lost="$lost $name"; continue; fi
    find_id "$name"
    status=0
    diff_one || status=$?
    case "$status" in
      0) compared=$((compared + 1)) ;;
      1) compared=$((compared + 1)); [ "$result" -ne 0 ] || result=1 ;;
      255) lost=$name ;;
      *) result=2; echo "apply: could not look at $name ($dest)" >&2 ;;
    esac
  done
  if [ -n "$lost" ]; then
    result=2
    echo "apply: no connection to the VPS: could not look at $lost" >&2
  fi
  [ "$ALL" = no ] || echo "apply: compared $compared of $total files" >&2
  return "$result"
}

# --- push ---

# Runs as root on the VPS, after the definitions of push_one. The file comes inside the script, and
# the call of main is the last line: an upload that is cut off anywhere runs nothing. The new
# file is written next to the live one under a name that cron, sshd, Caddy and logrotate ignore, checked
# there, and renamed over it, so the live file is always the old or the new one. One push at a time: a
# second one could back up, or put back, what the first one has not accepted yet. Prints one word.
# Exit status: 1 not installed and the live file is as it was, 4 it could not be put back.
# shellcheck disable=SC2016  # runs on the VPS: nothing here may expand on this machine
INSTALL='set -euo pipefail
trap "" HUP PIPE # a lost connection must not stop this halfway
umask 077
dir=$(dirname "$dest")
tmp="$dir/.$(basename "$dest").$stamp.dpkg-new"
old="$dir/.$(basename "$dest").$stamp.old.dpkg-new" # a second name of the old sshd file
made= # our temporary file exists
undo= # the live file is new and not accepted yet
had=  # there was a live file; $backup is its copy, and $old the file itself

say() { echo "apply: $*" >&2 || true; }
refuse() { say "$*"; exit 1; }
finish() {
  status=$?
  set +e
  if [ -n "$undo" ]; then
    if [ -n "$had" ]; then
      # A rename: it works on a full disk too. Nothing to do when the new file never got there.
      [ "$old" -ef "$dest" ] || mv -f "$old" "$dest"
    else
      rm -f "$dest"
    fi || { say "COULD NOT PUT BACK $dest; its backup is $backup"; status=4; }
  fi
  [ -z "$made" ] || rm -f "$tmp" "$old" "$backup.partial"
  [ "$status" -ne 255 ] || status=1
  exit "$status"
}
trap finish EXIT

# Messages that can quote a secret from another file are cut (caddy) or not shown (compose).
check() {
  case "$kind" in
    caddy)
      out=$(caddy validate --adapter caddyfile --config "$tmp" 2>&1) && return 0
      printf "%s\n" "$out" | tail -n 5 | sed -E "s/Basic +[^ ]+/Basic …/g; s/[\$]2[aby][\$][^ ]+/…/g" >&2 || true
      return 1
      ;;
    compose)
      (cd "$dir" && docker compose --env-file .env.production -f compose.prod.yaml -f "$tmp" config -q) > /dev/null 2>&1 && return 0
      say "docker compose refuses the project in $dir with this file; its message may quote .env.production, so it is not shown"
      return 1
      ;;
    json) python3 -m json.tool "$tmp" > /dev/null ;;
    shell) bash -n "$tmp" ;;
    cron) [ -z "$(tail -c 1 "$tmp")" ] || { say "the last line has no newline, so cron would ignore it"; return 1; } ;;
    sshd)
      sshd -t || { say "the SSH configuration of the server is already invalid"; return 1; }
      sshd -t -f "$tmp"
      ;;
    plain) ;;
    *) say "unknown kind: $kind"; return 1 ;;
  esac
}

main() {
  [ -d "$dir" ] || refuse "there is no folder $dir on the server"
  if [ -L "$dest" ] || { [ -e "$dest" ] && [ ! -f "$dest" ]; }; then refuse "$dest is not a regular file"; fi

  { exec 9>> "$lock"; } || refuse "could not open $lock"
  flock -w 10 9 || refuse "another push is running on the server; try again when it has ended"
  (set -C; : > "$tmp") || refuse "could not create $tmp"
  made=yes
  base64 -d <<< "$payload" > "$tmp" || refuse "could not write $tmp"
  [ "$(cksum < "$tmp")" = "$sum" ] || refuse "the upload is damaged"

  if [ -e "$dest" ] && cmp -s "$tmp" "$dest" && [ "$(stat -c "%a %U:%G" -- "$dest")" = "${mode#0} $owner" ]; then
    echo unchanged
    exit 0
  fi
  check || refuse "$id is not valid"

  if [ -e "$dest" ]; then
    mkdir -p "$(dirname "$backup")" && chmod 700 "$backup_root" || refuse "could not create the backup folder"
    [ ! -e "$backup" ] || refuse "$backup is there already"
    cp -p "$dest" "$backup.partial" && cmp -s "$dest" "$backup.partial" && mv "$backup.partial" "$backup" \
      || refuse "could not back up $dest"
    had=yes
  fi
  chown -- "$owner" "$tmp" && chmod "$mode" "$tmp" || refuse "could not set the owner and mode"
  if [ "$kind" = sshd ]; then
    [ -z "$had" ] || ln "$dest" "$old" || refuse "could not keep the old $dest at hand"
    undo=yes
  fi
  mv -f "$tmp" "$dest" || refuse "could not replace $dest"
  if [ "$kind" = sshd ]; then
    sshd -t || refuse "sshd refuses the configuration with $id"
    undo=
  fi
  if [ -n "$had" ]; then echo replaced; else echo created; fi
}'

# push_one: installs the file of find_id. 0 done, 1 not installed, 3 unknown, 4 the live file is damaged.
push_one() {
  local status=0 out script stamp backup payload check=''
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  backup="$BACKUP_ROOT$dest.bak-$stamp"
  [ "$kind" != sshd ] || check=" && sudo sshd -t"
  payload=$(base64 < "$ROOT/$repo" | tr -d '\n')
  script=$(
    define id "$id"; define dest "$dest"; define mode "$mode"; define owner "$owner"
    define kind "$kind"; define stamp "$stamp"; define backup_root "$BACKUP_ROOT"
    define backup "$backup"; define lock "$LOCK"; define sum "$(cksum < "$ROOT/$repo")"
    define payload "$payload"
    printf '%s\nmain < /dev/null' "$INSTALL"
  )
  out=$(as_root <<< "$script") || status=$?
  case "$status:$out" in
    0:unchanged) echo "$id: $dest is like $repo already, nothing to do" ;;
    0:replaced)
      echo "$id: installed $dest"
      # Its temporary name, too, is one that cron, sshd and logrotate ignore.
      echo "rollback: sudo cp -p $backup $dest.dpkg-new && sudo mv -f $dest.dpkg-new $dest$check"
      ;;
    0:created)
      echo "$id: installed $dest, which was not there"
      echo "rollback: sudo rm $dest$check"
      ;;
    1:*) echo "apply: $id was not installed; $dest is as it was" >&2; return 1 ;;
    4:*) echo "apply: $id: $dest is damaged on the server, see above. Its backup: $backup" >&2; return 4 ;;
    *) # 255 from ssh, or anything else that main does not say
      echo "apply: no usable answer from the VPS about $id (status $status), so the result is unknown: $dest is the old file or the new one. Look with ops/apply.sh diff $id. If it was replaced, the old one is $backup" >&2
      return 3
      ;;
  esac
}

run_push() {
  local status=0
  while [ $# -gt 0 ]; do
    find_id "$1"
    push_one || status=$?
    if [ "$status" -ne 0 ]; then
      # A lost connection says nothing about this one, so only the later ones are certain.
      [ "$status" -ne 3 ] || shift
      [ $# -eq 0 ] || echo "apply: not pushed: $*" >&2
      return "$status"
    fi
    shift
  done
}

command=${1:-}
[ $# -eq 0 ] || shift
case "$command" in
  diff) ;;
  push) [ $# -gt 0 ] || usage ;;
  *) usage ;;
esac
check_manifest
for name in "$@"; do
  case "$name" in '' | *[!a-z0-9-]*) die 2 "unknown id: $name (they are in ops/manifest)" ;; esac
  case " $IDS" in *" $name "*) ;; *) die 2 "unknown id: $name (they are in ops/manifest)" ;; esac
done
ALL=no
if [ $# -eq 0 ]; then
  ALL=yes
  # shellcheck disable=SC2086  # one id per word, and an id has no other characters
  set -- $IDS
fi
"run_$command" "$@"
