import unittest
from datetime import datetime, timezone
import traffic_radar as radar


class TrafficRadarTests(unittest.TestCase):
    def test_normalize_url_removes_tracking(self):
        self.assertEqual(
            radar.normalize_url("https://Example.com/watch?id=1&utm_source=x"),
            "https://example.com/watch?id=1"
        )

    def test_classifies_dashcam_and_region(self):
        item = {"title": "Dashcam near miss in Christchurch", "description": "",
                "source_name": "", "search_region": "NZ"}
        result = radar.classify_and_score(item)
        self.assertIsNotNone(result)
        self.assertEqual(result["region"], "NZ")
        self.assertIn("行车记录仪", result["categories"])
        self.assertTrue(result["video_candidate"])

    def test_ignores_unrelated_news(self):
        item = {"title": "Council approves new road budget", "description": "",
                "source_name": "", "search_region": "NZ"}
        self.assertIsNone(radar.classify_and_score(item))

    def test_score_capped(self):
        item = {"title": "Dashcam road rage near miss dangerous driving crash police caught on camera Christchurch",
                "description": "", "source_name": "YouTube", "search_region": "NZ"}
        result = radar.classify_and_score(item)
        self.assertLessEqual(result["score"], 100)


if __name__ == "__main__":
    unittest.main()
