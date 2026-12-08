"""Automatic updates and multi-step updates: the scheduler waits while a chain is between
steps, and a release too big for one LoRa delta is reached in LoRa-sized steps."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import meshcore_influx as mi  # noqa: E402


class Scheduler(unittest.TestCase):
    """service_auto_updates starts at most one automatic update, and never while another
    update holds the runner, including the gap between two steps of a chain."""

    def make(self, chain=None):
        col = mi.Collector.__new__(mi.Collector)
        sched = SimpleNamespace(nodes=(("A", ""), ("B", "")))
        col.cfg = SimpleNamespace(auto_update=SimpleNamespace(enabled=True, schedules=[sched]),
                                  rollout=SimpleNamespace(enabled=True))
        col.rollout = SimpleNamespace(running=False, state={})
        col._auto_task, col.stopping, col.polling, col.chain = None, False, None, chain
        col.started = []
        col.auto_status = lambda name, now=None: {"state": "start"}

        async def auto_start(sched, name, relay):
            col.started.append(name)
        col._auto_start = auto_start
        return col

    def service(self, col):
        async def go():
            col.service_auto_updates()
            await asyncio.sleep(0)
        asyncio.run(go())

    def test_idle_runner_starts_the_first_node(self):
        col = self.make()
        self.service(col)
        self.assertEqual(col.started, ["A"])

    def test_not_between_the_steps_of_a_chain(self):
        col = self.make(chain={"node": "X", "step": 0, "steps": [{}, {}]})
        self.service(col)
        self.assertEqual(col.started, [])

    def test_after_the_chain_ends(self):
        col = self.make(chain={"node": "X", "step": 0, "steps": [{}, {}]})
        self.service(col)
        col.chain = None
        self.service(col)
        self.assertEqual(col.started, ["A"])

    def test_not_while_a_run_is_going(self):
        col = self.make()
        col.rollout.running = True
        self.service(col)
        self.assertEqual(col.started, [])


if __name__ == "__main__":
    unittest.main()
