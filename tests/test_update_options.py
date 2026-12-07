"""update_options.py: each node's Updates… list worked out in the background, one node at a
time, with progress to show while the dialog waits."""
import asyncio
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import update_options as uo  # noqa: E402


class Recorder:
    """A compute function that waits for a release per call, so a test can look in between."""

    def __init__(self):
        self.calls, self.gates = [], {}

    async def __call__(self, name, progress):
        self.calls.append(name)
        progress(f"checking {name}")
        gate = self.gates.setdefault(name, asyncio.Event())
        await gate.wait()
        if name == "bad":
            raise RuntimeError("download failed")
        return {"node": name, "releases": [name]}

    def release(self, name):
        self.gates.setdefault(name, asyncio.Event()).set()


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


class Options(unittest.TestCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    def test_works_out_one_node_at_a_time_and_caches(self):
        async def go():
            rec = Recorder()
            opt = uo.UpdateOptions(rec)
            opt.want("A", 1)
            opt.want("B", 1)
            await settle()
            self.assertEqual(rec.calls, ["A"])
            self.assertEqual(opt.status("A"), {"state": "working", "text": "checking A", "since": opt.status("A")["since"]})
            self.assertEqual(opt.status("B"), {"state": "queued", "ahead": ["A"]})
            self.assertIsNone(opt.result("A", 1))
            rec.release("A")
            await settle()
            self.assertEqual(opt.result("A", 1), {"node": "A", "releases": ["A"]})
            self.assertEqual(rec.calls, ["A", "B"])
            rec.release("B")
            await settle()
            opt.want("A", 1)                         # cached: not worked out again
            await settle()
            self.assertEqual(rec.calls, ["A", "B"])
        self.run_async(go())

    def test_a_dialog_request_goes_to_the_front(self):
        async def go():
            rec = Recorder()
            opt = uo.UpdateOptions(rec)
            for n in ("A", "B", "C"):
                opt.want(n, 1)
            await settle()
            opt.want("C", 1, front=True)
            self.assertEqual(opt.status("C"), {"state": "queued", "ahead": ["A"]})
            rec.release("A")
            await settle()
            self.assertEqual(rec.calls, ["A", "C"])
            rec.release("C"), rec.release("B")
            await settle()
        self.run_async(go())

    def test_a_new_key_is_worked_out_again(self):
        async def go():
            rec = Recorder()
            opt = uo.UpdateOptions(rec)
            rec.release("A")
            opt.want("A", 1)
            await settle()
            self.assertIsNotNone(opt.result("A", 1))
            self.assertIsNone(opt.result("A", 2))      # new release or new running image
            opt.want("A", 2)
            await settle()
            self.assertEqual(rec.calls, ["A", "A"])
            self.assertIsNotNone(opt.result("A", 2))
        self.run_async(go())

    def test_an_error_is_kept_as_the_answer(self):
        async def go():
            rec = Recorder()
            opt = uo.UpdateOptions(rec)
            rec.release("bad"), rec.release("A")
            opt.want("bad", 1)
            opt.want("A", 1)
            await settle()
            self.assertEqual(opt.result("bad", 1), {"error": "download failed"})
            self.assertIsNotNone(opt.result("A", 1))   # the worker carried on
        self.run_async(go())

    def test_overview_for_the_ota_page(self):
        async def go():
            rec = Recorder()
            opt = uo.UpdateOptions(rec)
            self.assertEqual(opt.overview(), {"working": None, "queued": []})
            opt.want("A", 1)
            opt.want("B", 1)
            await settle()
            ov = opt.overview()
            self.assertEqual((ov["working"]["name"], ov["working"]["text"], ov["queued"]), ("A", "checking A", ["B"]))
            rec.release("A"), rec.release("B")
            await settle()
            self.assertEqual(opt.overview(), {"working": None, "queued": []})
        self.run_async(go())

    def test_idle_status(self):
        opt = uo.UpdateOptions(Recorder())
        self.assertEqual(opt.status("A"), {"state": "idle"})



import meshcore_influx as mi  # noqa: E402
from types import SimpleNamespace  # noqa: E402


class FakeUpdates:
    def __init__(self):
        self.release_list = [{"tag": "c", "version": "v3"}, {"tag": "b", "version": "v2"}]
        self.paths = 0

    def candidates(self, base_hash):
        return list(self.release_list) if base_hash else []

    async def check(self, ota, tag=""):
        return {"status": "needs_dfu" if tag == "c" else "ready", "latest_version": {"d": "v4", "c": "v3", "b": "v2"}[tag],
                "delta_bytes": 1000, "message": ""}

    async def lora_path(self, ota, tag, progress=None):
        self.paths += 1
        progress("delta v1 → v2")
        return {"hops": [{"tag": "b"}, {"tag": "c"}], "message": ""}


class FakeCollector:
    update_options_key = mi.Collector.update_options_key
    update_options_overview = getattr(mi.Collector, "update_options_overview", None)
    want_update_options = mi.Collector.want_update_options
    _work_out_update_options = mi.Collector._work_out_update_options

    def __init__(self):
        self.cfg = SimpleNamespace(updates=SimpleNamespace(enabled=True),
                                   nodes=[SimpleNamespace(name="R"), SimpleNamespace(name="NoImage")])
        self.states = {"R": mi.RepeaterState(), "NoImage": mi.RepeaterState()}
        self.states["R"].ota = {"base_hash": "A" * 16}
        self.states["R"].firmware = "x v1.0.0.1-hz.1.1"
        self.updates = FakeUpdates()
        self.update_options = uo.UpdateOptions(self._work_out_update_options)
        self.work_out_update_options = True


class Wiring(unittest.TestCase):
    def test_background_list_and_staleness(self):
        async def go():
            col = FakeCollector()
            seen = []
            real = col.update_options._compute
            async def spy(name, progress):
                return await real(name, lambda t: (seen.append(t), progress(t)))
            col.update_options._compute = spy
            col.want_update_options()                 # startup: only nodes with a known image
            await settle()
            self.assertEqual(col.update_options.status("NoImage"), {"state": "idle"})
            ans = col.update_options.result("R", col.update_options_key("R"))
            self.assertEqual([r["tag"] for r in ans["releases"]], ["c", "b"])
            self.assertEqual(ans["releases"][0]["lora_path"]["hops"], [{"tag": "b"}, {"tag": "c"}])
            self.assertIn("checking v3 (1 of 2)", seen)
            self.assertIn("looking for LoRa-sized steps to v3 (1 of 2): delta v1 → v2", seen)

            col.want_update_options()                 # nothing changed: not worked out again
            await settle()
            self.assertEqual(col.updates.paths, 1)

            col.updates.release_list.insert(0, {"tag": "d", "version": "v4"})   # a new release
            self.assertIsNone(col.update_options.result("R", col.update_options_key("R")))
            col.want_update_options()
            await settle()
            self.assertEqual(col.updates.paths, 2)

            col.states["R"].ota = {"base_hash": "B" * 16}                         # a new running image
            self.assertIsNone(col.update_options.result("R", col.update_options_key("R")))

            col.want_update_options(["NoImage"], front=True)                     # the dialog asks anyway
            await settle()
            self.assertEqual(col.update_options.result("NoImage", col.update_options_key("NoImage"))["releases"], [])
        asyncio.run(go())

    def test_overview_counts_nodes_with_a_current_list(self):
        async def go():
            col = FakeCollector()
            self.assertEqual(col.update_options_overview()["done"], 0)
            self.assertEqual(col.update_options_overview()["of"], 1)          # only nodes with a known image
            col.want_update_options()
            await settle()
            ov = col.update_options_overview()
            self.assertEqual((ov["done"], ov["of"], ov["working"], ov["queued"]), (1, 1, None, []))
            col.updates.release_list.insert(0, {"tag": "d", "version": "v4"})   # stale again
            self.assertEqual(col.update_options_overview()["done"], 0)
        asyncio.run(go())

    def test_off_for_once_mode_and_when_updates_are_off(self):
        col = FakeCollector()
        col.work_out_update_options = False
        col.want_update_options()                       # no running loop needed: nothing queued
        col.work_out_update_options, col.cfg.updates.enabled = True, False
        col.want_update_options()
        self.assertEqual(col.update_options.status("R"), {"state": "idle"})


if __name__ == "__main__":
    unittest.main()
