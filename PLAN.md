# Next iteration — recurring cleanup and a durable session

1. Build a report from ~/.librarylens/actions.log grouped by action and normalized path.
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
