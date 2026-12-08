"""Automatic updates and multi-step updates: the scheduler waits while a chain is between
steps, and a release too big for one LoRa delta is reached in LoRa-sized steps."""
import asyncio
import datetime as dt
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))                 # test_chain_status's ChainStart
import autoupdate as au  # noqa: E402
import meshcore_influx as mi  # noqa: E402

HOPS = [{"tag": "build-a", "version": "v1.19.0.1-hz.1.1", "delta_bytes": 1},
        {"tag": "build-b", "version": "v1.20.0.1-hz.2.1", "delta_bytes": 1}]
STEPS = [{"tag": h["tag"], "version": h["version"]} for h in HOPS]
NOW = dt.datetime(2026, 12, 7, 2, 30)                     # a Monday, inside the window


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



class Evaluate(unittest.TestCase):
    """autoupdate.evaluate for an update too big for one LoRa delta."""

    def run_eval(self, steps, status="needs_dfu", published=NOW - dt.timedelta(days=5), canary="",
                 canary_runs="build-b", release=""):
        sched = au.Schedule("S", ("mon",), "02:00", "05:00", soak_hours=72, canary=canary,
                            nodes=(("N", ""),), release=release)
        update = {"status": status, "latest_tag": "build-b"}
        return au.evaluate(sched, "N", update, True, {}, NOW, lambda tag: published if tag == "build-b" else None,
                           lambda node: canary_runs, steps)

    def test_steps_not_worked_out_yet(self):
        state, reason, _ = self.run_eval(None)
        self.assertEqual(state, "idle")
        self.assertIn("working out LoRa-sized steps", reason)

    def test_no_steps(self):
        state, reason, _ = self.run_eval([])
        self.assertEqual(state, "idle")
        self.assertIn("Bluetooth", reason)

    def test_steps_start_the_chain(self):
        self.assertEqual(self.run_eval(HOPS)[:2], ("start", "starting build-b in 2 steps"))

    def test_a_ready_update_ignores_steps(self):
        self.assertEqual(self.run_eval(None, status="ready")[:2], ("start", "starting build-b"))

    def test_soak_is_the_final_release(self):
        state, _, until = self.run_eval(HOPS, published=NOW - dt.timedelta(hours=1))
        self.assertEqual(state, "soaking")
        self.assertEqual(until, NOW + dt.timedelta(hours=71))

    def test_canary_must_run_the_final_release(self):
        self.assertEqual(self.run_eval(HOPS, canary="C", canary_runs="build-a")[0], "canary")
        self.assertEqual(self.run_eval(HOPS, canary="C", canary_runs="build-b")[0], "start")

    def test_pinned_release_too_big(self):
        self.assertEqual(self.run_eval(HOPS, release="build-b")[:2], ("start", "starting build-b in 2 steps"))

    def test_no_steps_says_why(self):
        sched = au.Schedule("S", ("mon",), "02:00", "05:00", nodes=(("N", ""),))
        state, reason, _ = au.evaluate(sched, "N", {"status": "needs_dfu", "latest_tag": "build-b"}, True, {},
                                       NOW, lambda tag: None, lambda node: "", [],
                                       "no release in between to step through")
        self.assertEqual(state, "idle")
        self.assertIn("no LoRa-sized steps (no release in between to step through)", reason)

    def test_failed_to_work_out_steps_says_so(self):
        sched = au.Schedule("S", ("mon",), "02:00", "05:00", nodes=(("N", ""),))
        state, reason, _ = au.evaluate(sched, "N", {"status": "needs_dfu", "latest_tag": "build-b"}, True, {},
                                       NOW, lambda tag: None, lambda node: "", None, "", "motatool: boom")
        self.assertEqual(state, "idle")
        self.assertIn("couldn't work out LoRa-sized steps: motatool: boom", reason)
        self.assertNotIn("Bluetooth", reason)


class LoraSteps(unittest.TestCase):
    """_lora_steps reads the node's Updates… list: (steps, why there are none, error)."""

    def steps(self, answer):
        col = mi.Collector.__new__(mi.Collector)
        col.update_options = SimpleNamespace(result=lambda name, key: answer)
        col.update_options_key = lambda name: "k"
        col.asked = []
        col.want_update_options = lambda names: col.asked.extend(names)
        return col._lora_steps("N", "build-b"), col.asked

    def test_not_worked_out_yet_asks_for_it(self):
        self.assertEqual(self.steps(None), ((None, "", ""), ["N"]))

    def test_error(self):
        self.assertEqual(self.steps({"error": "motatool: boom"})[0], (None, "", "motatool: boom"))

    def test_steps(self):
        row = {"tag": "build-b", "lora_path": {"hops": HOPS, "message": ""}}
        self.assertEqual(self.steps({"releases": [row]})[0], (HOPS, "", ""))

    def test_no_steps_keeps_the_message(self):
        row = {"tag": "build-b", "lora_path": {"hops": [], "message": "the bootloader can't apply deltas"}}
        self.assertEqual(self.steps({"releases": [row]})[0], ([], "the bootloader can't apply deltas", ""))

    def test_release_not_in_the_list(self):
        self.assertEqual(self.steps({"releases": []})[0], ([], "build-b is not in the Updates… list", ""))


class FakeUpdates:
    def __init__(self, hops=HOPS, first_status="ready"):
        self.hops, self.first_status = hops, first_status

    async def lora_path(self, ota, tag):
        return {"hops": list(self.hops), "message": "" if self.hops else "no release in between to step through"}

    async def check(self, ota, tag=None):
        return {"status": self.first_status if tag == HOPS[0]["tag"] else "ready", "latest_tag": tag,
                "message": "motatool: boom" if self.first_status != "ready" else ""}


def collector(updates=None, failures=0):
    col = mi.Collector.__new__(mi.Collector)
    col.cfg = SimpleNamespace(rollout=SimpleNamespace(method="tempradio2"))
    col.updates = updates or FakeUpdates()
    col.states = {"N": SimpleNamespace(ota={"base_hash": "H0"}, update={"status": "needs_dfu", "latest_tag": "build-b"},
                                       pinned={}, firmware="fw", ota_checked=1.0, firmware_checked=1.0,
                                       auto={"failures": failures, "paused": False})}
    col.rollout = SimpleNamespace(running=False, state={})
    col.chain, col.polling, col.forwarding_restore = None, None, {}
    col.wake = asyncio.Event()
    col.saved, col.started = 0, []

    def save():
        col.saved += 1
    col._save_state = save
    return col


class AutoStart(unittest.TestCase):
    """_auto_start runs a chain when the update is too big for one LoRa delta."""

    def start(self, col):
        sched = au.Schedule("Weekly", au.DAYS, "00:00", "23:59", nodes=(("N", ""),))

        async def start_rollout(name, **kw):
            col.started.append(kw)
        col.start_rollout = start_rollout
        asyncio.run(col._auto_start(sched, "N", ""))
        return col.states["N"].auto

    def test_starts_the_first_step_with_the_steps_and_the_schedule(self):
        col = collector()
        auto = self.start(col)
        kw = col.started[0]
        self.assertEqual(kw["update"]["latest_tag"], "build-a")
        self.assertEqual(kw["chain"], STEPS)
        self.assertEqual(kw["auto"], "Weekly")
        self.assertEqual((auto["last"]["tag"], auto["last"]["result"]), ("build-b", "running"))

    def test_no_steps_any_more_is_could_not_start(self):
        col = collector(FakeUpdates(hops=[]), failures=1)
        auto = self.start(col)
        self.assertEqual(col.started, [])
        self.assertIn("could not start: no LoRa-sized steps", auto["last"]["result"])
        self.assertEqual((auto["failures"], auto["paused"]), (1, False))     # nothing ran: not counted

    def test_first_step_not_ready_is_could_not_start(self):
        col = collector(FakeUpdates(first_status="error"))
        auto = self.start(col)
        self.assertEqual(col.started, [])
        self.assertIn("motatool: boom", auto["last"]["result"])

    def test_a_ready_update_is_one_run(self):
        col = collector()
        col.states["N"].update = {"status": "ready", "latest_tag": "build-b"}
        self.start(col)
        self.assertIsNone(col.started[0]["chain"])
        self.assertEqual(col.started[0]["update"]["latest_tag"], "build-b")


class Counting(unittest.TestCase):
    """A multi-step automatic update is one try: counted when it ends or stops."""

    def make(self, failures=1, auto="Weekly", step=0):
        col = collector(failures=failures)
        col.chain = {"node": "N", "steps": STEPS + [{"tag": "build-c", "version": "v3"}], "step": step,
                     "results": [], "started": 1.0,
                     "params": {"temp_radio": "", "temp_minutes": None, "relay_name": "", "method": "", "auto": auto}}
        col._release_radio = lambda: None
        col.request_poll = lambda name: None
        col.next_steps = 0

        async def chain_next(c):
            col.next_steps += 1
        col._chain_next = chain_next
        return col

    def finish(self, col, ok):
        col.rollout.state = {"status": "succeeded" if ok else "failed", "started": 1.0, "finished": 2.0,
                             "auto": col.chain["params"]["auto"]}

        async def go():
            col._rollout_done("N", ok)
            await asyncio.sleep(0)
        asyncio.run(go())
        return col.states["N"].auto

    def test_a_step_done_does_not_clear_failures(self):
        col = self.make(failures=1)
        auto = self.finish(col, True)
        self.assertEqual(auto["failures"], 1)
        self.assertEqual(auto["last"]["result"], "step 1 of 3 installed")
        self.assertEqual(col.next_steps, 1)

    def test_a_failed_step_is_one_failure(self):
        col = self.make(failures=1, step=1)
        auto = self.finish(col, False)
        self.assertEqual((auto["failures"], auto["paused"]), (2, True))

    def test_the_last_step_clears_failures(self):
        col = self.make(failures=1, step=2)
        auto = self.finish(col, True)
        self.assertEqual((auto["failures"], auto["last"]["result"]), (0, "succeeded"))

    def test_cancel_between_steps_is_one_failure(self):
        col = self.make(failures=0)
        self.finish(col, True)
        col.cancel_chain()
        auto = col.states["N"].auto
        self.assertEqual(auto["failures"], 1)
        self.assertIn("cancelled before step 2", auto["last"]["result"])
        self.assertIsNone(col.chain)

    def test_a_manual_chain_is_not_counted(self):
        col = self.make(failures=1, auto="")
        auto = self.finish(col, True)
        self.assertEqual(auto["failures"], 0)          # a manual install clears failures, as before
        col.cancel_chain()
        self.assertEqual((auto["failures"], auto.get("last")), (0, None))


class NextStep(unittest.TestCase):
    """_chain_next starts the next step as the same automatic update, or counts it."""

    def run_next(self, col, fail=False):
        c = col.chain
        c["results"].append({"status": "succeeded", "took": 1.0})
        col.rollout.state = {"to_hash": "H1", "status": "succeeded"}
        col.states["N"].ota = {"base_hash": "H1"}

        async def start_rollout(name, **kw):
            if fail:
                raise RuntimeError("the OTA radio isn't ready")
            col.started.append(kw)
        col.start_rollout = start_rollout

        async def no_wait(s):
            return None
        with mock.patch.object(mi.asyncio, "sleep", no_wait):
            asyncio.run(mi.Collector._chain_next(col, c))      # make() stubs it on the instance
        return col.states["N"].auto

    def test_next_step_keeps_the_schedule(self):
        col = Counting.make(self, failures=0)
        self.run_next(col)
        self.assertEqual(col.started[0]["auto"], "Weekly")
        self.assertTrue(col.started[0]["_next_step"])
        self.assertEqual(col.chain["step"], 1)

    def test_next_step_that_does_not_start_is_one_failure(self):
        col = Counting.make(self, failures=1)
        auto = self.run_next(col, fail=True)
        self.assertEqual((auto["failures"], auto["paused"]), (2, True))
        self.assertIn("step 2 didn't start", auto["last"]["result"])
        self.assertIsNone(col.chain)


class StartRolloutAuto(unittest.TestCase):
    def test_auto_is_on_the_run_and_kept_for_later_steps(self):
        from test_chain_status import ChainStart
        col = ChainStart.make(self)
        asyncio.run(col.start_rollout("N", update={}, chain=STEPS, auto="Weekly"))
        self.assertEqual(col.rollout.state["auto"], "Weekly")
        self.assertEqual(col.chain["params"]["auto"], "Weekly")
        col.chain["step"] = 1
        asyncio.run(col.start_rollout("N", update={}, _next_step=True, **col.chain["params"]))
        self.assertEqual(col.rollout.state["auto"], "Weekly")

    def test_by_hand_has_no_auto(self):
        from test_chain_status import ChainStart
        col = ChainStart.make(self)
        asyncio.run(col.start_rollout("N", update={}))
        self.assertNotIn("auto", col.rollout.state)



class WebInstall(unittest.TestCase):
    """The Updates… dialog's multi-step install goes through Collector.lora_chain too."""

    def install(self, hops, tag="build-a"):
        import web as w
        col = collector(FakeUpdates(hops=hops))
        col.lora_chain = mi.Collector.lora_chain.__get__(col)
        col.updates.candidates = lambda base, limit=50: [{"tag": "build-b"}, {"tag": "build-a"}]

        async def start_rollout(name, *a, **kw):
            col.started.append(kw)
        col.start_rollout = start_rollout
        api = w.Api(col, None)

        async def body(request):
            return {"tag": tag, "chain_to": "build-b"}
        api._json = body
        try:
            asyncio.run(api.install(SimpleNamespace(match_info={"name": "N"})))
        except w.web.HTTPBadRequest as e:
            return col, e.text
        return col, None

    def test_chain(self):
        col, err = self.install(HOPS)
        self.assertIsNone(err)
        self.assertEqual(col.started[0]["chain"], STEPS)
        self.assertEqual(col.started[0]["update"]["latest_tag"], "build-a")

    def test_steps_changed(self):
        col, err = self.install(HOPS[1:], tag="build-a")
        self.assertIn("the steps changed", err)
        self.assertEqual(col.started, [])

    def test_no_path(self):
        col, err = self.install([])
        self.assertIn("no LoRa path to build-b through build-a", err)
        self.assertIn("no release in between", err)


if __name__ == "__main__":
    unittest.main()
