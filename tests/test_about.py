"""The About page: which collector version runs, read from the installed VERSION file, else
from git in a checkout, else "unknown"."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import web  # noqa: E402


class About(unittest.TestCase):
    def test_installed_version_file(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "VERSION").write_text("v2.4.0-2-g4ba7fe7\n")
            self.assertEqual(web.collector_version(Path(d)), "v2.4.0-2-g4ba7fe7")

    def test_git_checkout_without_version_file(self):
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True)
            git("init", "-q"); git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                                   "--allow-empty", "-m", "x"); git("tag", "v9.9.9")
            self.assertEqual(web.collector_version(Path(d)), "v9.9.9")

    def test_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(web.collector_version(Path(d)), "unknown")

    def test_about_details(self):
        a = web.about_info()
        self.assertEqual(a["name"], "MeshCore Collector")
        self.assertEqual(a["license"], "MIT")
        self.assertTrue(a["source"].startswith("https://"))
        self.assertIn("meshcore", a["libraries"])
        self.assertIn(".", a["python"])
        self.assertGreater(a["started"], 0)


if __name__ == "__main__":
    unittest.main()
