"""tempradio2_ota.py cleanup after an update: only log in when something needs putting
back, retry a refused login, and say exactly what was left changed when it can't."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from meshcore import EventType

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import tempradio2_ota as t2  # noqa: E402

KEY = "bc972bd3ea84" + "0" * 52


class FakeNodeMC:
    """Logins scripted (ok / silent); CLI set/get answered from a settings dict."""

    def __init__(self, logins, settings=None):
        self.logins, self.settings, self.sent, self.queue, self.subs = list(logins), dict(settings or {}), [], [], []
        self.login_calls = 0
        self.commands = SimpleNamespace(send_login_sync=self.send_login_sync, send_cmd=self.send_cmd,
                                        get_msg=self.get_msg)

    def subscribe(self, et, cb, attribute_filters=None):
        self.subs.append((et, cb))
        return self.subs[-1]

    def unsubscribe(self, sub):
        self.subs.remove(sub)

    async def send_login_sync(self, contact, pwd, timeout=0, min_timeout=0):
        self.login_calls += 1
        ok = self.logins.pop(0) == "ok" if self.logins else False
        return SimpleNamespace(type=EventType.LOGIN_SUCCESS) if ok else None

    async def send_cmd(self, contact, cmd, timestamp=None):
        self.sent.append(cmd)
        parts = cmd.split()
        if parts[0] == "set":
            self.settings[parts[1]] = parts[2]
            text = "OK"
        elif parts[0] == "get":
            text = f"> {self.settings.get(parts[1], '?')}"
        else:
            text = "OK"
        self.queue.append(SimpleNamespace(type=EventType.CONTACT_MSG_RECV,
                                          payload={"pubkey_prefix": KEY[:12], "txt_type": 1, "text": text}))
        return SimpleNamespace(type=EventType.MSG_SENT)

    async def get_msg(self):
        return self.queue.pop(0) if self.queue else SimpleNamespace(type=EventType.NO_MORE_MSGS)


def cleanup(mc, **flags):
    node = t2.Node(mc, {"public_key": KEY, "adv_name": "KM-Test"}, "pw", radio="the OTA radio X (192.0.2.7)", pause=0)
    out = []
    args = dict(pulled=False, installed=True, node_temp=True, changed={})
    args.update(flags)
    with mock.patch.object(t2, "say", out.append), mock.patch.object(t2.asyncio, "sleep", mock.AsyncMock()):
        asyncio.run(t2.cleanup_node(node, wait=0, **args))
    return out


class Cleanup(unittest.TestCase):
    def test_nothing_to_restore_after_a_verified_install(self):
        mc = FakeNodeMC(["ok"])
        out = cleanup(mc, installed=True, node_temp=True, pulled=True, changed={})
        self.assertEqual(mc.login_calls, 0)
        self.assertFalse([l for l in out if l.startswith("warning")])

    def test_settings_restored(self):
        mc = FakeNodeMC(["ok"], {"tx.reply": "auto", "radio2.cross": "auto"})
        out = cleanup(mc, changed={"tx.reply": "both", "radio2.cross": "off"})
        self.assertEqual(mc.settings, {"tx.reply": "both", "radio2.cross": "off"})
        self.assertFalse([l for l in out if l.startswith("warning")])

    def test_a_refused_login_is_tried_again(self):
        mc = FakeNodeMC(["silent"] * 3 + ["ok"], {"tx.reply": "auto"})
        out = cleanup(mc, changed={"tx.reply": "both"})
        self.assertEqual(mc.settings["tx.reply"], "both")
        self.assertTrue(any("trying again" in l for l in out))
        self.assertFalse([l for l in out if l.startswith("warning")])

    def test_warning_names_what_was_left_changed(self):
        mc = FakeNodeMC([], {"tx.reply": "auto", "radio2.cross": "auto"})
        out = cleanup(mc, changed={"tx.reply": "both", "radio2.cross": "off"})
        warn = [l for l in out if l.startswith("warning")]
        self.assertEqual(len(warn), 1)
        self.assertIn("tx.reply is still auto (was both)", warn[0])
        self.assertIn("radio2.cross is still auto (was off)", warn[0])
        self.assertIn("set them back by hand", warn[0])
        self.assertNotIn("second profile", warn[0])     # the install rebooted the node

    def test_failed_update_leaves_profile_and_download(self):
        mc = FakeNodeMC([])
        out = cleanup(mc, installed=False, node_temp=True, pulled=True, changed={})
        warn = [l for l in out if l.startswith("warning")][0]
        self.assertIn("second profile", warn)
        self.assertIn("ota cancel", warn)


if __name__ == "__main__":
    unittest.main()
