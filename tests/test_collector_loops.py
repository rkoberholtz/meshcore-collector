"""Release checks run apart from the radio loop; a settings read gives up on a silent node.

Run: python3 -m unittest discover tests
"""
import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import meshcore_influx as mi  # noqa: E402
import nodeconfig as ncfg  # noqa: E402


class FakeCollector:
    """What Collector.update_check_loop uses."""
    UPDATE_CHECK_GAP = 0.05

    def __init__(self, enabled=True, next_due=None, check=None):
        self.stopping = False
        self.cfg = SimpleNamespace(updates=SimpleNamespace(enabled=enabled))
        self.updates = SimpleNamespace(next_due=next_due or (lambda: time.time() + 3600))
        self._update_check_requested = False
        self._update_check_event = asyncio.Event()
        self.wake = asyncio.Event()
        self.checks = 0
        self._check = check

    async def check_updates(self):
        self._update_check_requested = False       # as Collector.check_updates does
        self.checks += 1
        if self.checks >= 1000:                    # a busy loop: end it so the test fails, not hangs
            self.stopping = True
        if self._check:
            await self._check(self)

    def request(self):
        mi.Collector.request_update_check(self)


async def run_loop(c, seconds, during=None):
    """Run the loop for `seconds` (with `during` alongside), then stop it."""
    task = asyncio.create_task(mi.Collector.update_check_loop(c))
    if during:
        await during()
    await asyncio.sleep(seconds)
    c.stopping = True
    c._update_check_event.set()
    await asyncio.wait_for(task, 1)


class UpdateCheckLoop(unittest.TestCase):
    def test_check_now_runs_while_the_radio_loop_is_busy(self):
        async def main():
            c = FakeCollector()
            radio = asyncio.create_task(asyncio.sleep(30))   # a long settings read in the main loop

            async def press_check_now():
                await asyncio.sleep(0.05)                    # the loop is idle, waiting
                c.request()
            await run_loop(c, 0.05, during=press_check_now)
            self.assertEqual(c.checks, 1)
            self.assertFalse(radio.done())
            self.assertTrue(c.wake.is_set())                 # the main loop acts on the result
            radio.cancel()
        asyncio.run(main())

    def test_due_check_runs_without_a_request(self):
        async def main():
            c = FakeCollector(next_due=lambda: time.time() - 1)
            c.updates.next_due = lambda: (time.time() + 3600) if c.checks else (time.time() - 1)
            await run_loop(c, 0.2)
            self.assertEqual(c.checks, 1)
        asyncio.run(main())

    def test_no_busy_loop_when_a_check_does_not_advance_next_due(self):
        async def main():
            c = FakeCollector(next_due=lambda: time.time() - 1)   # stays overdue
            await run_loop(c, 0.3)
            self.assertGreaterEqual(c.checks, 2)
            self.assertLessEqual(c.checks, 0.3 / c.UPDATE_CHECK_GAP + 2)
        asyncio.run(main())

    def test_no_checks_when_disabled_and_not_asked(self):
        async def main():
            c = FakeCollector(enabled=False, next_due=lambda: time.time() - 1)
            await run_loop(c, 0.3)
            self.assertEqual(c.checks, 0)
        asyncio.run(main())

    def test_requests_during_a_check_give_one_more_check(self):
        async def slow(c):
            if c.checks == 1:
                c.request()
                c.request()
                await asyncio.sleep(0.1)

        async def main():
            c = FakeCollector(check=slow)
            c.request()
            await run_loop(c, 0.4)
            self.assertEqual(c.checks, 2)
        asyncio.run(main())

    def test_a_failed_check_does_not_stop_the_loop(self):
        async def boom(c):
            raise RuntimeError("release server down")

        async def main():
            c = FakeCollector(check=boom)
            c.request()
            await asyncio.sleep(0)
            task = asyncio.create_task(mi.Collector.update_check_loop(c))
            await asyncio.sleep(0.1)
            c.request()
            await asyncio.sleep(0.1)
            c.stopping = True
            c._update_check_event.set()
            await asyncio.wait_for(task, 1)
            self.assertEqual(c.checks, 2)
        with self.assertLogs("meshcore_influx", "ERROR"):
            asyncio.run(main())

    def test_stops_promptly_while_waiting(self):
        async def main():
            c = FakeCollector()
            task = asyncio.create_task(mi.Collector.update_check_loop(c))
            await asyncio.sleep(0.05)
            c.stopping = True
            c._update_check_event.set()
            await asyncio.wait_for(task, 0.5)
            self.assertEqual(c.checks, 0)
        asyncio.run(main())


class FakeCli:
    def __init__(self, mc, contact, timeout):
        self.mc = mc

    async def start(self):
        pass

    def next_ts(self):
        return 0

    async def send(self, cmd, ts):
        self.mc.sent.append(cmd)
        return self.mc.replies.get(cmd)


def run_cli(replies, cmds, give_up_after):
    async def ensure_contacts(follow=True):
        pass
    mc = SimpleNamespace(sent=[], replies=replies, ensure_contacts=ensure_contacts)

    async def login(*args):
        return {}
    cfg = SimpleNamespace(retries=1, timeout=1)
    rpt = SimpleNamespace(name="Repeater-1")
    with mock.patch.object(mi, "find_contact", return_value={}), mock.patch.object(mi, "login", login), \
            mock.patch.object(mi, "CliSession", FakeCli):
        out = asyncio.run(mi.repeater_cli(mc, rpt, cfg, cmds, give_up_after=give_up_after))
    return out, mc.sent


class GiveUp(unittest.TestCase):
    CMDS = [f"get k{i}" for i in range(8)]

    def test_stops_after_n_unanswered_in_a_row(self):
        replies = {"get k0": "> 1", "get k3": "> 2"}     # k4, k5, k6 silent -> stop
        with self.assertLogs("meshcore_influx", "WARNING") as logs:
            out, sent = run_cli(replies, self.CMDS, 3)
        self.assertEqual(sent, self.CMDS[:7])
        self.assertEqual(out, ["> 1", None, None, "> 2", None, None, None])
        self.assertIn("not sending the other 1", "\n".join(logs.output))

    def test_a_reply_resets_the_count(self):
        replies = {"get k2": "> 1", "get k4": "> 1", "get k6": "> 1"}
        out, sent = run_cli(replies, self.CMDS, 3)
        self.assertEqual(sent, self.CMDS)
        self.assertEqual(len(out), 8)

    def test_silence_at_the_very_end_returns_every_reply(self):
        out, sent = run_cli({f"get k{i}": "> 1" for i in range(5)}, self.CMDS, 3)   # k5-k7 silent
        self.assertEqual(sent, self.CMDS)
        self.assertEqual(len(out), 8)

    def test_zero_never_gives_up(self):
        out, sent = run_cli({}, self.CMDS, 0)
        self.assertEqual(sent, self.CMDS)
        self.assertEqual(out, [None] * 8)


class ReadConfig(unittest.TestCase):
    def setUp(self):
        self.opts = [o for o in ncfg.options_for() if o.kind in ("bool", "int")][:6]
        self.assertEqual(len(self.opts), 6)
        old = {"v": 7, "raw": "7", "err": "", "unsupported": False}
        self.c = SimpleNamespace(
            CONFIG_READ_GIVE_UP=3,
            config_jobs={"Repeater-1": {"state": "reading", "done": 0, "total": 6, "no_reply": 0, "cmd": ""}},
            node_config={"Repeater-1": {"ts": 1.0, "opts": {o.key: dict(old) for o in self.opts}}},
            saved=0,
            repeater=lambda name: SimpleNamespace(firmware="", extra=()),
            _config_options=lambda rpt: tuple(self.opts),
        )
        self.c._save_node_config = lambda: setattr(self.c, "saved", self.c.saved + 1)

    def read(self, replies):
        async def node_cli(name, cmds, timeout, progress, give_up_after):
            self.assertEqual(give_up_after, 3)
            for i, r in enumerate(replies):
                progress(i, cmds[i], r)
            return replies
        self.c.node_cli = node_cli
        asyncio.run(mi.Collector._read_config(self.c, "Repeater-1"))
        return self.c.config_jobs["Repeater-1"], self.c.node_config["Repeater-1"]["opts"]

    def test_stopped_read_keeps_settings_it_never_asked(self):
        with self.assertLogs("meshcore_influx", "WARNING"):
            job, opts = self.read(["> 1", None, None, None])
        self.assertEqual(job["state"], "error")
        self.assertIn("2 of 6 not read", job["error"])
        self.assertEqual(job["done"], 4)
        self.assertEqual(self.c.saved, 1)
        self.assertEqual(opts[self.opts[0].key]["raw"], "1")              # read
        self.assertEqual(opts[self.opts[1].key]["err"], "no reply")       # asked, no answer
        for o in self.opts[4:]:                                           # never asked
            self.assertEqual(opts[o.key]["v"], 7)

    def test_complete_read_is_done(self):
        job, opts = self.read(["> 1"] * 6)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["error"] if "error" in job else "", "")


if __name__ == "__main__":
    unittest.main()
