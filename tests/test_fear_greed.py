import unittest

from paperdesk.fear_greed import parse_rows


class TestFearGreed(unittest.TestCase):
    def test_parse_maps_utc_date_to_value(self):
        rows = [
            {"timestamp": "1798675200", "value": "19"},  # 2026-12-31 UTC
            {"timestamp": "1798588800", "value": "10"},
            {"bad": "row"},
        ]
        m = parse_rows(rows)
        self.assertEqual(m.get("2026-12-31"), 19)
        self.assertEqual(m.get("2026-12-30"), 10)
        self.assertEqual(len(m), 2)

    def test_parse_skips_invalid_values(self):
        self.assertEqual(parse_rows([{"timestamp": "1798675200", "value": "x"}]), {})


if __name__ == "__main__":
    unittest.main()
