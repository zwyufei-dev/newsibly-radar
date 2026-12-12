import unittest
import traffic_radar as radar


class TrafficRadarHelperTests(unittest.TestCase):
    def test_clean_collapses_whitespace(self):
        self.assertEqual(radar.clean("  Dashcam\n   near   miss "), "Dashcam near miss")

    def test_candidate_gets_a_grade(self):
        item = {"title": "Dashcam road rage Christchurch caught on camera",
                "description": "", "source_name": "", "search_region": "NZ"}
        result = radar.classify_and_score(item)
        self.assertIn(result["grade"], {"S", "A", "B"})


if __name__ == "__main__":
    unittest.main()
