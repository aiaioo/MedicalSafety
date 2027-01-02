# The crawl on the droplet

The case manager's `deploy/deploy.sh` copies this folder to
`/opt/case_progress_crawler/deploy/`, and `remote-deploy.sh` installs poppler, the systemd units
`case-progress-crawl.service` and `.timer`, and enables the timer. Nothing else to set up beyond
what the case manager's `deploy/README.md` ("Case tracker") already asks for.

- **What runs:** `run-crawl.sh` -- `downloader.py` (consumer cause lists and case details; the KMC's hearing PDFs are
  switched off, see `SWITCHED_OFF` in it), then `analysis.py` (needs poppler's `pdftotext`, which the deploy installs), then `analysis_dmc.py` (the Delhi Medical Council's complaint registers, recovered from the Wayback Machine by `downloader.py --court dmc`), then
  `analysis_consumer.py`, then `metrics.py` (fills `case_metrics` and `hearing_metrics`), then `judgements.py` (classifies new judgement PDFs into `case_judgements`), then `dashboard_stats.py` (rebuilds the `view_*` tables the tracker's pages read, and stores the dashboards' figures in `dashboard_stats_by_state` and `analytics_pages`) -- as the `case-manager` user, using the web app's venv.
- **When:** every day at 10 pm India time (`case-progress-crawl.timer`; a run missed while the droplet was off is made
  up when it next boots).
- **Where it writes:** the `case_progress` database (`CASE_PROGRESS_DATABASE_URL`), and `pdfs/` and
  `case_details/` under `/opt/case_progress_crawler` -- the same folders the viewer at `/case_tracker/`
  reads. The viewer notices new data without a restart. On the droplet these two folders, and the database backups
  below, are on an attached volume: see "The extra volume" in the case manager's `deploy/README.md`.
- **Order files:** each distinct order PDF or HTML page is kept once, in `case_details/store/`, and the `case_orders`
  table says which file each case's orders are. The files are named by their content, so without that table nothing says
  which case a file belongs to. A full deploy backs up the database, if the tracker's code has changed since the last one, to `/var/backups/case-manager/case_progress/` (the
  newest 5 are kept; restore one with `pg_restore`). A backup is as old as the last deploy that made one:
  orders the crawl saved since then are not in it. The deploy moves files saved the old way
  (`case_details/consumer/<case>/orders/`) into the store but keeps the old ones; once the deployed tracker shows
  its orders, delete them to free the space (not while a crawl is running):
  `sudo bash -c 'cd /opt/case_progress_crawler; set -a; . /etc/case-manager/case-manager.env; set +a; runuser -u case-manager -- /opt/case_manager/.venv/bin/python migrate_orders_to_store.py --remove-originals'`
- **Missing orders:** an order that failed to download (the portal answering 503, say) is fetched again by the
  crawl's `retry_orders.py` step, for up to 60 minutes a run. `retry_orders.py --dry-run` counts what is missing.
- **Run it now:** `sudo systemctl start --no-block case-progress-crawl`
- **See what happened:** `systemctl list-timers case-progress-crawl.timer`,
  `systemctl status case-progress-crawl`, `journalctl -u case-progress-crawl -e`

## Adding a state

The states followed are listed in `../states.json`, with each opaque medical council's note. Neither needs a change to
the code or a restart of the web app.

1. Add the state's entry: its name, e-Jagriti `state_id` and `capital`, and, if its medical council publishes no case
   records, a `council` note (check the council's website first, and date the check).
2. Commit, push, and run `deploy/deploy.sh --crawler-only` from `case_manager/`. It copies the crawler and runs
   `court_list.py`, which registers the courts. The site stays unlocked. It refuses if anything else the web app loads
   has changed since the last full deploy.
3. Fetch the state's history while holding the crawl's lock (`flock .crawl.lock`), so as not to overlap the daily
   crawl: `backfill_causelists.py --from <date> --only <commission ids>`, then `backfill_details.py --only <commission ids>`
   for the details of the cases on those lists (it fetches only cases with none yet; the daily crawl keeps the rest up to date).
   The state appears on the pages once the analyses have run.

Check a sample of the new lists for party names in another script, and for providers the name filter drops
(`courts/providers.py`); changing the filter does need a full deploy.

Run it in one place only: a second crawler (e.g. the Mac's crontab line) fills a different
database, and the two drift apart.
