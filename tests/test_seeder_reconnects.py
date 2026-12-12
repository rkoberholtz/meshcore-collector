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


class SeederStart(unittest.IsolatedAsyncioTestCase):
    """motatool serve that never attaches is stopped before start_seeder gives up."""

    def tool(self, body: str) -> str:
        import stat
        import tempfile
        self.tmp = Path(tempfile.mkdtemp())
        p = self.tmp / "motatool"
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return str(p)

    async def start(self, body: str, timeout: float = 0.5):
        from unittest import mock
        tool = self.tool(body)
        with mock.patch.object(t2, "SEEDER_START_TIMEOUT", timeout):
            return await t2.start_seeder(tool, str(self.tmp), "10.0.0.9", 5001, str(self.tmp / "serve.log"), poll=0.05)

    async def test_attached(self):
        proc = await self.start('echo "serving on 10.0.0.9:5001"; exec sleep 30')
        self.assertIsNone(proc.returncode)
        proc.kill()
        await proc.wait()

    async def test_never_attaches_is_stopped(self):
        import os
        with self.assertRaises(t2.Fail):
            await self.start('echo $$ > "$(dirname "$0")/pid"; exec sleep 30')
        pid = int((self.tmp / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_exits_early_reports_its_output(self):
        with self.assertRaises(t2.Fail) as cm:
            await self.start('echo "cannot connect to 10.0.0.9:5001"; exit 2', timeout=5)
        self.assertIn("cannot connect", str(cm.exception))
