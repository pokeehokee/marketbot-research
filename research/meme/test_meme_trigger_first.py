import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import meme_rec as R  # noqa: E402


class Trigger(unittest.TestCase):
    def test_trigger_matches_the_scorer_rule(self):
        self.assertTrue(R.triggered(dict(vol_h1=12000, vol_m5=6000, buys_m5=80, sells_m5=20)))
        self.assertFalse(R.triggered(dict(vol_h1=12000, vol_m5=4000, buys_m5=80, sells_m5=20)))
        self.assertFalse(R.triggered(dict(vol_h1=12000, vol_m5=6000, buys_m5=60, sells_m5=40)))

    def test_missing_fields_never_trigger(self):
        self.assertFalse(R.triggered(dict(vol_h1=None, vol_m5=6000, buys_m5=80, sells_m5=20)))
        self.assertFalse(R.triggered({}))


if __name__ == "__main__":
    unittest.main()
