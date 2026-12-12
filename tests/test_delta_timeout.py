"""A motatool build that runs too long, or whose caller gives up, is stopped: it must not
keep writing the .tmp file a later build of the same delta uses."""
import asyncio
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import updates  # noqa: E402

# Stands in for motatool: records its pid, then hangs.
HANG = """#!/bin/sh
echo $$ > "$FAKE_PID"
exec sleep 30
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class BuildTimeout(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        tool = self.tmp / "motatool"
        tool.write_text(HANG)
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        self.pidfile = self.tmp / "pid"
        os.environ["FAKE_PID"] = str(self.pidfile)
        self.addCleanup(os.environ.pop, "FAKE_PID", None)
        self.u = updates.Updates(updates.UpdatesCfg(enabled=True, url="http://gitea", repo="o/r",
                                                    motatool=str(tool), cache_dir=str(self.tmp / "cache")))
        self.base = updates.Image("AAAA", "env", "full-ota", "v1", "a.hex")
        self.target = updates.Image("BBBB", "env", "full-ota", "v2", "b.hex", tag="build-b")
        self.out = str(self.tmp / "a_to_b.mota")

    async def pid(self) -> int:
        for _ in range(200):
            if self.pidfile.exists() and self.pidfile.read_text().strip():
                return int(self.pidfile.read_text())
            await asyncio.sleep(0.01)
        self.fail("motatool never started")

    async def gone(self, pid: int) -> bool:
        for _ in range(100):
            if not alive(pid):
                return True
            await asyncio.sleep(0.02)
        return False

    async def test_a_build_that_runs_too_long_is_stopped(self):
        with mock.patch.object(updates, "MOTATOOL_TIMEOUT", 0.5):
            result = await self.u._build_delta(self.base, self.target, "a.hex", "b.hex", self.out)
        self.assertEqual(result["status"], "error")
        self.assertIn("motatool", result["message"])
        self.assertTrue(await self.gone(await self.pid()))
        self.assertFalse(os.path.exists(self.out))

    async def test_a_cancelled_build_is_stopped(self):
        task = asyncio.create_task(self.u._build_delta(self.base, self.target, "a.hex", "b.hex", self.out))
        pid = await self.pid()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(await self.gone(pid))


if __name__ == "__main__":
    unittest.main()
