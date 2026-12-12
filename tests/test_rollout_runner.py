"""Rollout._run against a stand-in runner process: the runner owns the OTA radio until it
exits, so a rollout must not count as finished while the process is still alive."""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import rollout as ro  # noqa: E402

KEY = "ab" * 32
# A stand-in for lora_ota.py. Its behaviour comes from MODE in the environment:
#   exit0 / exit3: print a few tagged lines and exit with that code
#   hang: print, then wait; on SIGINT print a restore line and exit 130
#   finish0: ignore SIGINT, print slowly, then exit 0 (an update that completes anyway)
RUNNER = r'''
import os, signal, sys, time
mode = os.environ.get("MODE", "exit0")
def out(s):
    print(s, flush=True)
out("[work] using " + sys.argv[-2])
out("[package] ok")
out("[download] passive source progress 3/10")
if mode == "finish0":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    time.sleep(0.3)
    out("[install] node accepted the image")
    sys.exit(0)
if mode in ("exit0", "exit3"):
    out("[install] node accepted the image")
    sys.exit(0 if mode == "exit0" else 3)
def stop(*_):
    out("[restore] radios back on their normal channel")
    sys.exit(130)
signal.signal(signal.SIGINT, stop)
out("[download] passive source progress 5/10")
for _ in range(600):
    time.sleep(0.05)
sys.exit(4)
'''


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class RunnerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / "runner.py").write_text(RUNNER)
        self.mota = d / "aaaa_to_bbbb.mota"
        self.mota.write_bytes(b"x")
        cfg = ro.RolloutCfg(enabled=True, runner=str(d / "runner.py"), python=sys.executable,
                            work_dir=str(d / "runs"), ota_radio="10.0.0.9")
        self.done: list = []
        self.r = ro.Rollout(cfg, lambda node, ok: self.done.append((node, ok, self.r.running)))

    async def asyncTearDown(self):
        proc = self.r._proc
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        if self.r._task:
            await asyncio.wait([self.r._task], timeout=10)
        self.tmp.cleanup()

    def start(self, mode: str):
        os.environ["MODE"] = mode
        self.addCleanup(os.environ.pop, "MODE", None)
        self.r.start("Hill", KEY, "pw", {"status": "ready", "mota": str(self.mota),
                                          "latest_version": "v1.18.0.2-hz.2.1", "latest_tag": "build-b"},
                     "v1.18.0.2-hz.1.1")

    async def until(self, cond, timeout=10.0):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail("timed out")
            await asyncio.sleep(0.02)

    async def finish(self):
        await asyncio.wait_for(self.r._task, 20)

    async def test_exit_zero_succeeds(self):
        self.start("exit0")
        await self.finish()
        self.assertEqual(self.r.state["status"], "succeeded")
        self.assertEqual(self.r.state["progress"], {"seen": 3, "total": 10})
        self.assertEqual(self.done, [("Hill", True, False)])

    async def test_summary_is_saved_through_fileio(self):
        import fileio
        with mock.patch.object(fileio, "write_atomic", wraps=fileio.write_atomic) as spy:
            self.start("exit0")
            await self.finish()
        (path, text), _ = spy.call_args
        self.assertTrue(path.endswith(".json"))
        self.assertEqual(json.loads(Path(path).read_text())["status"], "succeeded")

    async def test_exit_code_fails_with_that_code(self):
        self.start("exit3")
        await self.finish()
        self.assertEqual(self.r.state["status"], "failed")
        self.assertIn("code 3", self.r.state["error"])
        self.assertEqual(self.done, [("Hill", False, False)])

    async def test_cancel_waits_for_the_runner_to_restore(self):
        self.start("hang")
        await self.until(lambda: self.r.state.get("progress", {}) == {"seen": 5, "total": 10})
        self.r.cancel()
        self.assertTrue(self.r.running)
        await self.finish()
        self.assertEqual(self.r.state["status"], "cancelled")
        self.assertIn("[restore] radios back on their normal channel", [ln[2] for ln in self.r.lines])

    async def test_missing_runner_fails_without_a_process(self):
        self.r.cfg.python = "/nonexistent/python"
        self.start("exit0")
        await self.finish()
        self.assertEqual(self.r.state["status"], "failed")
        self.assertIn("could not run the updater", self.r.state["error"])
        self.assertFalse(self.r.running)

    async def test_collector_failure_stops_the_runner_before_it_is_done(self):
        """A failure while following the output (here the parser) must not leave the runner
        holding the OTA radio while the rollout reads as finished."""
        real = ro.Rollout._parse

        def parse(rollout, line):
            if "5/10" in line:
                raise RuntimeError("parser bug")
            return real(rollout, line)

        seen = []
        real_stop = ro.Rollout._stop_after_error

        def stop(rollout, why):
            real_stop(rollout, why)
            seen.append((rollout.running, rollout._proc.pid))   # still owns the radio while it restores

        with mock.patch.object(ro.Rollout, "_parse", parse), mock.patch.object(ro.Rollout, "_stop_after_error", stop):
            self.start("hang")
            await self.finish()
        self.assertEqual(len(seen), 1)
        running_at_stop, pid = seen[0]
        self.assertTrue(running_at_stop)
        self.assertFalse(alive(pid))
        self.assertEqual(self.r.state["status"], "failed")
        self.assertIn("parser bug", self.r.state["error"])
        self.assertEqual(self.done, [("Hill", False, False)])
        self.assertIn("[restore] radios back on their normal channel", [ln[2] for ln in self.r.lines])

    async def test_collector_failure_after_the_runner_exits_0_still_succeeds(self):
        """The runner's own exit status says whether the node was updated."""
        with mock.patch.object(ro.Rollout, "_parse", side_effect=RuntimeError("parser bug"), autospec=True):
            self.start("finish0")
            await self.finish()
        self.assertEqual(self.r.state["status"], "succeeded")
        self.assertTrue(any("couldn't follow the update" in ln[2] for ln in self.r.lines))

    async def test_log_file_failure_keeps_following_the_runner(self):
        """A log that can't be written (disk full) is reported; the update carries on."""
        os.makedirs(self.r.cfg.work_dir)
        real_open = open

        def failing_open(path, *a, **kw):
            if str(path).endswith(".log"):
                raise OSError(28, "No space left on device")
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", failing_open):
            self.start("exit0")
            await self.finish()
        self.assertEqual(self.r.state["status"], "succeeded")
        self.assertTrue(any("log" in ln[2] and "No space" in ln[2] for ln in self.r.lines))

    async def test_summary_and_history(self):
        self.start("exit3")
        await self.finish()
        runs = self.r.history(("Hill",))
        self.assertEqual(len(runs), 1)
        self.assertEqual((runs[0]["node"], runs[0]["status"], runs[0]["has_log"]), ("Hill", "failed", True))
        with open(os.path.join(self.r.cfg.work_dir, runs[0]["id"] + ".json")) as f:
            self.assertEqual(json.load(f)["exit_code"], 3)
        self.assertIn("[package] ok", self.r.run_log(runs[0]["id"]))
        with self.assertRaises(ValueError):
            self.r.run_log("../../etc/passwd")

    async def test_history_marks_a_run_cut_short_by_a_restart(self):
        os.makedirs(self.r.cfg.work_dir)
        Path(self.r.cfg.work_dir, "20261201-020000-Hill-Top.log").write_text("$ runner\n")
        runs = self.r.history(("Hill Top",))
        self.assertEqual((runs[0]["node"], runs[0]["status"]), ("Hill Top", "interrupted"))


if __name__ == "__main__":
    unittest.main()
