import unittest

from fixture.duration import parse_duration


class DurationTest(unittest.TestCase):
    def test_valid(self) -> None:
        self.assertEqual(parse_duration("1h30m"), 5400)
        self.assertEqual(parse_duration("2h"), 7200)
        self.assertEqual(parse_duration("45m"), 2700)
        self.assertEqual(parse_duration("1h5s"), 3605)
        self.assertEqual(parse_duration("90s"), 90)

    def test_invalid(self) -> None:
        for text in ("", "1d", "30m1h", "h", "1.5h", " 1h"):
            with self.assertRaises(ValueError, msg=text):
                parse_duration(text)


if __name__ == "__main__":
    unittest.main()
