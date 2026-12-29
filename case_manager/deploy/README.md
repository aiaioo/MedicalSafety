# Deploying to a DigitalOcean droplet

The only secret this app has is `DATABASE_URL` (see `storage.py`'s module
docstring — it's the sole thing in the codebase that reads it). On a single
droplet, a root-only env file loaded by systemd is the right-sized way to
keep that out of git and out of the app's own directory: no extra service to
run, no third-party dependency, and rotating the password is "edit the file,
restart the service."

## One-time server setup

```bash
# 1. PostgreSQL + a dedicated app role (not the postgres superuser)
sudo apt install postgresql
sudo -u postgres createuser case_manager_app --pwprompt   # set a strong password when prompted
sudo -u postgres createdb case_manager --owner case_manager_app

# 2. A dedicated, unprivileged system account to run the app as
sudo useradd --system --home /opt/case_manager --shell /usr/sbin/nologin case-manager

# 3. Get the code
sudo git clone <this repo's URL> /opt/case_manager
cd /opt/case_manager/case_manager   # or wherever this directory ends up

# 4. Python deps, including gunicorn (the production WSGI server -- the
#    Flask dev server app.py falls back to via `python3 app.py` is for local
#    development only and must never be what's actually serving requests)
sudo python3 -m venv .venv
sudo .venv/bin/pip install -r requirements.txt gunicorn

# 5. The document editor's JS bundle
sudo npm install && sudo npm run build

sudo chown -R case-manager:case-manager /opt/case_manager

# 6. Load the schema
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/schema.sql
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/001_users_and_access.sql
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/002_allegation_cause.sql
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/003_default_cause_for_every_user.sql
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/004_signup_captchas.sql
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/005_signup_attempts.sql
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/006_general_cause_for_unassociated.sql
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/007_report_snippets.sql
# ...then 008 to 012 in order, 014, 015, 016, 018, 019 (collaborations, inherited access, secret keys), and 013 followed by the one-off file move
# (files are stored per user -- storage/<owner>/documents/ etc.):
psql "postgresql://case_manager_app:<password>@localhost/case_manager" -f db/migrations/013_document_storage_owner.sql
sudo -u case-manager DATABASE_URL=postgresql://case_manager_app:<password>@localhost/case_manager python3 db/relocate_files.py

# 7. The secrets file systemd will inject as this process's environment --
#    see case-manager.env.example for the exact commands and template.
sudo install -d -m 700 -o case-manager -g case-manager /etc/case-manager
sudo install -m 600 -o case-manager -g case-manager /dev/null /etc/case-manager/case-manager.env
sudoedit /etc/case-manager/case-manager.env   # paste in the real DATABASE_URL

# 8. The service
sudo cp deploy/case-manager.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now case-manager
sudo systemctl status case-manager   # should be "active (running)"
```

Put a reverse proxy in front for TLS; this service only binds
`127.0.0.1:8000` and is not meant to face the internet directly. The droplet
uses nginx -- `deploy/nginx-case-manager.conf` is a copy of its
`/etc/nginx/sites-enabled/case-manager` (the Certbot-managed lines are what
Certbot wrote; it is a record, not applied by deploy.sh). It must keep
`proxy_set_header Host $host;`: the app picks the site name (Medical Safety or
Case Plan) and the email sender from the domain the visitor used, and gets it
from that header. `X-Forwarded-For`/`-Proto` pair with `TRUSTED_PROXY_HOPS=1`.

## The AI workspace

`/ai/` (accounts ticked "AI user") answers questions about a case with Claude Code, on the Claude subscription it is
signed in with. That is for testing with your own accounts and made-up or anonymised cases: before other people use
it, give it an API key (Anthropic's terms don't allow serving other people from a personal subscription).

- The web app never starts Claude itself. `case-ai-runner` (`ai_runner/runner.py`) does, as the user `case-ai`, which
  can read none of the app's files. Claude gets one built-in tool, web search, and the web app's own, over `127.0.0.1`
  with a token for that run: they read the case (blacked-out parts removed), search PubMed, save open-access PDFs from
  NCBI's PMC dataset into the cause's documents, write reports, and add to the cause's allegations. Search words leave the server.
- After changing `ai_runner/runner.py` or the service file, run `deploy/setup-ai.sh` again (deploy.sh doesn't).
- Claude's memory of each cause (`ai_memory.py`) is one encrypted file in the cause owner's storage. An entry is shown
  only to someone who can still open what it may have been drawn from, with the same blackouts.
- A full analysis keeps its Claude processes running between turns, so they remember what they read;
  `CASE_AI_KEEP_AGENTS=0` starts each turn afresh. Their context is only in the runner's memory.
- Claude's Python scripts run in a sandbox (`ai_sandbox/sandbox.py`), one throwaway systemd service for each, with no
  network, no sight of the app's files, little memory, no swap and 60 seconds. Only the web app can reach its socket.
  `setup-ai.sh` installs it too; until then Claude isn't offered the tool.
- Selected scans the asker owns, never OCR'd before, are OCR'd first, after the asker agrees (it sends them to the OCR
  service). The causes offered are those of the workspace picked on the home page.
- One job runs at a time. Jobs are kept encrypted in `storage/<owner of the workspace>/ai/`. No Claude session is saved.
- A job pauses when 90% of a usage allowance is gone (`CASE_AI_USAGE_CEILING` in the web app's environment) and
  resumes after the reset. A restart locks the site, so jobs carry on once the encryption key is entered.

Set up once, and again after a change to `ai_runner/`, `ai_sandbox/` or their unit files (a deploy doesn't do it):

```bash
sudo deploy/setup-ai.sh /home/<you>/.local/bin/claude     # from /opt/case_manager
sudo -u case-ai env HOME=/var/lib/case-ai CLAUDE_CONFIG_DIR=/var/lib/case-ai/claude /opt/case-ai/claude auth login
```

## Memory use

The app logs the memory its process is using (`memlog.py`): a line after each request, and a sample whenever the total moves by 50 MB (and every 10 minutes).

```bash
journalctl -u case-manager | grep ' memory '
```

Follow `total` (RAM plus swap, in MB); `change` is how much it moved during that request.

When a request leaves the process 32 MB bigger than before, it also gives freed memory back to the system
(a `memory trim` line says how much).

Report exports (PDF and Word) and the annexure PDF are written a piece at a time (`export_stream.py`; annexed pages
ten at a time) and run one at a time.

## Case tracker

`app.py` mounts the case progress crawler's viewer (`../case_progress_crawler/viewer.py`) at `/case_tracker/`, in the
same process and behind the same sign-in. It looks for the crawler next to this folder (or in `$CASE_PROGRESS_DIR`)
and, if `viewer.py` isn't there, just doesn't mount it. To use it on the droplet:

- `deploy.sh` copies the crawler's committed code to `/opt/case_progress_crawler`, beside `/opt/case_manager`, and
  leaves its data there alone (`pdfs/`, `case_details/`, ...). It does not copy that data or the database contents:
  load them onto the droplet separately, or the tracker's pages will be empty;
- give the crawler's database its own variable, `CASE_PROGRESS_DATABASE_URL`, in
  `/etc/case-manager/case-manager.env` (default `postgresql:///case_progress`; `DATABASE_URL` is this app's; see `case-manager.env.example`), after creating
  that database and role once by hand (named `case_progress`, which is what the deploy backs up) -- each deploy then
  creates its tables and moves any order files saved the old way into the order store. A deploy that changes the
  tracker's code also backs the database up to `/var/backups/case-manager/case_progress/`;
- the Python dependencies (the crawler's modules need `requests`, `beautifulsoup4` and `pypdf`) are installed by the deploy.

The web app holds no cases in memory: each page reads the rows it shows from the `view_*` tables, and the dashboards
their stored figures. The crawl's last step, `dashboard_stats.py`, rebuilds both from the analysis, so run it after
running an analysis by hand, or the pages go on showing the earlier one. A deploy builds the `view_*` tables when there
are none, or when `viewer.VIEW_FORMAT` has changed.

## The extra volume

The droplet keeps the crawler's files and the deploys' database backups on an attached 40 GB volume (ext4),
mounted at `/mnt/case_plan_extra_disk1_blr1_1795957706716`. Each folder keeps its usual path: a bind mount makes the
volume's folder appear there, so neither the code nor the database knows about the volume.

| Path | Folder on the volume |
|---|---|
| `/opt/case_progress_crawler/case_details` (order files) | `case_progress_crawler/case_details` |
| `/opt/case_progress_crawler/pdfs` (KMC PDFs) | `case_progress_crawler/pdfs` |
| `/var/backups/case-manager` (database backups) | `case-manager-backups` |

PostgreSQL's data and the app's `storage/` and `documents/` stay on the main disk, so check the free space on both:
`df -h / /mnt/case_plan_extra_disk1_blr1_1795957706716`.

DigitalOcean's Droplet backups and snapshots [leave out attached
volumes](https://docs.digitalocean.com/products/backups/details/features): snapshot the volume separately. The
database backups and the order files they refer to are on this one volume, so losing it loses both (the live database,
on the main disk, would remain).

### Setting it up

This is configuration of the droplet itself, which `deploy.sh` neither makes nor changes. On a new droplet, attach and
mount the volume first (and change the paths here if its name differs). Stop the nightly crawl's timer
(`sudo systemctl stop case-progress-crawl.timer`), and make sure that no crawl or deploy is running. Then, as root:

```bash
V=/mnt/case_plan_extra_disk1_blr1_1795957706716
findmnt "$V"        # must show the volume: stop here if it prints nothing
# The parents carry the access limits that /opt/case_progress_crawler and the backup folder have.
install -d -m 700 -o case-manager -g case-manager "$V/case_progress_crawler"
install -d -m 700 "$V/case-manager-backups"

# For each row of the table above ($old is the usual path, $new the folder on the volume):
move() {
  old=$1 new=$2
  rsync -aAX "$old/" "$new/" &&
  mv "$old" "$old.old" &&
  mkdir "$old" &&
  chattr +i "$old" &&        # nothing can be written here while the volume's folder is not mounted over it
  echo "$new $old none bind,nofail,x-systemd.requires-mounts-for=$V 0 0" >> /etc/fstab &&
  systemctl daemon-reload &&
  mount "$old"
}
cp -a /etc/fstab /etc/fstab.before-volume
move /opt/case_progress_crawler/case_details "$V/case_progress_crawler/case_details"
move /opt/case_progress_crawler/pdfs "$V/case_progress_crawler/pdfs"
move /var/backups/case-manager "$V/case-manager-backups"
findmnt --verify

# The nightly crawl must not start without the volume. Deploys replace the unit file but leave this drop-in alone.
install -d /etc/systemd/system/case-progress-crawl.service.d
cat > /etc/systemd/system/case-progress-crawl.service.d/volume.conf <<'EOF'
[Unit]
RequiresMountsFor=/opt/case_progress_crawler/case_details /opt/case_progress_crawler/pdfs
EOF
systemctl daemon-reload
systemctl start case-progress-crawl.timer
```

A folder that doesn't exist yet (a new droplet before its first crawl or deploy) has to be made first, with the owner
it should have (`case-manager` for the crawler's two, `root` and mode 700 for the backups). Once the tracker shows
its orders and the copies have been compared (`rsync -aAXnc --delete --itemize-changes "$old.old/" "$old/"` lists
nothing), delete the `.old` folders.

The web app doesn't need a restart (so the encryption key needn't be entered again): it sees the new mounts.

### If the volume isn't mounted

The mounts are `nofail`, so the droplet still boots. The nightly crawl won't start, orders don't open in the tracker,
and a deploy should stop with an error when it tries to change the owner of the locked, empty folders (after copying
the code, before restarting the service). Reattach the volume, then `sudo mount -a` and check with
`findmnt /opt/case_progress_crawler/case_details`. Don't remove the folders' lock (`chattr -i`) to get past an error:
files would then be written to the main disk, and be hidden when the volume is mounted over them.

A one-off crawl started with `systemd-run` needs the same requirement:
`-p RequiresMountsFor='/opt/case_progress_crawler/case_details /opt/case_progress_crawler/pdfs'`.

## The system journal

The droplet's journal -- where the web app's and the crawls' output goes -- is capped at 500 MB, as the main disk also
holds the database. Like the extra volume, this is configuration of the droplet itself, which `deploy.sh` neither
makes nor changes. As root:

```bash
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=500M\n' > /etc/systemd/journald.conf.d/size.conf
systemctl restart systemd-journald   # the services writing to it carry on
journalctl --disk-usage
```

Applying the cap permanently deletes the oldest entries beyond it. When it was applied (1 December 2026), 500 MB held
about three weeks of logs, so read a long job's journal within that time. To lift the cap, delete the file and restart
`systemd-journald`.

## Library upgrades

The server installs updates by itself every day (`unattended-upgrades`), and `needrestart` then restarts the services whose
libraries changed. Restarting `case-manager` clears the encryption key from memory, so the whole site stays locked until
an administrator enters it. On 3 December 2026 an upgrade of `libexpat` did exactly that at 06:02 UTC and the site was locked
for about three and a half hours. So `case-manager` is left out of those automatic restarts. This is a setting of the
droplet, not of the code: `/etc/needrestart/conf.d/50-case-manager.conf` holds

```
$nrconf{override_rc}{qr(^case-manager\.service$)} = 0;
```

(Create it again on a rebuilt server.) The application keeps the old copies of the libraries until it is restarted, and
`restart_notice.py` checks once a day and emails every verified administrator, once for each set of updates, when files it
has mapped have been replaced on disk (a "(deleted)" mapping in `/proc/self/maps`, which is also how `needrestart` finds them). Pick a quiet time,
run `deploy/deploy.sh` or `sudo systemctl restart case-manager`, and enter the key. The notice needs `POSTMARK_TOKEN` (see
below) and the key in memory; `RESTART_NOTICES=0` switches it off. PostgreSQL is still restarted by upgrades; the requests
made at that moment can fail.

`os_support_notice.py` also emails the administrators about the Linux release itself, once each (kept in the `server_notices`
table, migration 061): a year, six months, three months and a month before the end of its standard support, again when it has
ended, and when the next release to move to has come out (the next long-term release, for a long-term one). The dates are read
from the system's own table, `/usr/share/distro-info/<distribution>.csv`, which the daily updates keep current, so nothing is
fetched. It checks once a day, needs `POSTMARK_TOKEN` and the key in memory, and `OS_SUPPORT_NOTICES=0` switches it off. The
droplet runs Ubuntu 26.04 LTS, whose standard support ends on 29 May 2031 (the first email would be on 29 May 2030). The upgrade
itself is a manual job (`do-release-upgrade`, after a snapshot) and restarts the application, so it locks the site.

## Outgoing email (Postmark)

Password-reset, email-verification and notification emails go out through
Postmark's HTTPS API (so DigitalOcean's blocked SMTP ports don't matter) as
`noreply@medicalsafety.in` or `noreply@caseplan.in`, whichever site the
visitor was on. One Postmark server and its token cover both domains:

1. In Postmark, add both domains under Sender Signatures and create the DKIM
   (TXT) and Return-Path (`pm-bounces` CNAME) records it shows in
   DigitalOcean's Networking -> Domains. Add a `_dmarc` TXT record too.
2. Put the server's API token in `/etc/case-manager/case-manager.env` as
   `POSTMARK_TOKEN=...` and `sudo systemctl restart case-manager`.
3. Apply `db/migrations/027_email_verification.sql` (users created before it
   are marked verified).

Without `POSTMARK_TOKEN`, nothing is sent and each email is written to the
log instead (handy in development: the verification/reset links are in it).

## Bringing existing data along

If you're moving from a machine that was still using the old
`storage/*.json` files (pre-database), copy that `storage/` and `documents/`
directory to the droplet, then run the one-off importer once against the
now-schema'd database:

```bash
sudo -u case-manager DATABASE_URL="postgresql://case_manager_app:<password>@localhost/case_manager" \
    .venv/bin/python3 db/migrate_json_to_postgres.py
```

## Rotating the database password

```bash
sudo -u postgres psql -c "ALTER ROLE case_manager_app WITH PASSWORD '<new password>';"
sudoedit /etc/case-manager/case-manager.env   # update DATABASE_URL to match
sudo systemctl restart case-manager
```

## Updating code

```bash
cd /opt/case_manager && sudo -u case-manager git pull
sudo -u case-manager .venv/bin/pip install -r requirements.txt gunicorn
sudo systemctl restart case-manager
```

## The encryption key

The key that encrypts stored files and database content is never written to
disk or kept in the deploy: it lives only in the running server's memory
(`key_manager.py`). Every start of the service begins **locked** -- all pages
redirect to `/encryption-key`, `/api/` calls answer 503, and only `/healthz`
stays open (it reports `key_loaded`). To unlock, open `/encryption-key`, log
in as the key vault admin (login `key_vault_admin`; it is not an app user), and
enter the key. A key is accepted only if it decrypts `key_check.enc`.

- The vault admin starts with a default password (see `key_gate.py`). Change it
  on first login using the form on that page; it is stored hashed in the
  `key_vault_admin` table.
- The service runs a single gunicorn worker (with threads) because the key
  exists only in the process it was entered into. A crash or restart -- including
  every full deploy -- locks the site again until the key is re-entered.
  `deploy/deploy.sh --crawler-only` updates the case tracker's crawler (e.g. to
  add a state: `../../case_progress_crawler/deploy/README.md`) without a
  restart.
- The one-off conversion scripts in `db/` (`encrypt_*.py`) read the key from
  stdin, e.g. `python3 db/encrypt_users.py < keyfile`, or typed at a terminal.
- `python3 key_manager.py generate` makes a new key (and `key_check.enc` if it
  is absent). Keep a copy of the key somewhere safe: without it the encrypted
  data cannot be recovered.
