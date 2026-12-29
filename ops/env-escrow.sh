#!/usr/bin/env bash
# Keeps an encrypted copy of the settings and passwords that live only on the VPS. The owner runs it on
# the Mac, and again after each change of one of these files. It needs `brew install age` and asks for
# a passphrase.
#
#   ops/env-escrow.sh    writes ~/sparktal-secrets/sparktal-env-<date>.tar.gz.age
#
# The archive goes from the VPS straight into age: nothing unencrypted is written on the Mac. Keep the
# passphrase in the password manager, and a second copy of the file where neither the VPS nor
# this Mac is. DEPLOY_HOST and DEPLOY_SSH_KEY point it at another box. Test: bash ops/test_apply.sh
set -euo pipefail

HOST="${DEPLOY_HOST:-deploy@104.237.11.190}"
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/id_ed25519_vpsdime}"
FOLDER="$HOME/sparktal-secrets"

die() { echo "env-escrow: $*" >&2; exit 1; }

[ $# -eq 0 ] || die "it takes no arguments"
command -v age > /dev/null || die "age is not installed: brew install age"

# Runs as root on the VPS; the archive is its output. What is left out is named on stderr, because
# some files exist only once the backups, the watchdog or the passwords of Caddy are set up. An empty
# file or a link would look like a copy and hold nothing. At least one .env.production must
# be there: without it this is another server, or the folders have moved. A file that cannot be
# read makes tar, and so everything, fail.
# shellcheck disable=SC2016  # runs on the VPS: nothing here may expand on this machine
COLLECT='set -euo pipefail
root=/
main() {
  cd "$root"
  files=() total=0 env_files=0
  for file in \
    srv/sparktal/sparktal-be/.env.production srv/sparktal/sparktal-fe/.env.production \
    srv/sparktal-stg/sparktal-be/.env.production srv/sparktal-stg/sparktal-fe/.env.production \
    root/.config/sparktal-backup.env root/.config/sparktal-monitor.env \
    etc/caddy/auth-admin.caddy etc/caddy/auth-staging.caddy; do
    total=$((total + 1))
    reason=
    if [ -L "$file" ]; then reason="a link"
    elif [ ! -e "$file" ]; then reason="not on the server"
    elif [ ! -f "$file" ]; then reason="not a file"
    elif [ ! -s "$file" ]; then reason=empty
    fi
    if [ -n "$reason" ]; then
      echo "env-escrow: NOT in the archive, $reason: /$file" >&2
      continue
    fi
    files+=("$file")
    case "$file" in *.env.production) env_files=$((env_files + 1)) ;; esac
  done
  if [ "$env_files" -eq 0 ]; then
    echo "env-escrow: there is no .env.production, so this is not the server it should be" >&2
    exit 1
  fi
  tar -cz -f - -- "${files[@]}"
  echo "env-escrow: ${#files[@]} of $total files are in the archive" >&2
}
main < /dev/null'

umask 077
mkdir -p "$FOLDER"
chmod 700 "$FOLDER"
archive="$FOLDER/sparktal-env-$(date +%F).tar.gz.age"
[ ! -e "$archive" ] || archive="$FOLDER/sparktal-env-$(date +%F-%H%M%S).tar.gz.age"
number=2
while [ -e "$archive" ]; do
  archive="$FOLDER/sparktal-env-$(date +%F-%H%M%S)-$number.tar.gz.age"
  number=$((number + 1))
done

# A cut connection would leave an archive that decrypts well and lacks files, so it gets its name
# only when every part of the pipe has succeeded.
# What the VPS says is kept, and shown at the end: age asks for the passphrase meanwhile.
said=$(mktemp)
trap 'rm -f "$archive.partial" "$said"' EXIT
status=0
ssh -i "$KEY" -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$HOST" sudo -n bash -s <<< "$COLLECT" 2> "$said" \
  | age -p -o "$archive.partial" \
  || status=$?
cat "$said" >&2
[ "$status" -eq 0 ] || die "failed, no archive was written"
mv "$archive.partial" "$archive"

echo "env-escrow: wrote $archive"
echo "Check it:   age -d $archive | tar -tz"
echo "Then store the passphrase in the password manager and copy the file to a third place."
