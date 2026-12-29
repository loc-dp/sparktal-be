#!/usr/bin/env bash
# Runs apply.sh, env-escrow.sh and bootstrap.sh against a fake VPS: ssh, sudo and the programs they
# call there are stand-ins found first on PATH, so nothing here needs the network or SSH, and no
# path outside $T is read or written.
#
#   bash ops/test_apply.sh     runs every case; exit 1 when one failed
#
# Everything lives in $T: bin/ (the fakes), home/ ($HOME), tmp/ ($TMPDIR), repo/ (a small repository
# with a copy of apply.sh), vps/ (the root folder of the VPS), calls.log and output. The fake ssh runs
# the script it gets on this machine, after it has put $T/vps in front of the paths that the script
# declares at the start of a line (dest=, backup=, backup_root=, lock=, root=).
#
# Switches, set in front of run:
#   FAKE_DROP=before      the connection fails before anything runs
#   FAKE_DROP=after       everything runs, but the output is lost
#   FAKE_DROP=output      as after, and the VPS cannot write its output any more
#   FAKE_CUT=<n>          only the first n lines and half of the next one arrive
#   FAKE_FAIL=<command>   that command fails on the VPS (cp, mv, ln, chown or cat)
#   FAKE_HALF=1           cp on the VPS copies half of the file and reports success
#   FAKE_FULL=1           the disk is full from the moment sshd refuses the installed file: cp fails
#   FAKE_SLOW=1           sshd takes two seconds to refuse the installed file
#   FAKE_LOCK_WAIT=<n>    seconds to wait for the lock, instead of what the script asks for
#   FAKE_STAMP=<text>     the time that `date` prints
#   FAKE_SIGNAL=<name>    the script on the VPS gets this signal while sshd checks the installed file
#   FAKE_SSHD_BROKEN=1    the SSH configuration on the VPS is invalid already
#   FAKE_TRUNCATE=1       the answer loses its last byte although ssh reports success
set -euo pipefail

OPS=$(cd "$(dirname "$0")" && pwd)
T=
CASE=
STATUS=0
PASSED=0
FAILED=0
BAD=
trap '[ -z "$T" ] || rm -rf "$T"' EXIT

write_fakes() {
  cat > "$T/bin/ssh" <<'FAKE'
#!/usr/bin/env bash
while [ "$1" = -i ] || [ "$1" = -o ]; do shift 2; done
echo "ssh $*" >> "$FAKE_T/calls.log"
[ "$2 $3 $4 $5" = "sudo -n bash -s" ] && [ $# -eq 5 ] || { echo "fake ssh: $*" >&2; exit 64; }
if [ "${FAKE_DROP:-}" = before ]; then echo "ssh: connect: timed out" >&2; exit 255; fi
script="$FAKE_T/script.$$" # two pushes may run at the same time
sed -E "s#^(dest|backup|backup_root|lock|root)=/#\\1=$FAKE_T/vps/#" | tee "$FAKE_T/script" > "$script"
# The guard of this harness: a script whose paths were not moved must not run here.
grep -qE "^(dest|root)=$FAKE_T/vps/" "$script" || { echo "fake ssh: paths not moved" >&2; exit 64; }
if [ -n "${FAKE_CUT:-}" ]; then
  next=$(sed -n "$((FAKE_CUT + 1))p" "$script")
  { head -n "$FAKE_CUT" "$script"; printf '%s' "${next:0:$((${#next} / 2))}"; } > "$FAKE_T/cut"
  bash -s < "$FAKE_T/cut" > /dev/null 2>&1
  exit 255
fi
case "${FAKE_DROP:-}" in
  after) bash -s < "$script" > /dev/null 2>&1; exit 255 ;;
  output) bash -s < "$script" 2>&1 | true; exit 255 ;;
esac
if [ -n "${FAKE_TRUNCATE:-}" ]; then
  bash -s < "$script" > "$FAKE_T/answer" || exit $?
  head -c "$(($(wc -c < "$FAKE_T/answer") - 1))" "$FAKE_T/answer"
  exit 0
fi
bash -s < "$script"
FAKE

  # These fail on request and are the real ones otherwise.
  local name
  for name in cp mv ln cat; do
    cat > "$T/bin/$name" <<FAKE
#!/bin/sh
if [ "\${FAKE_FAIL:-}" = $name ]; then echo "fake $name: failed on request" >&2; exit 1; fi
if [ $name = cp ] && [ -e "\$FAKE_T/full" ]; then echo "fake cp: No space left on device" >&2; exit 1; fi
if [ $name = cp ] && [ -n "\${FAKE_HALF:-}" ]; then
  [ "\$1" != -p ] || shift
  head -c 3 "\$1" > "\$2"
  exit 0
fi
exec $(command -v "$name") "\$@"
FAKE
  done

  # Owners are written down by inode, which a rename keeps; a new file belongs to root.
  cat > "$T/bin/chown" <<'FAKE'
#!/usr/bin/env bash
[ "${FAKE_FAIL:-}" != chown ] || { echo "fake chown: failed on request" >&2; exit 1; }
[ "$1" != -- ] || shift
echo "$(ls -i "$2" | awk '{print $1}') $1" >> "$FAKE_T/owners"
FAKE
  cat > "$T/bin/stat" <<'FAKE'
#!/usr/bin/env bash
[ "$1 $2 $3" = "-c %a %U:%G --" ] || { echo "fake stat: $*" >&2; exit 64; }
mode=$(PATH=/usr/bin:/bin stat -c %a "$4" 2> /dev/null) || mode=$(/usr/bin/stat -f %Lp "$4")
owner=$(awk -v i="$(ls -i "$4" | awk '{print $1}')" '$1 == i {o = $2} END {print o}' "$FAKE_T/owners")
echo "$mode ${owner:-root:root}"
FAKE

  # macOS has no flock. A lock belongs to the open file, so it outlives the Perl that takes it.
  cat > "$T/bin/flock" <<'FAKE'
#!/usr/bin/env bash
[ $# -eq 3 ] && [ "$1" = -w ] || { echo "fake flock: $*" >&2; exit 64; }
wait=${FAKE_LOCK_WAIT:-$2}
if real=$(PATH=/usr/bin:/bin command -v flock); then exec "$real" -w "$wait" "$3"; fi
exec perl -e 'open(my $f, ">>&=", $ARGV[1]) or exit 66;
  for (0 .. $ARGV[0] * 10) { exit 0 if flock($f, 6); select(undef, undef, undef, 0.1) } exit 1' "$wait" "$3"
FAKE
  cat > "$T/bin/date" <<'FAKE'
#!/bin/sh
if [ -n "${FAKE_STAMP:-}" ]; then echo "$FAKE_STAMP"; else PATH=/usr/bin:/bin exec date "$@"; fi
FAKE

  cat > "$T/bin/sshd" <<'FAKE'
#!/usr/bin/env bash
# CLASH is valid in a file of its own, and invalid in the whole configuration.
echo "sshd $*" >> "$FAKE_T/calls.log"
[ "$1" = -t ] || exit 64
if [ "${2:-}" = -f ]; then ! grep -q BROKEN "$3" || { echo "bad configuration option" >&2; exit 255; }; exit 0; fi
if [ -n "${FAKE_SIGNAL:-}" ] && grep -q "Authentication no" "$FAKE_T"/vps/etc/ssh/sshd_config.d/10-login.conf; then
  kill -s "$FAKE_SIGNAL" "$PPID"
fi
[ -z "${FAKE_SSHD_BROKEN:-}" ] || { echo "sshd: already broken" >&2; exit 255; }
if grep -qs CLASH "$FAKE_T"/vps/etc/ssh/sshd_config.d/*.conf; then
  [ -z "${FAKE_SLOW:-}" ] || sleep 2
  [ -z "${FAKE_FULL:-}" ] || touch "$FAKE_T/full"
  echo "sshd: clash" >&2
  exit 255
fi
FAKE

  cat > "$T/bin/caddy" <<'FAKE'
#!/usr/bin/env bash
echo "caddy $*" >> "$FAKE_T/calls.log"
[ "$1 $2 $3 $4" = "validate --adapter caddyfile --config" ] || exit 64
if grep -q BROKEN "$5"; then echo "Error: near 'Basic $(cat "$FAKE_T/credential")'" >&2; exit 1; fi
FAKE

  cat > "$T/bin/docker" <<'FAKE'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_T/calls.log"
[ "$1 $2 $3 $4 $5 $6" = "compose --env-file .env.production -f compose.prod.yaml -f" ] || exit 64
[ "$8" = config ] && [ -f .env.production ] && [ -f compose.prod.yaml ] || exit 64
[ "${9:-}" = -q ] || cat .env.production
if grep -q BROKEN "$7"; then echo "cannot parse near $(cat .env.production)" >&2; exit 1; fi
FAKE

  # Ubuntu's container image has no Python; there, a file that ends in } passes for JSON.
  cat > "$T/bin/python3" <<'FAKE'
#!/usr/bin/env bash
[ "$1 $2" = "-m json.tool" ] || exit 64
if real=$(PATH=/usr/local/bin:/usr/bin:/bin command -v python3); then exec "$real" "$@"; fi
[ "$(tail -c 2 "$3")" = "}" ] || { echo "Expecting value" >&2; exit 1; }
FAKE

  cat > "$T/bin/age" <<'FAKE'
#!/usr/bin/env bash
[ "$1 $2" = "-p -o" ] || exit 64
{ echo "age-encryption.org/v1"; base64; } > "$3"
[ -z "${FAKE_AGE_FAIL:-}" ] || exit 1
FAKE

  cat > "$T/bin/sudo" <<'FAKE'
#!/bin/sh
echo "sudo $*" >> "$FAKE_T/calls.log"
exit 64
FAKE
  chmod +x "$T"/bin/*
}

# put <file> <text>: writes a file, folders included.
put() { mkdir -p "$(dirname "$1")"; printf '%s\n' "$2" > "$1"; }
live() { printf '%s' "$T/vps$1"; }

finish_case() {
  [ -n "$CASE" ] || return 0
  if [ -z "$BAD" ]; then
    PASSED=$((PASSED + 1))
  else
    FAILED=$((FAILED + 1))
    echo "FAILED: $CASE$BAD"
    sed 's/^/    | /' "$T/output" 2> /dev/null | head -n 12
  fi
  rm -rf "$T"
}
fail() { BAD="$BAD
  - $*"; }

# One file of each kind, each on the VPS in an older version. The live files are 0644 root:root
# unless a case says otherwise.
new_case() {
  finish_case
  CASE=$1
  BAD=
  T=$(cd "$(mktemp -d)" && pwd -P)
  mkdir -p "$T"/{bin,home,tmp,repo/ops,vps/var/backups,vps/run}
  touch "$T/calls.log" "$T/owners" "$T/output"
  printf 'user:%s' "not-a-real-password" | base64 > "$T/credential"
  write_fakes
  [ ! -f "$OPS/apply.sh" ] || cp "$OPS/apply.sh" "$T/repo/ops/"
  cat > "$T/repo/ops/manifest" <<'MANIFEST'
# a comment

site|ops/site|/etc/caddy/Caddyfile|0644|root:root|caddy
stack|ops/stack.yaml|/srv/app/compose.vps.yaml|0600|deploy:deploy|compose
daemon|ops/daemon.json|/etc/docker/daemon.json|0644|root:root|json
tool|ops/tool.sh|/usr/local/bin/tool|0755|root:root|shell
job|ops/job|/etc/cron.d/job|0644|root:root|cron
login|ops/login.conf|/etc/ssh/sshd_config.d/10-login.conf|0644|root:root|sshd
rotate|ops/rotate|/etc/logrotate.d/app|0644|root:root|plain
MANIFEST
  put "$T/repo/ops/site" "new site"
  put "$T/repo/ops/stack.yaml" "services: {}"
  put "$T/repo/ops/daemon.json" '{"new": 1}'
  put "$T/repo/ops/tool.sh" "echo 'it is \$new \\ now'"
  put "$T/repo/ops/job" "1 1 * * * root new"
  put "$T/repo/ops/login.conf" "PasswordAuthentication no"
  put "$T/repo/ops/rotate" "new rotate"
  put "$(live /etc/caddy/Caddyfile)" "old site"
  put "$(live /srv/app/compose.vps.yaml)" "old: stack"
  put "$(live /srv/app/compose.prod.yaml)" "services: {}"
  put "$(live /srv/app/.env.production)" "DB_PASSWORD=RESOLVED-SECRET"
  put "$(live /etc/docker/daemon.json)" "{}"
  put "$(live /usr/local/bin/tool)" "echo old"
  put "$(live /etc/cron.d/job)" "1 1 * * * root old"
  put "$(live /etc/ssh/sshd_config.d/10-login.conf)" "PasswordAuthentication yes"
  put "$(live /etc/logrotate.d/app)" "old rotate"
}

# state: path, mode, owner and checksum of everything on the VPS, without the backups and the lock.
state() {
  (
    cd "$T/vps"
    find . \( -path ./var/backups/sparktal-ops -o -path ./run \) -prune -o -print | sort > "$T/paths"
    # The paths have no spaces, and there is always one.
    xargs ls -ldi < "$T/paths" | awk -v owners="$T/owners" '
      BEGIN { while ((getline line < owners) > 0) { split(line, f, " "); owner[f[1]] = f[2] } }
      { print $10, substr($2, 1, 10), ($1 in owner ? owner[$1] : "root:root") }' | sort
    find . -path ./var/backups/sparktal-ops -prune -o -path ./run -prune -o -type f -print | sort | xargs cksum
  )
}

# run <script> [args]: sets STATUS; its output, both streams, is in $T/output.
run() {
  local script=$1
  shift
  STATUS=0
  [ -n "${SAME_STATE:-}" ] || state > "$T/state-before" # one state for a row of runs
  FAKE_T="$T" HOME="$T/home" TMPDIR="$T/tmp" PATH="$T/bin:$PATH" \
    bash "$script" "$@" > "$T/stdout" 2> "$T/stderr" < /dev/null || STATUS=$?
  cat "$T/stdout" "$T/stderr" > "$T/output"
}
apply() { run "$T/repo/ops/apply.sh" "$@"; }

expect_status() { [ "$STATUS" -eq "$1" ] || fail "exit $STATUS, expected $1"; }
expect_output() { grep -qF -e "$1" "$T/output" || fail "the output lacks: $1"; }
expect_no_output() { ! grep -qF -e "$1" "$T/output" || fail "the output has: $1"; }
expect_silence() { [ ! -s "$T/output" ] || fail "there is output"; }
expect_no_stdout() { [ ! -s "$T/stdout" ] || fail "there is output on stdout"; }
expect_no_ssh() { ! grep -q '^ssh' "$T/calls.log" || fail "ssh was called"; }
expect_call() { grep -qF -e "$1" "$T/calls.log" || fail "no call: $1"; }
expect_live() { [ "$(cat "$(live "$1")" 2> /dev/null)" = "$2" ] || fail "$1 is not: $2"; }
# The last run changed no content, mode or owner on the VPS and left nothing behind. Backups are allowed.
expect_vps_untouched() {
  state > "$T/state-after"
  diff "$T/state-before" "$T/state-after" > "$T/changes" || fail "the VPS changed: $(cat "$T/changes")"
}
expect_no_leftovers() {
  local left
  left=$(find "$T/tmp" -mindepth 1; find "$T/vps" -name '*.dpkg-new*' -o -name '*.partial')
  [ -z "$left" ] || fail "left behind: $left"
}
expect_mode() { # <file> <rwx string>
  local mode
  # shellcheck disable=SC2012  # one known file, and only its mode
  mode=$(ls -ld "$1" 2> /dev/null | cut -c1-10) || true
  [ "$mode" = "$2" ] || fail "$1 has mode $mode, expected $2"
}
expect_owner() { # <VPS path> <owner:group>
  local inode
  # shellcheck disable=SC2012  # one known file, and only its inode
  inode=$(ls -i "$(live "$1")" 2> /dev/null | awk '{print $1}') || true
  [ "$(awk -v i="$inode" '$1 == i {o = $2} END {print o}' "$T/owners")" = "$2" ] || fail "$1 does not belong to $2"
}
backups() { find "$T/vps/var/backups" -type f; }
manifest_line() { printf '%s\n' "$1" >> "$T/repo/ops/manifest"; }

# --- diff ---

new_case "diff: every file equal gives no output and exit 0"
apply push site stack daemon tool job login rotate
expect_status 0
apply diff
expect_status 0
expect_no_stdout
expect_output "compared 7 of 7 files"
expect_no_leftovers
apply diff site
expect_status 0
expect_silence

new_case "diff: without ids it says how many files it compared, also when the connection is lost"
FAKE_DROP=before apply diff
expect_status 2
expect_output "compared 0 of 7 files"

new_case "diff: a changed file gives a unified diff, live to repository, and exit 1"
apply diff site
expect_status 1
expect_output "-old site"
expect_output "+new site"
expect_output "--- live: /etc/caddy/Caddyfile"
expect_output "+++ repository: ops/site"
expect_vps_untouched
expect_no_leftovers

new_case "diff: without ids it looks at every file"
apply diff
expect_status 1
for text in "new site" "services: {}" '{"new": 1}' "echo 'it is" "1 1 * * * root new" "PasswordAuthentication no" "new rotate"; do
  expect_output "+$text"
done

new_case "diff: a missing last newline is a difference"
printf 'new site' > "$(live /etc/caddy/Caddyfile)"
apply diff site
expect_status 1

new_case "diff: a file that is not on the server"
rm "$(live /etc/caddy/Caddyfile)"
apply diff site
expect_status 1
expect_output "not on the server"
expect_output "+new site"

new_case "diff: another mode or owner is a difference"
put "$(live /etc/caddy/Caddyfile)" "new site"
chmod 666 "$(live /etc/caddy/Caddyfile)"
apply diff site
expect_status 1
expect_output "666 root:root on the server, 644 root:root in the manifest"

new_case "diff: a link in place of the file is not followed"
rm "$(live /etc/caddy/Caddyfile)"
ln -s "$T/repo/ops/site" "$(live /etc/caddy/Caddyfile)"
apply diff site
expect_status 2
expect_output "not a regular file"

for drop in before after; do
  new_case "diff: a dropped connection ($drop) is never 'no difference'"
  apply push site
  FAKE_DROP=$drop apply diff site
  expect_status 2
  expect_output "could not look at site"
done

new_case "diff: a dropped connection stops the comparison and names what was not looked at"
FAKE_DROP=before apply diff site tool
expect_status 2
expect_output "could not look at site tool"

new_case "diff: a file that cannot be read is never 'no difference', and the others are still compared"
apply push site
FAKE_FAIL='cat' apply diff site
expect_status 2
expect_output "could not look at site"

new_case "diff: an incomplete answer is never a result"
apply push site
FAKE_TRUNCATE=1 apply diff site
expect_status 2
expect_output "could not look at site"

new_case "diff: could not look (2) wins over a difference (1)"
rm "$(live /etc/caddy/Caddyfile)"
mkdir "$(live /etc/caddy/Caddyfile)"
apply diff site tool
expect_status 2
expect_output "+echo 'it is"

new_case "diff: an unknown id is refused before any connection"
apply diff site nonsense
expect_status 2
expect_output "unknown id: nonsense"
expect_no_ssh

new_case "two ids in one word are refused"
for command in diff push; do
  apply "$command" "site stack"
  expect_status 2
  expect_output "unknown id: site stack"
done
apply diff ""
expect_status 2
expect_no_ssh

# --- diff and secrets ---

secret_case() { # <name> <live line>
  new_case "diff: a live file with $1 is compared, not shown"
  put "$(live /etc/caddy/Caddyfile)" "old site
$2"
  apply diff site
  expect_status 1
  expect_output "line 2"
  expect_no_output "$2"
  expect_no_output "old site"
  expect_no_leftovers
}
secret_case "the password of a gate" "  not header Authorization \"Basic $(printf 'u:%s' some-password | base64)\""
secret_case "a bcrypt hash" "  admin \$2a\$14\$abcdefghijklmnopqrstuv"
secret_case "a password" "  DB_PASSWORD: hunter2"
secret_case "a password under a short name" "      - DB_PASS=hunter2"
secret_case "an access key" "S3_ACCESS_KEY_ID='abc'"
secret_case "a password in an address" "url https://user:pw@example.com/"
secret_case "a Redis password" "command: redis-server --requirepass hunter2"
secret_case "a heartbeat address" "curl https://ping.example.com/0f1c2d3e-aaaa-bbbb-cccc-1234567890ab"
secret_case "a password that starts with a dollar sign" "REDIS_PASSWORD=\$tr0ngpass"
secret_case "a password behind a variable name" "REDIS_PASSWORD=\$S3cret"
secret_case "a default password" "  DB_PASSWORD: \${DB_PASSWORD:-hunter2}"
secret_case "a second password in a line" "PASSWORD=\$DB_PASSWORD TOKEN=abc"
secret_case "a password after a space" "masterauth hunter2"
secret_case "a password option" "mysqldump --password hunter2"
secret_case "a curl user" "curl -u admin:hunter2 https://example.com"
secret_case "a long curl user" "curl --user=admin:hunter2 https://example.com"
secret_case "a bearer token" "header Authorization \"Bearer abc\""
secret_case "a key with a hyphen" "api-key: abc"
secret_case "a token in an address" "url https://abc@example.com/"
secret_case "a short heartbeat address" "WATCHDOG_HEARTBEAT_URL=https://example.com/abc"
secret_case "a private key" "-----BEGIN PRIVATE KEY-----"

new_case "diff: a reference to a variable is no secret"
put "$(live /etc/caddy/Caddyfile)" "password=\$DB_PASSWORD
password: \"\${DB_PASSWORD}\"
SECRET_KEY="
apply diff site
expect_status 1
expect_output "-password=\$DB_PASSWORD"

new_case "a template that holds a credential is refused before any connection"
put "$T/repo/ops/site" "Basic $(printf 'u:%s' some-password | base64)"
for command in diff push; do
  apply "$command" site
  expect_status 2
  expect_output "looks like a secret"
  expect_no_output "Basic"
done
expect_no_ssh

for path in /srv/app/.env.production /root/.config/sparktal-backup.env /etc/caddy/auth-admin.caddy \
  /etc/caddy/origin-ca/key.pem /home/deploy/.ssh/id_ed25519; do
  new_case "the manifest may not name $path"
  manifest_line "bad|ops/site|$path|0600|root:root|plain"
  apply diff site
  expect_status 2
  expect_output "holds secrets"
  expect_no_ssh
done

# --- the manifest ---

manifest_case() { # <name> <line>
  new_case "the manifest: $1 is refused before any connection"
  manifest_line "$2"
  apply diff site
  expect_status 2
  expect_output "manifest"
  expect_no_ssh
}
manifest_case "a path with a space" "bad|ops/site|/etc/a b|0644|root:root|plain"
manifest_case "a path with a command" "bad|ops/site|/etc/a;reboot|0644|root:root|plain"
manifest_case "a relative path" "bad|ops/site|etc/a|0644|root:root|plain"
manifest_case "a path with .." "bad|ops/site|/etc/../root/a|0644|root:root|plain"
manifest_case "a repository path with .." "bad|../site|/etc/a|0644|root:root|plain"
manifest_case "an unknown kind" "bad|ops/site|/etc/a|0644|root:root|yaml"
manifest_case "a bad mode" "bad|ops/site|/etc/a|644|root:root|plain"
manifest_case "a missing group" "bad|ops/site|/etc/a|0644|root|plain"
manifest_case "a missing field" "bad|ops/site|/etc/a|0644|root:root"
manifest_case "an extra field" "bad|ops/site|/etc/a|0644|root:root|plain|x"
manifest_case "an id used twice" "site|ops/site|/etc/a|0644|root:root|plain"
manifest_case "a VPS path used twice" "bad|ops/site|/etc/caddy/Caddyfile|0644|root:root|plain"
manifest_case "a repository file that is missing" "bad|ops/none|/etc/a|0644|root:root|plain"

for kind in missing "a folder" empty "only comments"; do
  new_case "the manifest: $kind is an error, not 'no difference'"
  rm "$T/repo/ops/manifest"
  case "$kind" in
    "a folder") mkdir "$T/repo/ops/manifest" ;;
    empty) : > "$T/repo/ops/manifest" ;;
    "only comments") printf '# a comment\n\n' > "$T/repo/ops/manifest" ;;
  esac
  for arguments in diff "push site"; do
    # shellcheck disable=SC2086  # split on purpose
    apply $arguments
    expect_status 2
    expect_output "the manifest $T/repo/ops/manifest"
  done
  expect_no_ssh
done

if [ "$(id -u)" -ne 0 ]; then # root reads every file
  new_case "the manifest: an unreadable one is an error"
  chmod 000 "$T/repo/ops/manifest"
  apply diff
  expect_status 2
  expect_output "the manifest $T/repo/ops/manifest"
fi

new_case "a link to the script, or to its folder, finds the same manifest"
mkdir "$T/elsewhere"
ln -s ../repo/ops/apply.sh "$T/elsewhere/first"
ln -s "$T/elsewhere/first" "$T/elsewhere/second"
ln -s "$T/repo/ops" "$T/elsewhere/folder"
for script in second folder/apply.sh; do
  run "$T/elsewhere/$script" diff site
  expect_status 1
  expect_output "+new site"
done

new_case "the manifest: an empty repository file is refused"
: > "$T/repo/ops/site"
apply push site
expect_status 2
expect_no_ssh

# --- push ---

push_case() { # <id> <VPS path> <text> <mode> <owner> <backup text>
  new_case "push: $1 is backed up, installed with its mode and owner, and can be put back"
  apply push "$1"
  expect_status 0
  expect_live "$2" "$3"
  expect_mode "$(live "$2")" "$4"
  expect_owner "$2" "$5"
  local backup; backup=$(backups)
  case "$backup" in
    "$T/vps/var/backups/sparktal-ops$2.bak-20"*) ;;
    *) fail "the backup is at: $backup" ;;
  esac
  [ "$(cat "$backup")" = "$6" ] || fail "the backup is not the old file"
  expect_mode "$backup" -rw-r--r--
  expect_mode "$T/vps/var/backups/sparktal-ops" drwx------
  local check=
  [ "$1" != login ] || check=" && sudo sshd -t"
  grep -qxF "rollback: sudo cp -p ${backup#"$T/vps"} $2.dpkg-new && sudo mv -f $2.dpkg-new $2$check" "$T/output" \
    || fail "the rollback is another one"
  # Run what was printed, on the fake VPS.
  local undo
  undo=$(sed -n 's/^rollback: //p' "$T/output" | sed -E "s#sudo ##g; s# /# $T/vps/#g")
  FAKE_T=$T PATH="$T/bin:$PATH" bash -c "$undo" || fail "the rollback does not run"
  expect_live "$2" "$6"
  expect_mode "$(live "$2")" -rw-r--r--
  expect_no_leftovers
}
push_case site /etc/caddy/Caddyfile "new site" -rw-r--r-- root:root "old site"
expect_call "caddy validate --adapter caddyfile --config $T/vps/etc/caddy/.Caddyfile."
push_case stack /srv/app/compose.vps.yaml "services: {}" -rw------- deploy:deploy "old: stack"
expect_call "docker compose --env-file .env.production -f compose.prod.yaml -f $T/vps/srv/app/.compose.vps.yaml."
expect_no_output "RESOLVED-SECRET"
push_case tool /usr/local/bin/tool "echo 'it is \$new \\ now'" -rwxr-xr-x root:root "echo old"
push_case job /etc/cron.d/job "1 1 * * * root new" -rw-r--r-- root:root "1 1 * * * root old"
push_case login /etc/ssh/sshd_config.d/10-login.conf "PasswordAuthentication no" -rw-r--r-- root:root "PasswordAuthentication yes"
expect_call "sshd -t -f $T/vps/etc/ssh/sshd_config.d/.10-login.conf."
grep -qx "sshd -t" "$T/calls.log" || fail "the whole SSH configuration was not checked"
push_case rotate /etc/logrotate.d/app "new rotate" -rw-r--r-- root:root "old rotate"
push_case daemon /etc/docker/daemon.json '{"new": 1}' -rw-r--r-- root:root "{}"

new_case "push: a file that was not there; the rollback removes it"
rm "$(live /etc/logrotate.d/app)"
apply push rotate
expect_status 0
expect_live /etc/logrotate.d/app "new rotate"
expect_output "rollback: sudo rm /etc/logrotate.d/app"
[ -z "$(backups)" ] || fail "there is a backup"

new_case "push: an equal file is left alone, without another backup"
apply push site
rm -r "$T/vps/var/backups/sparktal-ops"
apply push site
expect_status 0
expect_output "nothing to do"
[ -z "$(backups)" ] || fail "there is a backup"

new_case "push: only the mode differs"
put "$(live /etc/caddy/Caddyfile)" "new site"
chmod 666 "$(live /etc/caddy/Caddyfile)"
apply push site
expect_status 0
expect_mode "$(live /etc/caddy/Caddyfile)" -rw-r--r--

invalid_case() { # <id> <repo file> <text>
  new_case "push: an invalid $1 leaves the live file as it was"
  printf '%b' "$3" > "$T/repo/ops/$2"
  apply push "$1"
  expect_status 1
  expect_output "$1 was not installed"
  expect_no_output "rollback:"
  expect_vps_untouched
  expect_no_leftovers
}
invalid_case site site 'BROKEN\n'
expect_no_output "$(cat "$T/credential")"
invalid_case stack stack.yaml 'BROKEN\n'
expect_no_output "RESOLVED-SECRET"
invalid_case tool tool.sh 'if true; then\n'
invalid_case job job '1 1 * * * root no newline'
invalid_case login login.conf 'BROKEN\n'
invalid_case daemon daemon.json '{"new": \n'

new_case "push: sshd refuses the whole configuration, so the old file comes back"
put "$T/repo/ops/login.conf" "CLASH"
apply push login
expect_status 1
grep -qx "sshd -t" "$T/calls.log" || fail "the whole SSH configuration was not checked"
expect_output "login was not installed"
expect_vps_untouched
expect_no_leftovers

new_case "push: the old sshd file comes back with its own mode and owner"
put "$T/repo/ops/login.conf" "CLASH"
chmod 640 "$(live /etc/ssh/sshd_config.d/10-login.conf)"
PATH="$T/bin:$PATH" FAKE_T=$T chown -- daemon:games "$(live /etc/ssh/sshd_config.d/10-login.conf)"
apply push login
expect_status 1
expect_vps_untouched
expect_mode "$(live /etc/ssh/sshd_config.d/10-login.conf)" -rw-r-----
expect_owner /etc/ssh/sshd_config.d/10-login.conf daemon:games
expect_no_leftovers

new_case "push: the old sshd file comes back also when the disk is full"
put "$T/repo/ops/login.conf" "CLASH"
FAKE_FULL=1 apply push login
[ -e "$T/full" ] || fail "sshd did not see the new file"
expect_status 1
expect_vps_untouched
expect_no_leftovers

new_case "push: without a second name for the old sshd file nothing is replaced"
FAKE_FAIL='ln' apply push login
expect_status 1
expect_output "login was not installed"
expect_vps_untouched
expect_no_leftovers

new_case "push: two pushes of the same sshd file do not cross"
put "$T/repo/ops/login.conf" "CLASH"
(FAKE_SLOW=1 FAKE_T="$T" HOME="$T/home" TMPDIR="$T/tmp" PATH="$T/bin:$PATH" FAKE_STAMP=first \
  bash "$T/repo/ops/apply.sh" push login > "$T/first" 2>&1 || echo "exit $?" >> "$T/first") < /dev/null &
for _ in $(seq 1 50); do
  ! grep -q CLASH "$(live /etc/ssh/sshd_config.d/10-login.conf)" 2> /dev/null || break
  sleep 0.1
done
put "$T/repo/ops/login.conf" "PasswordAuthentication no"
apply push login
wait
expect_status 0
grep -qx "exit 1" "$T/first" || fail "the first push ended with: $(cat "$T/first")"
expect_live /etc/ssh/sshd_config.d/10-login.conf "PasswordAuthentication no"
for backup in $(backups); do
  [ "$(cat "$backup")" = "PasswordAuthentication yes" ] || fail "a backup holds: $(cat "$backup")"
done
expect_no_leftovers

new_case "push: a lock that stays taken is an answer, not a wait"
(exec 9>> "$T/vps/run/sparktal-apply.lock"; FAKE_LOCK_WAIT=0 "$T/bin/flock" -w 0 9 && touch "$T/held"; exec sleep 30) > /dev/null 2>&1 &
holder=$!
for _ in $(seq 1 50); do [ ! -e "$T/held" ] || break; sleep 0.1; done
FAKE_LOCK_WAIT=1 apply push site
kill "$holder"
wait "$holder" 2> /dev/null || true
expect_status 1
expect_output "another push is running on the server"
expect_vps_untouched
[ -z "$(backups)" ] || fail "there is a backup"

new_case "push: a temporary file that is there already is not shared"
put "$(live /etc/caddy/.Caddyfile.now.dpkg-new)" "of another run"
FAKE_STAMP=now apply push site
expect_status 1
expect_output "could not create"
expect_vps_untouched

new_case "push: a backup that is not complete is no backup"
FAKE_HALF=1 apply push site
expect_status 1
expect_output "could not back up"
expect_vps_untouched
[ -z "$(find "$T/vps/var/backups" -type f)" ] || fail "left behind: $(find "$T/vps/var/backups" -type f)"

new_case "push: a backup of the same second is kept"
put "$T/vps/var/backups/sparktal-ops/etc/caddy/Caddyfile.bak-now" "older"
FAKE_STAMP=now apply push site
expect_status 1
[ "$(cat "$(backups)")" = older ] || fail "the backup was overwritten"
expect_vps_untouched

new_case "push: sshd refuses a file that was not there, so it is removed again"
rm "$(live /etc/ssh/sshd_config.d/10-login.conf)"
put "$T/repo/ops/login.conf" "CLASH"
apply push login
expect_status 1
expect_vps_untouched

new_case "push: sshd refuses the file while the connection is gone: the old file comes back"
put "$T/repo/ops/login.conf" "CLASH"
FAKE_DROP=output apply push login
expect_status 3
expect_vps_untouched
expect_no_leftovers

for signal in HUP PIPE; do
  new_case "push: SIG$signal, which a lost connection can send, does not stop it halfway"
  FAKE_SIGNAL=$signal apply push login
  expect_status 0
  expect_live /etc/ssh/sshd_config.d/10-login.conf "PasswordAuthentication no"
done

new_case "push: an SSH configuration that is invalid already is not touched"
FAKE_SSHD_BROKEN=1 apply push login
expect_status 1
expect_output "already invalid"
expect_vps_untouched

for command in cp mv chown; do
  new_case "push: $command fails on the VPS: the live file stays as it was"
  FAKE_FAIL=$command apply push site
  expect_status 1
  expect_output "site was not installed"
  expect_vps_untouched
  expect_no_leftovers
done

new_case "push: the connection fails before anything runs"
FAKE_DROP=before apply push site
expect_status 3
expect_output "ops/apply.sh diff site"
expect_no_output "rollback:"
expect_vps_untouched

new_case "push: the connection is lost after the installation: unknown, with the place of the backup"
FAKE_DROP=after apply push site tool
expect_status 3
expect_output "unknown"
expect_output "/var/backups/sparktal-ops/etc/caddy/Caddyfile.bak-20"
expect_output "not pushed: tool"
expect_live /usr/local/bin/tool "echo old"

new_case "push: the VPS cannot write its answer: the file is whole, old or new"
FAKE_DROP=output apply push site
expect_status 3
expect_live /etc/caddy/Caddyfile "new site"
expect_no_leftovers

# The number of lines depends on the script, so count them first.
new_case "push: an upload that stops anywhere leaves the live file as it was"
apply push site
total=$(wc -l < "$T/script" || echo 0)
[ "$total" -gt 30 ] || fail "the script has only $total lines"
put "$(live /etc/caddy/Caddyfile)" "old site"
rm -r "$T/vps/var/backups/sparktal-ops"
state > "$T/state-before"
for ((line = 0; line < total - 1; line++)); do
  SAME_STATE=1 FAKE_CUT=$line apply push site
  expect_status 3
  expect_vps_untouched
  [ ! -e "$T/vps/var/backups/sparktal-ops" ] || fail "something ran after a cut in line $line"
  [ -z "$BAD" ] || break
done

new_case "push: it stops at the first file that fails, and says what was not pushed"
put "$T/repo/ops/site" "BROKEN"
apply push rotate site tool job
expect_status 1
expect_live /etc/logrotate.d/app "new rotate"
expect_live /usr/local/bin/tool "echo old"
expect_output "not pushed: site tool job"

new_case "push: an unknown id is refused before anything is installed"
apply push site nonsense
expect_status 2
expect_output "unknown id: nonsense"
expect_no_ssh

new_case "push: a folder that is not on the server is not created"
rm -r "$(live /etc/docker)"
apply push daemon
expect_status 1
expect_output "no folder"
expect_vps_untouched

new_case "push: a link in place of the file is refused"
rm "$(live /etc/caddy/Caddyfile)"
ln -s /etc/hosts "$(live /etc/caddy/Caddyfile)"
apply push site
expect_status 1
expect_output "not a regular file"
[ -L "$(live /etc/caddy/Caddyfile)" ] || fail "the link is gone"

new_case "usage: no command, an unknown one and push without ids"
for arguments in "" "install site" "push"; do
  # shellcheck disable=SC2086  # split on purpose
  apply $arguments
  expect_status 2
  expect_output "usage:"
done
expect_no_ssh

# --- the repository's own manifest ---

new_case "every file of the real manifest installs on an empty server and is then equal"
rm -rf "$T/vps"
mkdir -p "$T/vps/var/backups" "$T/vps/run"
ids=
while IFS='|' read -r id _ dest _; do
  case "$id" in '' | '#'*) continue ;; esac
  ids="$ids $id"
  mkdir -p "$(dirname "$(live "$dest")")"
done < "$OPS/manifest"
# shellcheck disable=SC2086  # one id per word
run "$OPS/apply.sh" push $ids
expect_status 0
run "$OPS/apply.sh" diff
expect_status 0
expect_no_stdout
for id in backup-script restore-script cron-backup cron-restore watchdog cron-watchdog cron-cf-ips \
  cf-ips-script daemon-json logrotate sshd-password sshd-root; do
  case "$ids " in *" $id "*) ;; *) fail "the manifest lacks $id" ;; esac
done

# --- env-escrow.sh ---

ESCROW_FILES="srv/sparktal/sparktal-be/.env.production srv/sparktal/sparktal-fe/.env.production
  srv/sparktal-stg/sparktal-be/.env.production srv/sparktal-stg/sparktal-fe/.env.production
  root/.config/sparktal-backup.env root/.config/sparktal-monitor.env
  etc/caddy/auth-admin.caddy etc/caddy/auth-staging.caddy"
escrow_vps() { local file; for file in $ESCROW_FILES; do put "$T/vps/$file" "SECRET in $file"; done; }
escrow_archives() { find "$T/home" -type f; }

new_case "escrow: every file ends up in one encrypted archive, and nowhere else"
escrow_vps
run "$OPS/env-escrow.sh"
expect_status 0
expect_no_output "SECRET"
archive=$(escrow_archives)
case "$archive" in "$T/home/sparktal-secrets/sparktal-env-20"*.tar.gz.age) ;; *) fail "the archive is: $archive" ;; esac
expect_output "8 of 8 files are in the archive"
expect_mode "$archive" -rw-------
expect_mode "$T/home/sparktal-secrets" drwx------
# shellcheck disable=SC2086  # one file per word
[ "$(tail -n +2 "$archive" | base64 -d | tar -tzf - | sort)" = "$(printf '%s\n' $ESCROW_FILES | sort)" ] \
  || fail "the archive has other files"
expect_no_leftovers

new_case "escrow: a second archive on the same day does not replace the first"
escrow_vps
run "$OPS/env-escrow.sh"
run "$OPS/env-escrow.sh"
expect_status 0
[ "$(escrow_archives | wc -l)" -eq 2 ] || fail "there are not two archives"

new_case "escrow: files that are missing, empty or a link are named, after everything else"
escrow_vps
rm "$T/vps/etc/caddy/auth-admin.caddy" "$T/vps/root/.config/sparktal-monitor.env"
: > "$T/vps/etc/caddy/auth-staging.caddy"
ln -s sparktal-backup.env "$T/vps/root/.config/sparktal-monitor.env"
run "$OPS/env-escrow.sh"
expect_status 0
expect_output "NOT in the archive, not on the server: /etc/caddy/auth-admin.caddy"
expect_output "NOT in the archive, empty: /etc/caddy/auth-staging.caddy"
expect_output "NOT in the archive, a link: /root/.config/sparktal-monitor.env"
expect_output "5 of 8 files are in the archive"
tail -n +2 "$(escrow_archives)" | base64 -d | tar -tzf - > "$T/list"
[ "$(wc -l < "$T/list")" -eq 5 ] || fail "the archive has: $(cat "$T/list")"
expect_no_leftovers

new_case "escrow: without any .env.production there is no archive"
escrow_vps
rm "$T/vps"/srv/sparktal*/sparktal-fe/.env.production
for file in "$T/vps"/srv/sparktal*/sparktal-be/.env.production; do : > "$file"; done
run "$OPS/env-escrow.sh"
expect_status 1
expect_output "no .env.production"
expect_output "NOT in the archive, empty: /srv/sparktal/sparktal-be/.env.production"
[ -z "$(escrow_archives)" ] || fail "there is an archive"
expect_no_leftovers

new_case "escrow: no file at all is a failure"
run "$OPS/env-escrow.sh"
expect_status 1
[ -z "$(escrow_archives)" ] || fail "there is an archive"

for drop in before after; do
  new_case "escrow: a dropped connection ($drop) leaves no archive that looks complete"
  escrow_vps
  FAKE_DROP=$drop run "$OPS/env-escrow.sh"
  expect_status 1
  [ -z "$(escrow_archives)" ] || fail "there is an archive"
done

new_case "escrow: a failing age leaves no archive"
escrow_vps
FAKE_AGE_FAIL=1 run "$OPS/env-escrow.sh"
expect_status 1
[ -z "$(escrow_archives)" ] || fail "there is an archive"

# --- bootstrap.sh ---

new_case "bootstrap: a dry run only prints, with the manual steps in their order"
run "$OPS/bootstrap.sh" --dry-run
expect_status 0
for text in get.docker.com caddy-stable rclone fail2ban unattended-upgrades logrotate "usermod -aG sudo,docker deploy" \
  /srv/sparktal-stg /var/backups/sparktal-ops "docker network create sparktal-edge" "docker network create sparktal-stg-edge"; do
  expect_output "$text"
done
order=$(grep -oE '^ *[0-9]+\. [A-Za-z]+( [A-Za-z]+)?' "$T/output" | sed 's/^ *//' | tr '\n' ';') || true
[ "$order" = "1. SSH key;2. DNS;3. Origin CA;4. GitHub deploy;5. Env files;6. Cloudflare allow;7. The other;8. First deploy;9. Restore;" ] \
  || fail "the manual steps are: $order"
[ ! -s "$T/calls.log" ] || fail "something was run: $(cat "$T/calls.log")"

new_case "bootstrap: an unknown option runs nothing"
run "$OPS/bootstrap.sh" --dryrun
expect_status 2
expect_output "usage:"

finish_case
T=
echo "$PASSED cases passed, $FAILED failed"
[ "$FAILED" -eq 0 ]
