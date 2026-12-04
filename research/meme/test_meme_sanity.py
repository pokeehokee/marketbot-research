import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import meme_score as M  # noqa: E402


class EntrySanity(unittest.TestCase):
    def test_late_first_candle_is_refused(self):
        ok, why = M.entry_sane([(1000 + 3600, 1.0, 1, 1, 1)], 1000, 1.0)
        self.assertFalse(ok)
        self.assertEqual(why, "first candle too late")

    def test_bad_print_entry_is_refused(self):
        ok, why = M.entry_sane([(1060, 0.0001, 1, 0.0001, 1)], 1000, 1.0)
        self.assertFalse(ok)

    def test_normal_entry_passes(self):
        self.assertEqual(M.entry_sane([(1060, 1.05, 1.1, 1.0, 1.02)], 1000, 1.0), (True, ""))

    def test_missing_recorded_price_is_refused_not_passed(self):
        self.assertFalse(M.entry_sane([(1060, 1.0, 1, 1, 1)], 1000, None)[0])


if __name__ == "__main__":
    unittest.main()
