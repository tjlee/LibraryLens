import json
import unittest

from librarylens.history import summarize


def event(day, **fields):
    row = dict(action="git_gc", path="/repo/.git", ts=f"2026-12-{day:02d}T12:00:00+01:00")
    row.update(fields)
    return json.dumps(row)


class HistoryTest(unittest.TestCase):
    def test_group_git_paths_count_days_and_retries(self):
        report = summarize([
            event(5, ok=True, freed=0),
            event(1, phase="start", path="/repo", git_dir="/repo/.git"),
            event(1, ok=True, freed=60, path="/repo/./.git", details={"retry_timeout_s": 14400}),
            event(1, ok=True, freed=30),
            event(2, ok=False, error="busy (pid 23)", freed=50),
            event(3, ok=False, error="busy (pid 99)"),
            event(4, ok=True, dry_run=True, freed=999),
        ])
        row, = report["groups"]
        self.assertEqual(report["previews"], 1)
        self.assertEqual(row["success_rate"], 3 / 5)
        self.assertEqual(row["errors"], {"busy (pid *)": 2})
        self.assertEqual(row["unmatched_starts"], [])
        self.assertEqual(row["retries"], 1)
        self.assertEqual(row["successful_days"], 2)
        self.assertEqual(row["median_gap_days"], 4)
        self.assertEqual((row["total_bytes"], row["mean_bytes"]), (90, 30))
        self.assertTrue(row["last_success"].startswith("2026-12-05"))

    def test_unmatched_start_and_truncated_log(self):
        report = summarize([event(1, phase="start"), b'{"action":', '[]'])
        row, = report["groups"]
        self.assertEqual(report["skipped"], 2)
        self.assertEqual(len(row["unmatched_starts"]), 1)
        self.assertIsNone(row["success_rate"])
        self.assertIsNone(row["last_success"])

    def test_legacy_trash(self):
        line = json.dumps(dict(path="/old", ts="2026-12-01T12:00:00", method="finder", ok=True, size=25))
        row, = summarize([line])["groups"]
        self.assertEqual((row["action"], row["byte_metric"], row["total_bytes"]), ("trash", "trashed", 25))
