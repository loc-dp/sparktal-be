# ops: the server's configuration

What is installed on the VPS outside Docker images, and the scripts that install it. Nothing here
is part of the application: neither the image nor the app reads this folder.

**As of 2026-12-29 nothing here is installed on the VPS yet.** The order of installation and who has to agree are in
`DEPLOY-VPSDIME.md` §15.4 (outside this repository, in the parent folder). Production's only backup is still the weekly one.

**The drift rule:** `ops/apply.sh diff` must show no difference: exit 0, and only the line
`apply: compared <n> of <n> files`. When it shows one, either commit
the live change here or push the file from here. Do not leave the two different, and do not edit a file on
the server without one of the two.

| Path | What it is |
|---|---|
| `RUNBOOK-PROD.md` | What to do when production is down, in Vietnamese: today's steps and the ones after the installation |
| `manifest` | Which file goes where, with mode, owner and kind |
| `apply.sh` | Compares the VPS with this folder and installs files from it |
| `bootstrap.sh` | Prepares a fresh Ubuntu 24.04 VPS, then prints the steps that are done by hand |
| `env-escrow.sh` | Encrypted copy of the settings and passwords, run by the owner |
| `backup/`, `monitor/` | The nightly backup, the restore and its drill, the watchdog |
| `cron/`, `logrotate/` | Schedules of these jobs, rotation of their logs |
| `docker/daemon.json`, `sshd/` | Docker's log limits, SSH with keys only and not as root |
| `test_apply.sh`, `*/test_*.sh` | Tests with stand-ins: no network, no server |

## The manifest

One line per file; `#` starts a comment line:

```
id|repo path relative to sparktal-be|VPS path|mode|owner:group|kind
```

The kind decides how `push` checks a file on the VPS before it replaces the live one:

| Kind | Check |
|---|---|
| `caddy` | `caddy validate` |
| `compose` | `docker compose … config -q` with the stack's own `compose.prod.yaml` and `.env.production`, in the folder of the VPS path. Its messages can quote that env file, so they are not printed |
| `json` | `python3 -m json.tool` |
| `shell` | `bash -n` |
| `cron` | the last line ends with a newline, or cron ignores it |
| `sshd` | the file alone, then the whole configuration once it is in place; if that fails, the old file comes back |
| `plain` | none |

**No secrets.** `diff` prints files, and git keeps them. A path that is known to hold secrets (`.env*`,
`/root`, `auth-*.caddy`, keys) and a template with a credential in it are refused. When a line that
exists only on the server may hold a secret, `diff` names the line number and does not show the file. When
in doubt it hides, so sometimes a harmless file has to be read on the server. That check is a net, not a proof:
never put a file with a secret in the manifest.

## Using it

```bash
ops/apply.sh diff                 # everything
ops/apply.sh diff logrotate       # one file
ops/apply.sh push logrotate       # check, back up, replace; prints the rollback command
```

`DEPLOY_HOST` and `DEPLOY_SSH_KEY` point it at another box, as in `scripts/deploy.sh`. Backups are in
`/var/backups/sparktal-ops/<VPS path>.bak-<time>`. `diff` ends with 0 (equal), 1 (different) or 2 (it could not
look, which says nothing about the files). `push` ends with 3 when the connection was lost: run `diff` to see
which file is there. Only one push runs on the server at a time; a second one waits ten seconds, then gives up.

`push` never reloads anything. After it, on the VPS:

| Id | Then |
|---|---|
| `cron-*`, `logrotate`, scripts | nothing; for `logrotate`, `sudo logrotate -d /etc/logrotate.d/sparktal` shows errors |
| `sshd-*` | keep a session open, `sudo systemctl reload ssh`, log in from a second window |
| `daemon-json` | `sudo dockerd --validate --config-file /etc/docker/daemon.json`, then `sudo systemctl restart docker` in a maintenance window: it restarts every container |
| `caddyfile` (not here yet) | `sudo systemctl reload caddy`, which drops the open WebSockets |
| `compose-*` (not here yet) | takes effect at the next deploy or `up -d` |

## Before the first push

The files here come from `DEPLOY-VPSDIME.md`, not from the server. Run `ops/apply.sh diff` first and read all of it.

- `daemon-json`: this is the version for a server without that file. If one is there, add its other settings
  here before the push, or they are lost.
- `cron-cf-ips`: compare the schedule.
- `cron-backup`, `backup-script`, `watchdog`: these need their env files first (`*.env.example`).
- `cron-staging-stop`: from then on staging stops every night at 02:00 in Vietnam. It is a separate decision.
  `scripts/staging.sh stop` does the same by hand.
- `sshd-*`: the modes and owners are the usual ones, not documented ones.

## Still to be captured from the server

The Caddyfile and the `compose.vps.yaml` files exist only on the VPS. With `VPS` as an SSH call as `deploy`:

1. Take the two passwords out of the Caddyfile. Back it up to `/var/backups/sparktal-ops/etc/caddy/` (folder 0700) and
   note `sudo caddy adapt --config /etc/caddy/Caddyfile --adapter caddyfile | sha256sum`. The owner moves, with
   `sudoedit`, the `@admin_denied` matcher with its `header` and `respond` lines to `/etc/caddy/auth-admin.caddy`, and
   those of the staging gate to `/etc/caddy/auth-staging.caddy` (both `root:caddy`, 0640), and leaves
   `import /etc/caddy/auth-<name>.caddy` in the same place inside `route { }`.
2. The same `adapt | sha256sum` must print the same hash. Then `caddy validate`, reload, and check that `/admin/` and
   staging still answer 401 without a password.
3. Only then capture:
   ```bash
   mkdir -p ops/caddy ops/vps/prod-be ops/vps/stg-be
   $VPS 'sudo cat /etc/caddy/Caddyfile' > ops/caddy/Caddyfile
   $VPS 'cat /srv/sparktal/sparktal-be/compose.vps.yaml' > ops/vps/prod-be/compose.vps.yaml
   $VPS 'cat /srv/sparktal-stg/sparktal-be/compose.vps.yaml' > ops/vps/stg-be/compose.vps.yaml
   grep -rE 'Basic [A-Za-z0-9+/=]{8,}|\$2[aby]\$' ops/     # must find nothing
   ```
   Read each file for other secrets before it is committed. Write `ops/caddy/auth-admin.caddy.example` and
   `auth-staging.caddy.example` with the same directives and `<base64-of-user:password>` for the value. Take every
   `command:` of `worker`, `worker-io` or `beat` out of the compose files, and any block for `beat` or `worker-io`:
   `scripts/deploy.sh` refuses them. If nothing is left, the file is `services: {}`.
4. Add the lines to the manifest:
   ```
   caddyfile|ops/caddy/Caddyfile|/etc/caddy/Caddyfile|0644|root:root|caddy
   compose-prod-be|ops/vps/prod-be/compose.vps.yaml|/srv/sparktal/sparktal-be/compose.vps.yaml|0644|deploy:deploy|compose
   compose-stg-be|ops/vps/stg-be/compose.vps.yaml|/srv/sparktal-stg/sparktal-be/compose.vps.yaml|0644|deploy:deploy|compose
   ```
   Take mode and owner from `ls -l` on the server. `/etc/caddy/cloudflare-ips.caddy` stays out: a script writes it.

## Passwords and env files

`ops/env-escrow.sh` (needs `brew install age`) writes an encrypted archive to `~/sparktal-secrets/`. The owner runs it
after each change of an `.env.production`, of the backup's or the watchdog's settings, or of the Caddy passwords.
At the end it names the files that were missing, empty or a link; without any `.env.production` it writes no archive.
Keep the passphrase in the password manager, and a second copy of the file neither on the VPS nor on the Mac.

## Backup exit codes

`sparktal-backup.sh` ends with 0 (ok), 2 (configuration), 3 (dump), 4 (upload), 5 (files are missing) or 6 (another
run holds the lock). The reason is in `/var/log/sparktal-backup.log`.

## Restoring uploads

Only once the nightly backup is installed. `restore-objects` copies one folder at a time (`cvs/`, `pool-cvs/`, `chat/`,
`companies/`) back to `sparktal-prod`. It overwrites no file that is there, but **files that the app deleted on purpose
come back too**. It needs a key that may write to `sparktal-prod`, from the password manager. On the VPS, in a root shell
(`sudo -i`); paste the first line alone, the secret is not shown:

```bash
read -rp 'Key ID: ' RESTORE_S3_ACCESS_KEY_ID; read -rsp 'Secret: ' RESTORE_S3_SECRET_ACCESS_KEY; echo; export RESTORE_S3_ACCESS_KEY_ID RESTORE_S3_SECRET_ACCESS_KEY
```

```bash
sparktal-restore.sh restore-objects cvs/     # good: "cvs/: <n> files are in sparktal-prod again"
```

Then `exit` the root shell, so that the key is gone from memory. Not yet tried on the server.

## A new server

Copy `bootstrap.sh` there and run it as root, first with `--dry-run`. It ends with the list of the steps by hand.

## Tests

```bash
bash ops/test_apply.sh
bash ops/backup/test_backup.sh
bash ops/monitor/test_watchdog.sh
docker run --rm --network none -v "$PWD:/mnt:ro" koalaman/shellcheck:stable -x ops/*.sh
```
