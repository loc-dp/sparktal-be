#!/usr/bin/env bash
# Prepares a fresh Ubuntu 24.04 VPS for Sparktal: packages, the deploy user, folders and networks. Then
# it prints what has to be done by hand. Copy it to the VPS and run it there as root:
#
#   bash bootstrap.sh --dry-run    print every command, run none
#   bash bootstrap.sh
#
# It can be run again after a failure. It refuses a server that already has a Sparktal checkout.
set -euo pipefail

die() { echo "bootstrap: $*" >&2; exit 1; }

dry_run=no
case "$#:${1:-}" in
  0:) ;;
  1:--dry-run) dry_run=yes ;;
  *) echo "usage: bash bootstrap.sh [--dry-run]" >&2; exit 2 ;;
esac

# step <command>: prints a command, and runs exactly that text unless this is a dry run.
step() {
  printf '+ %s\n' "$1"
  [ "$dry_run" = yes ] || bash -euo pipefail -c "$1" < /dev/null
}

if [ "$dry_run" = no ]; then
  [ "$(id -u)" -eq 0 ] || die "run it as root"
  { grep -qx 'ID=ubuntu' /etc/os-release && grep -qx 'VERSION_ID="24.04"' /etc/os-release; } \
    || die "this is not Ubuntu 24.04"
  for checkout in /srv/sparktal/sparktal-be /srv/sparktal-stg/sparktal-be; do
    [ ! -e "$checkout" ] || die "$checkout exists: this is not a fresh server"
  done
fi
export DEBIAN_FRONTEND=noninteractive

echo "# Packages. cron runs ops/cron, git the checkouts, python3 checks JSON for ops/apply.sh."
step 'apt-get update'
step 'apt-get install -y ca-certificates curl gnupg debian-keyring debian-archive-keyring apt-transport-https'
step 'apt-get install -y rclone fail2ban unattended-upgrades logrotate cron git python3'

echo "# Docker, unless it is there. The script is downloaded whole before it runs."
step 'command -v docker > /dev/null || { curl -fsSL https://get.docker.com -o /root/get-docker.sh && sh /root/get-docker.sh; }'

echo "# Caddy from its own repository (https://caddyserver.com/docs/install)."
step "curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg"
step "curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' -o /etc/apt/sources.list.d/caddy-stable.list"
step 'chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list'
step 'apt-get update'
step 'apt-get install -y caddy'

echo "# The user that deploys. It has no password, so sudo must not ask for one."
step 'id deploy > /dev/null 2>&1 || adduser --disabled-password --gecos "" deploy'
step 'usermod -aG sudo,docker deploy'
step 'echo "deploy ALL=(ALL) NOPASSWD:ALL" > /root/sudoers-deploy && visudo -cf /root/sudoers-deploy && install -m 0440 /root/sudoers-deploy /etc/sudoers.d/90-deploy'
step 'install -d -m 0700 -o deploy -g deploy /home/deploy/.ssh'

echo "# Folders."
step 'install -d -m 0755 -o deploy -g deploy /srv/sparktal /srv/sparktal-stg'
step 'install -d -m 0700 /var/backups/sparktal-ops /root/.config'
step 'install -d -m 0755 /etc/docker'

echo "# Docker networks between web and API, one per stack: staging must not reach production."
step 'docker network inspect sparktal-edge > /dev/null 2>&1 || docker network create sparktal-edge'
step 'docker network inspect sparktal-stg-edge > /dev/null 2>&1 || docker network create sparktal-stg-edge'

cat <<'MANUAL'

By hand, in this order. "Mac" means the sparktal-be checkout there, with DEPLOY_HOST=deploy@<new address>
set for ops/apply.sh and for the deploy scripts of both repositories.

 1. SSH key: put the Mac's public key into /home/deploy/.ssh/authorized_keys (owner deploy, mode 0600).
    Then check from the Mac, in a second window: ssh deploy@<new address> sudo -n true
    Do not go on before that works: step 7 closes the ways in for root and for passwords.
 2. DNS: point app, api and stg-app at the new address in Cloudflare, proxied. The site is down
    until step 8 is done.
 3. Origin CA certificates: make new ones in Cloudflare (SSL/TLS, Origin Server) for app and api, and one
    for stg-app. Files: /etc/caddy/origin-ca/{cert,key,stg-cert,stg-key}.pem, root:caddy, mode 0640.
 4. GitHub deploy keys and clones: one read-only key per repository in /home/deploy/.ssh, with the host names
    github-be and github-fe. As deploy, clone both repositories into /srv/sparktal and /srv/sparktal-stg.
 5. Env files and Caddy auth snippets, from the archive of ops/env-escrow.sh. Mac:
    age -d <file> | ssh deploy@<new address> sudo tar -xz -C /
    Then check owners and modes: four .env.production (deploy:deploy, 0600), two files in
    /root/.config (root:root, 0600), /etc/caddy/auth-*.caddy (root:caddy, 0640).
 6. Cloudflare allow-list: Mac: ops/apply.sh push cf-ips-script
    VPS: sudo /usr/local/bin/update-cloudflare-ips   (writes the file that the Caddyfile imports)
 7. The other files: Mac: ops/apply.sh push <every other id of ops/manifest>, the two sshd ones last and with
    an SSH session open. Then restart Docker and reload Caddy and ssh (ops/README.md), and
    log in from a new window before closing the old one.
 8. First deploy: Mac: scripts/deploy.sh in sparktal-be, then in sparktal-fe.
 9. Restore: VPS: sudo sparktal-restore.sh list, fetch the newest dump and restore it, and the uploads if
    their bucket is lost too. Then run sudo sparktal-backup.sh once and look at its log.
MANUAL
