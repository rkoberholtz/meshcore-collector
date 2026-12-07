"""A multi-step update's state for the web UI: each finished step's result, the next step,
and why the chain stopped."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import meshcore_influx as mi  # noqa: E402

STEPS = [{"tag": "build-a", "version": "v1.19.0.1-hz.1.1"}, {"tag": "build-b", "version": "v1.20.0.1-hz.2.1"},
         {"tag": "build-c", "version": "v1.21.0.1-hz.3.1"}]


class FakeCollector:
    _show_chain = mi.Collector._show_chain
    _rollout_done = mi.Collector._rollout_done
    cancel_chain = mi.Collector.cancel_chain
    _end_chain = mi.Collector._end_chain

    def __init__(self, step=0, results=None):
        self.states, self.forwarding_restore, self.polled, self.next_started = {}, {}, [], 0
        self.rollout = SimpleNamespace(state={}, running=False)
        self.wake = asyncio.Event()
        self.chain = {"node": "N", "steps": STEPS, "step": step, "results": list(results or []),
                      "params": {"relay_name": None}}

    def _release_radio(self):
        pass

    def request_poll(self, name):
        self.polled.append(name)

    async def _chain_next(self, c):
        self.next_started += 1

    def finish(self, ok, took=3120):
        self.rollout.state.update(status="succeeded" if ok else "failed", started=1000.0, finished=1000.0 + took)
        self._rollout_done("N", ok)


def run(fn):
    async def go():
        fn()
        await asyncio.sleep(0)
    asyncio.run(go())


class ChainStatus(unittest.TestCase):
    def test_step_succeeds_and_more_follow(self):
        col = FakeCollector()
        run(lambda: col.finish(True))
        ch = col.rollout.state["chain"]
        self.assertEqual(ch["results"], [{"status": "succeeded", "took": 3120.0}])
        self.assertEqual((ch["step"], ch["of"]), (1, 3))
        self.assertIn("step 2 starts", ch["next"])
        self.assertEqual(col.next_started, 1)
        self.assertIsNotNone(col.chain)

    def test_step_fails_and_the_rest_are_dropped(self):
        col = FakeCollector(step=1, results=[{"status": "succeeded", "took": 60.0}])
        run(lambda: col.finish(False, took=90))
        ch = col.rollout.state["chain"]
        self.assertEqual([r["status"] for r in ch["results"]], ["succeeded", "failed"])
        self.assertIn("step 2 didn't complete", ch["error"])
        self.assertIsNone(col.chain)
        self.assertEqual(col.next_started, 0)

    def test_last_step_completes_the_chain(self):
        col = FakeCollector(step=2, results=[{"status": "succeeded", "took": 60.0}] * 2)
        run(lambda: col.finish(True))
        ch = col.rollout.state["chain"]
        self.assertEqual(len(ch["results"]), 3)
        self.assertNotIn("error", ch)
        self.assertIsNone(col.chain)                # done; the card keeps showing state["chain"]

    def test_cancel_between_steps_keeps_the_results(self):
        col = FakeCollector()
        run(lambda: col.finish(True))
        col.cancel_chain()
        ch = col.rollout.state["chain"]
        self.assertEqual(len(ch["results"]), 1)
        self.assertIn("cancelled", ch["error"])
        self.assertIsNone(col.chain)


if __name__ == "__main__":
    unittest.main()
