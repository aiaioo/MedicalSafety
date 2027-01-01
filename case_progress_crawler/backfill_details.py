#!/usr/bin/env python3
"""Fetch the case details (status, hearing history, orders) of consumer cases that are on a saved cause list but have none yet.

Usage:  python backfill_details.py [--only COMMISSION_ID ...] [--dry-run]

The companion of backfill_causelists.py, which saves the lists and fetches no case. A case already held is left alone
here (the nightly crawl keeps those up to date), so this can be stopped at any time and run again: the cases it has
fetched are no longer missing, and it carries on with the rest. A case the portal could not give is tried once per run; one it says it has no details for is asked again
only after a week, and neither that nor one rejected as another case makes the run a failure.

The cases are read a batch of commissions at a time (analysis_consumer.commission_groups, as the nightly crawl does), so
memory does not grow with the number of states. With --only, only the batches holding those e-Jagriti commission ids are
done (a State Commission and its circuit benches are one batch, so the whole batch's missing cases are fetched).
It does not take the crawl's lock itself: run it under `flock .crawl.lock`, as consumer-backfill.sh does.
"""

import argparse
import sys
import time

from analysis_consumer import commission_groups
from courts import log
from courts.ejagriti_case import (REQUEST_DELAY, CaseNotAvailable, ConsumerCaseDownloader, NotSameCase, StoragePersister,
                                  tracked_cases)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--only", type=int, nargs="+", help="only the batches holding these e-Jagriti commission ids")
    p.add_argument("--dry-run", action="store_true", help="count the missing cases without fetching any")
    args = p.parse_args()
    only = {str(c) for c in args.only or []}

    persister = StoragePersister()
    downloader = ConsumerCaseDownloader(persister)
    total = fetched = failures = unavailable = rejected = waiting = 0
    for state, groups in sorted(commission_groups().items()):
        for ids in groups:
            if only and not only & set(ids):
                continue
            cases = tracked_cases(ids)
            missing = [n for n in sorted(cases) if not persister.exists(n, "meta.json")]
            total += len(missing)
            log(f"== {state}, commissions {', '.join(ids)}: {len(missing)} of {len(cases)} cases have no details")
            for i, number in enumerate(missing, 1):
                if args.dry_run:
                    continue
                if downloader.not_available_lately(number):
                    waiting += 1
                    continue
                try:
                    result = downloader.sync(number, parties=cases[number])
                except CaseNotAvailable:
                    unavailable += 1
                    time.sleep(REQUEST_DELAY)
                    continue
                except NotSameCase as e:
                    rejected += 1
                    log(f"  REJECTED {number}: {e}")
                    time.sleep(REQUEST_DELAY)
                    continue
                except Exception as e:
                    failures += 1
                    log(f"  FAILED {number}: {e}")
                    time.sleep(REQUEST_DELAY)
                    continue
                failures += bool(result["failed"])
                fetched += 1
                if i % 100 == 0:
                    log(f"  progress: {i} of {len(missing)} in this batch; {fetched} fetched so far, {failures} failures")
                time.sleep(REQUEST_DELAY)
            del cases, missing
    log(f"finished: {total} cases had no details; {fetched} fetched, {unavailable} not on the portal, "
        f"{waiting} not asked (not on the portal when asked this week), {rejected} rejected, {failures} failures"
        if not args.dry_run
        else f"{total} cases have no details")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
