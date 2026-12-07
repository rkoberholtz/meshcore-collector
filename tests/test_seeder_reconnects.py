"""tempradio2_ota.py gives up on the seeder link only after repeated closes with no
download progress in between, not after a few closes spread over a long transfer."""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import tempradio2_ota as t2  # noqa: E402


class Budget(unittest.TestCase):
    def test_closes_without_progress_run_out(self):
        b = t2.ReconnectBudget(limit=3)
        self.assertEqual([b.spend() for _ in range(4)], [True, True, True, False])

    def test_progress_resets_the_count(self):
        b = t2.ReconnectBudget(limit=3)
        for _ in range(10):                     # ten closes, each followed by progress
            self.assertTrue(b.spend())
            b.progress()
        self.assertEqual((b.used, b.total), (0, 10))

    def test_progress_before_any_close(self):
        b = t2.ReconnectBudget(limit=1)
        b.progress()
        self.assertEqual([b.spend(), b.spend()], [True, False])


class Source(unittest.TestCase):
    def test_download_progress_resets_the_budget(self):
        """The download loop tells the budget when blocks arrive."""
        src = (HERE / "tempradio2_ota.py").read_text()
        loop = src[src.index("if done != last:"):src.index('if "ready to install" in r.lower()')]
        self.assertIn("budget.progress()", loop)


if __name__ == "__main__":
    unittest.main()
