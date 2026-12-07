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
                "rank": 1,
            }], now, args, [], "feed_stable_after_stagnant_rounds")
            archive = json.loads((root / "archive.json").read_text(encoding="utf-8"))
            self.assertEqual(archive["count"], 1)
            self.assertEqual(archive["items"][0]["first_seen_at_utc"], now.isoformat())


if __name__ == "__main__":
    unittest.main()
