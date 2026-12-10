import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from newsibly_reader import normalize_url, update_state


class NewsiblyStateTests(unittest.TestCase):
    def args(self, root):
        return SimpleNamespace(
            latest=str(root / "latest.json"),
            archive=str(root / "archive.json"),
            index=str(root / "index.json"),
            health=str(root / "health.json"),
            url="https://newsibly.nz/?mode=latest",
        )

    def test_first_seen_time_controls_24h_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            recent = now - timedelta(hours=3)
            old = now - timedelta(hours=30)
            items = [
                {"title": "A recently discovered article with a long title",
                 "url": "https://example.com/recent", "first_seen_at_utc": recent.isoformat(),
                 "published_at_utc": (now - timedelta(hours=2)).isoformat()},
                {"title": "An older discovered article with a long title",
                 "url": "https://example.com/older", "first_seen_at_utc": old.isoformat(),
                 "published_at_utc": (now - timedelta(hours=30)).isoformat()},
            ]
            update_state(items, now, args, [], "feed_stable_after_stagnant_rounds")
            archive = json.loads((root / "archive.json").read_text(encoding="utf-8"))
            self.assertEqual(archive["count"], 1)
            self.assertEqual(archive["items"][0]["url"], "https://example.com/recent")
            self.assertEqual(archive["uncertain_count"], 0)

    def test_publication_metadata_extraction(self):
        from newsibly_reader import parse_published_date
        html = '<html><head><meta property="article:published_time" content="2026-12-07T22:30:00+13:00"></head></html>'
        self.assertEqual(parse_published_date(html), "2026-12-07T09:30:00+00:00")

    def test_url_normalization_removes_tracking(self):
        self.assertEqual(
            normalize_url("https://EXAMPLE.com/story?id=7&utm_source=x#top"),
            "https://example.com/story?id=7",
        )

    def test_old_story_seen_again_does_not_reenter_24h_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            old = now - timedelta(hours=30)
            old_record = {
                "title": "An old story with a sufficiently long title",
                "url": "https://example.com/old-story",
                "first_seen_at_utc": old.isoformat(),
                "discovered_at_utc": old.isoformat(),
                "last_seen_at_utc": old.isoformat(),
            }
            (root / "archive.json").write_text(
                json.dumps({"items": [old_record]}), encoding="utf-8"
            )
            update_state([dict(old_record, rank=1)], now, args, [], "feed_stable_after_stagnant_rounds")
            archive = json.loads((root / "archive.json").read_text(encoding="utf-8"))
            index = json.loads((root / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(archive["count"], 0)
            self.assertEqual(index["count"], 1)
            self.assertEqual(index["items"][0]["first_seen_at_utc"], old.isoformat())

    def test_new_story_enters_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            update_state([{
                "title": "A new story with a sufficiently long title",
                "url": "https://example.com/new-story",
                "published_at_utc": (now - timedelta(minutes=30)).isoformat(),
                "rank": 1,
            }], now, args, [], "feed_stable_after_stagnant_rounds")
            archive = json.loads((root / "archive.json").read_text(encoding="utf-8"))
            self.assertEqual(archive["count"], 1)
            self.assertEqual(archive["items"][0]["url"], "https://example.com/new-story")
            self.assertEqual(archive["uncertain_count"], 0)



    def test_similar_headline_with_different_url_is_one_story(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            first = datetime(2026, 12, 8, 1, tzinfo=timezone.utc)
            now = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
            old = {
                "title": "Council approves major Christchurch housing development",
                "url": "https://example.com/first-version",
                "first_seen_at_utc": first.isoformat(),
                "last_seen_at_utc": first.isoformat(),
            }
            (root / "index.json").write_text(json.dumps({"items": [old]}), encoding="utf-8")
            update_state([{
                "title": "Council approves major Christchurch housing development!",
                "url": "https://another.example/news-rewrite",
                "published_at_utc": (now - timedelta(hours=1)).isoformat(),
                "rank": 1,
            }], now, args, [], "feed_stable_after_stagnant_rounds")
            index = json.loads((root / "index.json").read_text(encoding="utf-8"))
            archive = json.loads((root / "archive.json").read_text(encoding="utf-8"))
            self.assertEqual(index["count"], 1)
            self.assertEqual(archive["count"], 1)
            self.assertEqual(index["items"][0]["first_seen_at_utc"], first.isoformat())
            self.assertEqual(index["items"][0]["url"], "https://example.com/first-version")
            self.assertEqual(len(index["items"][0]["title_variants"]), 2)

    def test_headline_similarity_helper(self):
        from newsibly_reader import title_similarity
        self.assertGreaterEqual(
            title_similarity("Westpac payments fault hits businesses",
                             "Westpac payments fault hits businesses!"),
            0.90,
        )
        self.assertLess(
            title_similarity("Westpac payments fault hits businesses",
                             "Council approves new housing project"),
            0.90,
        )

    def test_backfill_checks_recent_unknown_only_and_preserves_confirmed(self):
        from unittest.mock import patch
        from newsibly_reader import backfill_recent_unknown
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        records = [
            {"title": "Recent unknown story title", "url": "https://example.com/recent",
             "last_seen_at_utc": (now - timedelta(hours=10)).isoformat(),
             "published_at_utc": None},
            {"title": "Already confirmed story title", "url": "https://example.com/known",
             "last_seen_at_utc": (now - timedelta(hours=3)).isoformat(),
             "published_at_utc": (now - timedelta(hours=2)).isoformat()},
            {"title": "Stale unknown story title", "url": "https://example.com/stale",
             "last_seen_at_utc": (now - timedelta(hours=60)).isoformat(),
             "published_at_utc": None},
        ]
        with patch("newsibly_reader.fetch_published_at",
                   return_value=(now - timedelta(hours=8)).isoformat()) as fetch:
            checked, stats = backfill_recent_unknown(records, now)
        self.assertEqual(len(checked), 1)
        self.assertEqual(checked[0]["url"], "https://example.com/recent")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(stats["backfill_checked_count"], 1)
        self.assertEqual(stats["backfill_resolved_count"], 1)
        self.assertEqual(stats["backfill_remaining_count"], 0)

    def test_backfill_failure_keeps_timestamp_unknown(self):
        from unittest.mock import patch
        from newsibly_reader import backfill_recent_unknown
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        records = [{
            "title": "Recent unknown story title",
            "url": "https://example.com/recent",
            "last_seen_at_utc": (now - timedelta(hours=2)).isoformat(),
            "published_at_utc": None,
        }]
        with patch("newsibly_reader.fetch_published_at", side_effect=RuntimeError("offline")):
            checked, stats = backfill_recent_unknown(records, now)
        self.assertIsNone(checked[0]["published_at_utc"])
        self.assertEqual(stats["backfill_remaining_count"], 1)

    def test_unknown_legacy_snapshot_is_not_relabelled_as_new(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            args = self.args(root)
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            legacy = {
                "title": "A legacy item without a trustworthy first-seen time",
                "url": "https://example.com/legacy-story",
                "first_seen_at_utc": None,
                "discovered_at_utc": None,
                "last_seen_at_utc": (now - timedelta(hours=2)).isoformat(),
                "time_status": "unknown_legacy",
            }
            (root / "index.json").write_text(
                json.dumps({"items": [legacy]}), encoding="utf-8"
            )
            result = update_state([dict(legacy, rank=1)], now, args, [], "feed_stable_after_stagnant_rounds")
            archive = json.loads((root / "archive.json").read_text(encoding="utf-8"))
            index = json.loads((root / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(result["newly_discovered_this_run"], 0)
            self.assertEqual(archive["count"], 0)
            self.assertEqual(archive["uncertain_count"], 1)
            self.assertIsNone(index["items"][0]["first_seen_at_utc"])



if __name__ == "__main__":
    unittest.main()
