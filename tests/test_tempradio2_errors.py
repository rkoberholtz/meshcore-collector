"""tempradio2_ota.py failure messages say which radio failed: the node being updated or the
OTA radio that talks to it."""
import asyncio
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

from meshcore import EventType

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import tempradio2_ota as t2  # noqa: E402

KEY = "bc972bd3ea84" + "0" * 52


class FakeMC:
    """Only what Node uses. `login` scripts each send_login_sync: ok, refused, silent, unsent."""

    def __init__(self, logins, replies=()):
        self.logins, self.replies, self.subs = list(logins), list(replies), []
        self.commands = SimpleNamespace(send_login_sync=self.send_login_sync, send_cmd=self.send_cmd,
                                        get_msg=self.get_msg)

    def subscribe(self, event_type, callback, attribute_filters=None):
        sub = (event_type, callback)
        self.subs.append(sub)
        return sub

    def unsubscribe(self, sub):
        self.subs.remove(sub)

    def emit(self, event_type):
        for et, cb in list(self.subs):
            if et == event_type:
                cb(SimpleNamespace(type=event_type, payload={}))

    async def send_login_sync(self, contact, pwd, timeout=0, min_timeout=0):
        outcome = self.logins.pop(0)
        if outcome.startswith("rejected:"):            # the companion answers with an error code
            for et, cb in list(self.subs):
                if et == EventType.ERROR:
                    cb(SimpleNamespace(type=et, payload={"error_code": int(outcome[9:])}))
            return None
        if outcome != "unsent":
            self.emit(EventType.MSG_SENT)
        if outcome == "refused":
            self.emit(EventType.LOGIN_FAILED)
        return SimpleNamespace(type=EventType.LOGIN_SUCCESS) if outcome == "ok" else None

    async def send_cmd(self, contact, cmd, timestamp=None):
        return None                                   # the OTA radio did not take the command

    async def get_msg(self):
        return None


def node(mc):
    n = t2.Node(mc, {"public_key": KEY, "adv_name": "KM-Test"}, "pw",
                radio="the OTA radio Collector (192.0.2.7)", pause=0)
    return n


def run(coro):
    return asyncio.run(coro)


class Login(unittest.TestCase):
    def test_ok_after_a_silent_try(self):
        mc = FakeMC(["silent", "ok"])
        self.assertTrue(run(node(mc).login()))
        self.assertEqual(mc.subs, [])                 # subscriptions are removed

    def test_wrong_password_blames_the_node(self):
        mc = FakeMC(["refused", "ok"])
        n = node(mc)
        self.assertFalse(run(n.login()))
        self.assertEqual(mc.logins, ["ok"])           # a refusal is not retried
        self.assertIn("KM-Test refused the login", n.why)
        self.assertIn("admin password", n.why)
        self.assertEqual(mc.subs, [])

    def test_nothing_sent_blames_the_ota_radio(self):
        n = node(FakeMC(["unsent"] * 3))
        self.assertFalse(run(n.login()))
        self.assertIn("the OTA radio Collector (192.0.2.7) did not send", n.why)
        self.assertNotIn("password", n.why)

    def test_rejection_reports_the_companions_error_code(self):
        n = node(FakeMC(["rejected:4"] * 3))
        self.assertFalse(run(n.login()))
        self.assertIn("the OTA radio Collector (192.0.2.7) refused to send the login", n.why)
        self.assertIn("error 4", n.why)

    def test_no_reply_names_both_ends(self):
        n = node(FakeMC(["unsent", "silent", "silent"]))
        self.assertFalse(run(n.login()))
        self.assertIn("no reply from KM-Test", n.why)
        self.assertIn("the OTA radio Collector (192.0.2.7)", n.why)
        self.assertNotIn("password", n.why)

    def test_subscriptions_removed_when_the_send_raises(self):
        mc = FakeMC([])
        with self.assertRaises(IndexError):
            run(node(mc).login(tries=1))
        self.assertEqual(mc.subs, [])


class Commands(unittest.TestCase):
    def test_no_reply_names_the_node_and_the_radio(self):
        with self.assertRaises(t2.Fail) as e:
            run(node(FakeMC([])).must("ota self", timeout=0.01))
        self.assertIn("KM-Test", str(e.exception))
        self.assertIn("the OTA radio Collector (192.0.2.7)", str(e.exception))


class Source(unittest.TestCase):
    def test_no_failure_says_just_the_node_or_the_ota_radio(self):
        """Every Fail and warning names the node or the OTA radio, not "the node"/"the OTA radio"."""
        src = (HERE / "tempradio2_ota.py").read_text()
        bare = [m.group(0) for m in re.finditer(r'(?:Fail\(|warning: )[^\n]*', src)
                if re.search(r"\bthe (node|OTA radio)\b(?! \{| to update)", m.group(0))]
        self.assertEqual(bare, [])


if __name__ == "__main__":
    unittest.main()
