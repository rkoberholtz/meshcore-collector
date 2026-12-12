"""Renaming a node keeps everything the collector holds under its name; a node that is being
updated can't be renamed or deleted until the update has finished."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import meshcore_influx as mi  # noqa: E402

CONFIG = """
[poll]
state_file = "{d}/state.json"

[[repeater]]
name = "Relay"
password = "pw"

[[repeater]]
name = "Hill"
password = "pw"
"""


class Rename(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        (d / "config.toml").write_text(CONFIG.format(d=d))
        # a relay whose forwarding was switched on for an update, not yet set back
        (d / "forwarding-restore.json").write_text(json.dumps(
            {"Relay": {"repeat": "off", "attempts": 0, "next_try": 0, "error": None}}))
        self.col = mi.Collector(str(d / "config.toml"))
        self.d = d

    def raw_with(self, renames=(), drop=()):
        raw = json.loads(json.dumps(self.col.raw))
        raw["repeater"] = [{**r, "name": dict(renames).get(r["name"], r["name"])}
                           for r in raw["repeater"] if r["name"] not in drop]
        return raw

    def update(self, raw, renamed=None):
        asyncio.run(self.col.update_config(raw, renamed))

    def test_rename_keeps_the_pending_forwarding_restore(self):
        self.update(self.raw_with({"Relay": "Relay 2"}), {"Relay": "Relay 2"})
        self.assertEqual(list(self.col.forwarding_restore), ["Relay 2"])
        saved = json.loads((self.d / "forwarding-restore.json").read_text())
        self.assertEqual(list(saved), ["Relay 2"])

    def test_rename_keeps_a_queued_poll(self):
        self.col.request_poll("Hill")
        self.update(self.raw_with({"Hill": "Hill Top"}), {"Hill": "Hill Top"})
        self.assertEqual(self.col.force, {"Hill Top"})

    def test_delete_drops_a_queued_poll(self):
        self.col.request_poll("Hill")
        self.update(self.raw_with(drop=["Hill"]))
        self.assertEqual(self.col.force, set())

    def test_a_node_being_updated_cannot_be_renamed_or_deleted(self):
        self.col.rollout.state = {"status": "running", "node": "Hill", "relay": "Relay"}
        for raw, renamed in ((self.raw_with({"Hill": "Hill Top"}), {"Hill": "Hill Top"}),
                             (self.raw_with({"Relay": "Relay 2"}), {"Relay": "Relay 2"}),
                             (self.raw_with(drop=["Hill"]), None)):
            with self.assertRaisesRegex(ValueError, "being updated"):
                self.update(raw, renamed)
        self.assertEqual([n.name for n in self.col.cfg.nodes], ["Relay", "Hill"])
        self.assertIn('name = "Hill"', (self.d / "config.toml").read_text())

    def test_a_node_between_steps_cannot_be_renamed(self):
        self.col.chain = {"node": "Hill", "steps": [{"tag": "b"}, {"tag": "c"}], "step": 0}
        with self.assertRaisesRegex(ValueError, "being updated"):
            self.update(self.raw_with({"Hill": "Hill Top"}), {"Hill": "Hill Top"})

    def test_other_nodes_can_change_during_an_update(self):
        self.col.rollout.state = {"status": "running", "node": "Hill"}
        self.update(self.raw_with({"Relay": "Relay 2"}), {"Relay": "Relay 2"})
        self.assertEqual([n.name for n in self.col.cfg.nodes], ["Relay 2", "Hill"])


if __name__ == "__main__":
    unittest.main()
