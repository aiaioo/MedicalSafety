#!/usr/bin/env bash
# Deploys the committed, pushed code on main to the droplet.
#
#   deploy/deploy.sh                  everything; restarts the web app, which locks the site
#   deploy/deploy.sh --crawler-only   the case tracker's crawler only, e.g. a new state: no restart
#
# Run from your laptop. It needs the `medicalsafety` host in ~/.ssh/config (the
# droplet, as a user with passwordless sudo -- see deploy/README.md).
#
# What it does:
#   1. Refuses unless the working tree is clean and HEAD is pushed, so what is
#      running on the droplet is always an identifiable commit.
#   2. Builds the editor's JS bundle here (the droplet has no node) and ships
#      exactly the committed files plus that bundle -- never storage/,
#      documents/ or the .venv, which live only on the droplet. The case
#      tracker's code (../case_progress_crawler, mounted by app.py at
#      /case_tracker/) goes to $CRAWLER_DIR beside it, again committed files
#      only: its data (pdfs/, case_details/, ...) is the droplet's own.
#   3. Runs deploy/remote-deploy.sh on the droplet: installs Python deps,
#      backs up the database and applies any new migrations, creates the case
#      tracker's tables, backs up its database too if the tracker's code has
#      changed, restarts the service and checks that it answers. The
#      encryption key is never part of a deploy: it lives only in the running
#      server's memory, so after every restart an administrator has to enter
#      it at /encryption-key.
#
# With --crawler-only it copies the crawler's code alone and refreshes the court
# list, leaving the web app running. It refuses if any file has changed that
# the web app loads once, at its start: compared with the commit it was last
# restarted on (recorded on the droplet by a full deploy).
set -euo pipefail

CRAWLER_ONLY=0
case "${1:-}" in
  "") ;;
  --crawler-only) CRAWLER_ONLY=1 ;;
  *) echo "usage: deploy/deploy.sh [--crawler-only]" >&2; exit 2 ;;
esac

HOST=medicalsafety
APP_DIR=/opt/case_manager
CRAWLER_DIR=/opt/case_progress_crawler   # app.py looks for it beside APP_DIR
WEB_COMMIT_FILE=/etc/case-manager/web-app.commit   # the commit the web app was last restarted on
# What may differ from that commit in a --crawler-only deploy: the list of states (read afresh each time), the
# crawler's scripts that the web app never imports, notes, and this script, which runs only on your laptop.
# Anything else needs a full deploy to take effect.
NO_RESTART_NEEDED='^(case_progress_crawler/(states\.json|court_list\.py|downloader\.py|backfill_causelists\.py|backfill_details\.py|retry_orders\.py|deploy/run-crawl\.sh)|case_manager/deploy/deploy\.sh|(README|(case_manager|case_progress_crawler)/([^/]+/)?[^/]+)\.md)$'

cd "$(dirname "${BASH_SOURCE[0]}")/.."        # the case_manager directory

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "Uncommitted changes -- commit them first." >&2; exit 1
fi
git fetch --quiet origin main
if [ -n "$(git rev-list origin/main..HEAD)" ]; then
  echo "HEAD isn't pushed to origin/main -- push first." >&2; exit 1
fi
# the running pages read this file: don't ship one they can't
python3 - ../case_progress_crawler/states.json <<'PY' || { echo "case_progress_crawler/states.json isn't as expected." >&2; exit 1; }
import json, sys
states = json.load(open(sys.argv[1], encoding="utf-8"))["states"]
for s in states:
    assert s["state"] and isinstance(s["state_id"], int) and s["capital"], s
    assert "council" not in s or all(s["council"][k] for k in ("name", "url", "verdict", "finding", "checked")), s
assert len({s["state_id"] for s in states}) == len(states), "a state_id is repeated"
PY

if [ "$CRAWLER_ONLY" = 1 ]; then
  web=$(ssh "$HOST" "sudo cat $WEB_COMMIT_FILE 2>/dev/null || true")   # its folder is the service account's alone
  if [ -z "$web" ] || ! git cat-file -e "$web^{commit}" 2>/dev/null; then
    echo "Can't tell which commit the web app is running -- do a full deploy." >&2; exit 1
  fi
  changed=$(git diff --name-only --no-renames "$web" HEAD)
  needs_restart=$(grep -Ev "$NO_RESTART_NEEDED" <<<"$changed" || true)
  if [ -n "$needs_restart" ]; then
    echo "These changed since the web app was last restarted (${web:0:7}) and need a full deploy:" >&2
    echo "$needs_restart" >&2; exit 1
  fi
fi

STAGE=$(mktemp -d)
CRAWLER_STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE" "$CRAWLER_STAGE"' EXIT
git -C "$(git rev-parse --show-toplevel)" archive HEAD:case_progress_crawler | tar -x -C "$CRAWLER_STAGE"

if [ "$CRAWLER_ONLY" = 0 ]; then
  echo "==> Building the JS bundle"
  [ -d node_modules ] || npm install
  npm run build --silent
  git archive HEAD . | tar -x -C "$STAGE"
  cp -R static/dist "$STAGE/static/dist"

  # The tracker's database takes minutes to back up: only when its code has changed since the last full deploy, or
  # when that commit can't be told.
  web=$(ssh "$HOST" "sudo cat $WEB_COMMIT_FILE 2>/dev/null || true")
  BACKUP_TRACKER=1
  if [ -n "$web" ] && git diff --quiet "$web" HEAD -- ../case_progress_crawler ':(exclude,top)*.md' 2>/dev/null; then
    BACKUP_TRACKER=0
  fi

  # until this deploy has restarted the web app, what it runs is unknown
  ssh "$HOST" "sudo rm -f $WEB_COMMIT_FILE"

  echo "==> Copying $(git rev-parse --short HEAD) to $HOST:$APP_DIR"
  # --no-o/--no-g: files arrive owned by root (we receive via sudo) and the
  # remote script hands them to the service account. The excluded paths are
  # the droplet's own state and are never deleted.
  rsync -rlptz --delete --no-o --no-g \
    --exclude=/.venv --exclude=/storage --exclude=/documents --exclude=/.gunicorn --exclude=__pycache__ \
    --rsync-path="sudo rsync" -e ssh "$STAGE"/ "$HOST:$APP_DIR/"
fi

echo "==> Copying the case tracker's code to $HOST:$CRAWLER_DIR"
# Its data -- the PDFs and saved orders the viewer reads by path -- and its
# venv/logs are the droplet's own, like storage/ above.
rsync -rlptz --delete --no-o --no-g \
  --exclude=/.venv --exclude=/pdfs --exclude=/case_details --exclude=/manually_downloaded \
  --exclude=/causelists --exclude=/storage --exclude=/cron.log --exclude=/.crawl.lock --exclude=__pycache__ \
  --rsync-path="sudo rsync" -e ssh "$CRAWLER_STAGE"/ "$HOST:$CRAWLER_DIR/"

echo "==> Running remote steps"
ssh "$HOST" "sudo env APP_DIR=$APP_DIR CRAWLER_DIR=$CRAWLER_DIR CRAWLER_ONLY=$CRAWLER_ONLY BACKUP_TRACKER=${BACKUP_TRACKER:-1} WEB_COMMIT_FILE=$WEB_COMMIT_FILE COMMIT=$(git rev-parse HEAD) bash $APP_DIR/deploy/remote-deploy.sh"
