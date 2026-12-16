# Next iteration — recurring cleanup and a durable session

1. **Implemented** in `python3 -m librarylens history [--json]`. Build a report from ~/.librarylens/actions.log grouped by action and normalized path.
   Recognize Trash records without an action field. Exclude previews and count only
   completed operations for success rates. Flag unmatched starts separately.
   Show last cleanup, distinct days, typical interval, total and average bytes freed,
   failures and retries. Keep Trash sizes separate from reclaimed space.
2. Record timestamped scan observations even when no cleanup runs. Estimate growth
   and suggest size thresholds and intervals per target. Test against repeated Git
   pack cleanup and GC on the same repository.
3. Run a daily durable session in report-only mode first. Recheck current size,
   report new problems and simulate proposed actions. Then enable only explicitly
   approved action/path pairs above their thresholds, using existing safety checks.
   Prevent overlapping runs, log outcomes and summarize savings and failures.

## Baseline from the local audit log, 2026-10-30 through 2026-12-15

Of 98 records, 36 were previews and 11 were starts with matching completions.
Of 51 completed real operations, 45 succeeded. No automatic retries were recorded.
For Git, group by git_dir when available. The working tree and its .git directory
appeared as two paths for the same repository.

| Recurring action in one repository | Successes / attempts | Successful days | Median gap between successful days | Total / mean GiB on success | Last success |
| --- | --- | --- | --- | --- | --- |
| Git GC | 8 / 10 | 7 | 4 days | 1160.4 / 145.0 | Dec 5 |
| Delete temporary packs | 11 / 13 | 10 | 4 days | 410.4 / 37.3 | Dec 15 |

Both Dec 15 GC attempts timed out at 7200 seconds while enumerating cruft objects.
Track this phase and retry outcomes. Two pack cleanups were blocked by active Git
operations. Defer busy repositories until the next observation. Finder timed out
twice on different paths. Successful Trash moves totaled 103.0 GiB, excluded above.
Bazel had only previews. Start with daily read-only Git observations. The intervals
measure user actions and cannot establish growth rates or safe cleanup thresholds.
