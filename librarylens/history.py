"""Read-only summaries of the local LibraryLens JSON Lines audit log."""
from collections import Counter, defaultdict
from datetime import datetime
import json
import os
import re
from statistics import median


def summarize(lines):
    groups = defaultdict(list)
    skipped = previews = 0
    for line in lines:
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError
            if event.get("dry_run"):
                previews += 1
                continue
            action = event.get("action")
            if not action and ("trashed_to" in event or "method" in event):
                action = "trash"
            if not isinstance(action, str) or not action:
                raise ValueError
            path = event.get("git_dir") or event["path"]
            if not isinstance(path, str) or not path:
                raise ValueError
            stamp = datetime.fromisoformat(event["ts"]).astimezone()
            if event.get("phase") != "start" and not isinstance(event.get("ok"), bool):
                raise ValueError
            groups[action, os.path.normpath(path)].append((stamp, event))
        except (KeyError, TypeError, ValueError, OverflowError):
            skipped += 1

    rows = []
    for (action, path), events in groups.items():
        days = set()
        errors = Counter()
        starts = []
        amounts = []
        retries = successes = 0
        last = None
        for stamp, event in sorted(events, key=lambda pair: pair[0]):
            if event.get("phase") == "start":
                starts.append(event["ts"])
                continue
            # The log has no job IDs. Match the most recent start on this target.
            if starts:
                starts.pop()
            details = event.get("details")
            if isinstance(details, dict) and details.get("retry_timeout_s"):
                retries += 1
            if not event["ok"]:
                reason = str(event.get("error") or "unknown error")
                errors[re.sub(r"\bpid \d+\b", "pid *", reason)] += 1
                continue
            successes += 1
            days.add(stamp.date())
            last = event["ts"]
            amount = event.get("size" if action == "trash" else "freed")
            if type(amount) is int and amount >= 0:
                amounts.append(amount)

        dates = sorted(days)
        gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
        attempts = successes + sum(errors.values())
        rows.append(dict(action=action, path=path, attempts=attempts, successes=successes,
                         success_rate=successes / attempts if attempts else None,
                         last_success=last, successful_days=len(days),
                         median_gap_days=median(gaps) if gaps else None,
                         byte_metric="trashed" if action == "trash" else "freed",
                         total_bytes=sum(amounts) if amounts else None,
                         mean_bytes=sum(amounts) / len(amounts) if amounts else None,
                         errors=dict(errors), retries=retries, unmatched_starts=starts))
    rows.sort(key=lambda r: (-r["successful_days"], -r["attempts"], r["action"], r["path"]))
    return dict(groups=rows, previews=previews, skipped=skipped)
