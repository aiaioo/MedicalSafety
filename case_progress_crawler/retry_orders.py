#!/usr/bin/env python3
"""Fetch the orders of consumer cases that should have been saved but were not (e.g. the portal answered 503).

Usage:  python retry_orders.py [--dry-run] [--max-minutes N] [--limit N] [--only COMMISSION_ID ...]

No list of failed downloads is kept: what is missing is worked out from each case's saved status and history, so it
includes every earlier failure and an order drops off once it is saved. An order is missing if the case's status lists
it, or its history has the hearing, no file of it is saved, and no_orders.json does not record that the portal has
none. An answer of "no document" is recorded there, as ConsumerCaseDownloader.sync() does; after any other error the
order stays missing and is tried by the next run.

Not found this way: a re-issued version of an order that is already saved (sync() notices those itself).

The nightly crawl runs it after the downloads (deploy/run-crawl.sh); by hand, run it under `flock .crawl.lock`.
"""

import argparse
import sys
import time
from datetime import datetime

import requests

from analysis_consumer import case_key, commission_groups
from courts import log
from courts.ejagriti_case import (ORDER_KINDS, ConsumerCaseDownloader, NoOrderDocument,
                                  StoragePersister, history_hearing_dates, tracked_cases)
import progress_storage as storage

# Seconds from one order request to the next. The portal answers 503 to ones that come too fast: on 2026-12-25,
# 47 of 60 succeeded at 5 s apart, and every second one was refused at 3 s
ORDER_GAP = 6.0
OUTAGE_AFTER = 30  # this many failures in a row that look like the portal being down: stop, the next run carries on


def missing_orders(status, history, saved, misses):
    """[(file name without extension, hearing date, orderTypeId, key in no_orders.json, from the history only)] of a
    case's missing orders. `saved` is the names of its saved orders, without the "orders/" folder."""
    held = {name.rsplit(".", 1)[0] for name in saved}
    found = {}
    listed_days = set()
    for h in status.get("caseHearingDetails") or []:
        day, type_id = h.get("dateOfHearing"), h.get("orderTypeId")
        listed_days.add(day)
        kind = ORDER_KINDS.get(type_id)
        if not (h.get("dailyOrderStatus") and day and kind):
            continue
        stem = f"{day}_{kind}"
        miss = day if kind == "daily_order" else stem
        if stem not in held and miss not in misses:
            found[stem] = (f"orders/{stem}", day, type_id, miss, False)
    for day in history_hearing_dates(history):
        stem = f"{day}_daily_order"
        if day not in listed_days and stem not in held and day not in misses:
            found[stem] = (f"orders/{stem}", day, 1, day, True)
    return [found[stem] for stem in sorted(found)]


def portal_is_down(error):
    if isinstance(error, (requests.ConnectionError, requests.Timeout)):
        return True
    return getattr(getattr(error, "response", None), "status_code", None) in (502, 503, 504)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--dry-run", action="store_true", help="count the missing orders without fetching any")
    p.add_argument("--max-minutes", type=float, help="stop after this long; the next run carries on")
    p.add_argument("--limit", type=int, help="ask for at most this many orders")
    p.add_argument("--only", type=int, nargs="+", help="only the batches holding these e-Jagriti commission ids")
    args = p.parse_args()
    only = {str(c) for c in args.only or []}
    deadline = time.monotonic() + args.max_minutes * 60 if args.max_minutes else None

    persister = StoragePersister()
    downloader = ConsumerCaseDownloader(persister)
    missing = asked = fetched = none = failures = down = 0
    stopped = None

    def document(number, name):
        return downloader._json(number, name)

    for state, groups in sorted(commission_groups().items()):
        for ids in groups:
            if stopped or (only and not only & set(ids)):
                continue
            for number in sorted(tracked_cases(ids)):
                status = document(number, "status.json")
                if not status:
                    continue  # never fetched: backfill_details.py's job
                misses = document(number, "no_orders.json") or {}
                saved = [o.name for o in storage.order_files(case_key(number)) if o.path.is_file()]
                todo = missing_orders(status, document(number, "history.json"), saved, misses)
                missing += len(todo)
                if args.dry_run:
                    continue
                noted = False
                for base, day, type_id, miss, from_history in todo:
                    if args.limit is not None and asked >= args.limit:
                        stopped = f"the limit of {args.limit}"
                    elif deadline and time.monotonic() >= deadline:
                        stopped = "the time limit"
                    elif down >= OUTAGE_AFTER:
                        stopped = f"{down} failures in a row: the portal seems to be down"
                    if stopped:
                        break
                    asked += 1
                    started = time.monotonic()
                    try:
                        content, ext = downloader.fetch_order(status["fillingReferenceNumber"], day, type_id)
                        persister.save_file(number, f"{base}.{ext}", content)
                        fetched += 1
                        down = 0
                    except Exception as e:
                        code = getattr(getattr(e, "response", None), "status_code", None)
                        # the same answers sync() takes to mean the portal has no order
                        if isinstance(e, NoOrderDocument) or (from_history and (isinstance(e, ValueError) or code == 400)):
                            misses[miss] = datetime.now().isoformat(timespec="seconds")
                            noted = True
                            none += 1
                            down = 0
                        else:
                            failures += 1
                            down = down + 1 if portal_is_down(e) else 0
                            log(f"  FAILED {number} {base}: {e}")
                    time.sleep(max(0.0, ORDER_GAP - (time.monotonic() - started)))
                if noted:
                    persister.save_json(number, "no_orders.json", dict(sorted(misses.items())))
                if stopped:
                    break

    if args.dry_run:
        log(f"{missing} orders are missing")
    else:
        log(f"missing orders: {asked} asked for; {fetched} saved, {none} the portal has none of, {failures} failed"
            + (f"; stopped at {stopped}" if stopped else ""))
    # failures are retried by the next run, so only a portal that is down is reported as a failed step
    return 1 if down >= OUTAGE_AFTER else 0


if __name__ == "__main__":
    sys.exit(main())
