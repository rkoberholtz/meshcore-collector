"""The web API against a real Collector on a temporary config file: sign-in and sessions,
secrets that never reach the browser, and config edits that are saved and applied."""
import copy
import os
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import meshcore_influx as mi  # noqa: E402
import web  # noqa: E402

PASSWORD = "correct horse"
CONFIG = """
[influxdb]
url = "http://influx:8086"
org = "home"
bucket = "meshcore"
token = "influx-secret"

[poll]
state_file = "{d}/state.json"
interval_seconds = 900

[updates]
enabled = false
repo = "https://git.example.com/me/firmware"
token = "forge-secret"

[web]
password_hash = "{h}"

[auto_update]
enabled = false

[[auto_update.schedules]]
name = "Nights"
days = ["mon"]
start = "02:00"
end = "04:00"
canary = "Hill"
nodes = [{{name = "Hill"}}, {{name = "Ridge", relay = "Hill"}}]

[[radios]]
name = "Poller"
type = "tcp"
host = "10.0.0.5"
port = 5000
roles = ["poll"]

[[radios]]
name = "Phone link"
type = "ble"
address = "AA:BB:CC:DD:EE:FF"
pin = "123456"
roles = []

[[repeater]]
name = "Hill"
password = "hill-admin"

[[repeater]]
name = "Ridge"
password = "ridge-admin"
"""


class Api(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.path = d / "config.toml"
        self.path.write_text(CONFIG.format(d=d, h=mi.hash_password(PASSWORD)))
        self.col = mi.Collector(str(self.path))
        self.app = web.build_app(self.col, mi.LogBuffer())
        self.api = self.app["api"]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        # a wrong password waits before it answers; not here
        patcher = mock.patch.object(web.asyncio, "sleep", mock.AsyncMock())
        self.slept = patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    def saved(self) -> dict:
        return tomllib.loads(self.path.read_text())

    async def login(self, password=PASSWORD, client=None):
        return await (client or self.client).post("/api/login", json={"password": password})

    async def second_client(self):
        c = TestClient(TestServer(self.app))
        await c.start_server()
        self.addAsyncCleanup(c.close)
        return c

    # ---- sign-in and sessions
    async def test_api_needs_a_session(self):
        r = await self.client.get("/api/status")
        self.assertEqual(r.status, 401)
        r = await self.client.get("/api/session")
        self.assertEqual(await r.json(), {"authed": False, "password_set": True})

    async def test_right_password_signs_in(self):
        r = await self.login()
        self.assertEqual(r.status, 200)
        self.assertIn("httponly", r.headers["Set-Cookie"].lower())
        self.assertIn("samesite=strict", r.headers["Set-Cookie"].lower())
        r = await self.client.get("/api/status")
        self.assertEqual(r.status, 200)
        self.assertEqual([n["name"] for n in (await r.json())["nodes"]], ["Hill", "Ridge"])
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")

    async def test_wrong_password_waits_longer_each_time_and_resets(self):
        for want in (1, 2):
            r = await self.login("nope")
            self.assertEqual(r.status, 401)
            self.assertEqual(self.slept.await_args.args[0], want)
        await self.login()
        self.assertEqual(self.api.fail_delay, 0)

    async def test_login_must_be_json(self):
        r = await self.client.post("/api/login", data={"password": PASSWORD})
        self.assertEqual(r.status, 415)

    async def test_no_password_set_refuses_sign_in(self):
        self.col.cfg.web.pop("password_hash")
        r = await self.login()
        self.assertEqual(r.status, 403)

    async def test_expired_session_is_refused_and_forgotten(self):
        await self.login()
        tok = next(iter(self.api.sessions))
        self.api.sessions[tok] = time.time() - 1
        r = await self.client.get("/api/status")
        self.assertEqual(r.status, 401)
        self.assertNotIn(tok, self.api.sessions)

    async def test_logout_ends_the_session(self):
        await self.login()
        await self.client.post("/api/logout", json={})
        self.assertEqual((await self.client.get("/api/status")).status, 401)
        self.assertEqual(self.api.sessions, {})

    async def test_password_change_keeps_only_this_session(self):
        other = await self.second_client()
        await self.login(client=other)
        await self.login()
        r = await self.client.post("/api/password", json={"current": "nope", "new": "long enough"})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/password", json={"current": PASSWORD, "new": "short"})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/password", json={"current": PASSWORD, "new": "a new passphrase"})
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.client.get("/api/status")).status, 200)
        self.assertEqual((await other.get("/api/status")).status, 401)
        self.assertTrue(mi.verify_password("a new passphrase", self.saved()["web"]["password_hash"]))
        self.assertEqual((await self.login(PASSWORD, client=other)).status, 401)

    async def test_changes_must_be_json_even_without_a_body(self):
        """A form post or a bare request from another page on the same host (another port
        counts as the same site, so the session cookie goes along) changes nothing."""
        await self.login()
        for method, path in (("POST", "/api/nodes/Hill/poll"), ("DELETE", "/api/nodes/Hill"),
                             ("POST", "/api/rollout/cancel"), ("POST", "/api/companion/advert"),
                             ("POST", "/api/logout"), ("PUT", "/api/config/poll")):
            for kw in ({}, {"data": "x=1", "headers": {"Content-Type": "application/x-www-form-urlencoded"}},
                       {"data": "{}", "headers": {"Content-Type": "text/plain"}}):
                with self.subTest(method=method, path=path, kw=kw):
                    r = await self.client.request(method, path, **kw)
                    self.assertEqual(r.status, 415)
        self.assertEqual(self.col.force, set())
        self.assertEqual([n["name"] for n in self.saved()["repeater"]], ["Hill", "Ridge"])
        self.assertEqual((await self.client.get("/api/status")).status, 200)      # still signed in
        r = await self.client.post("/api/nodes/Hill/poll", json={})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.col.force, {"Hill"})

    # ---- secrets never reach the browser
    async def test_config_masks_every_secret(self):
        await self.login()
        cfg = await (await self.client.get("/api/config")).json()
        self.assertEqual(cfg["influxdb"]["token"], web.SECRET)
        self.assertEqual(cfg["updates"]["token"], web.SECRET)
        self.assertEqual({n["name"]: n["password"] for n in cfg["nodes"]}, {"Hill": web.SECRET, "Ridge": web.SECRET})
        self.assertEqual(next(r for r in cfg["radios"] if r["type"] == "ble")["pin"], web.SECRET)
        self.assertNotIn("password_hash", cfg["web"])
        text = str(cfg)
        for secret in ("influx-secret", "forge-secret", "hill-admin", "123456"):
            self.assertNotIn(secret, text)

    async def test_masked_secret_keeps_the_stored_one(self):
        await self.login()
        r = await self.client.put("/api/config/influxdb", json={"url": "http://influx2:8086", "token": web.SECRET,
                                                                "org": "home", "bucket": "meshcore"})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.saved()["influxdb"], {"url": "http://influx2:8086", "token": "influx-secret",
                                                    "org": "home", "bucket": "meshcore"})
        await self.client.put("/api/config/influxdb", json={"token": "new-token"})
        self.assertEqual(self.saved()["influxdb"]["token"], "new-token")

    async def test_section_edit_keeps_settings_the_ui_does_not_manage(self):
        await self.login()
        state_file = self.saved()["poll"]["state_file"]
        r = await self.client.put("/api/config/poll", json={"interval_seconds": 600, "retries": ""})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.saved()["poll"], {"interval_seconds": 600, "state_file": state_file})
        self.assertEqual(self.col.cfg.nodes[0].interval, 600)      # applied, not only saved

    async def test_invalid_values_are_refused_and_nothing_is_saved(self):
        await self.login()
        before = self.path.read_text()
        r = await self.client.put("/api/config/poll", json={"interval_seconds": "soon"})
        self.assertEqual(r.status, 400)
        r = await self.client.put("/api/config/poll", json={"interval_seconds": 5})
        self.assertEqual(r.status, 400)
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual((await self.client.put("/api/config/web", json={})).status, 404)

    # ---- edits made to the file by hand meanwhile
    def hand_edit(self, old, new):
        st = self.path.stat()
        self.path.write_text(self.path.read_text().replace(old, new))
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))

    async def test_a_save_built_before_a_hand_edit_is_refused_and_the_edit_kept(self):
        raw = copy.deepcopy(self.col.raw)          # what a request built its change on
        raw["poll"]["interval_seconds"] = 600
        self.hand_edit("interval_seconds = 900", "interval_seconds = 1200")
        with self.assertRaises(mi.ConfigChanged):
            await self.col.update_config(raw)
        self.assertEqual(self.saved()["poll"]["interval_seconds"], 1200)
        self.assertEqual(self.col.cfg.nodes[0].interval, 1200)        # the hand edit is applied
        await self.col.update_config(copy.deepcopy(self.col.raw))   # built on the new file: saved
        self.assertEqual(self.saved()["poll"]["interval_seconds"], 1200)

    async def test_the_api_answers_409(self):
        await self.login()
        with mock.patch.object(self.col, "update_config", mock.AsyncMock(side_effect=mi.ConfigChanged("changed"))):
            r = await self.client.put("/api/config/poll", json={"interval_seconds": 600})
        self.assertEqual(r.status, 409)

    async def test_values_of_the_wrong_kind_are_refused_not_guessed(self):
        await self.login()
        before = self.path.read_text()
        for i, body in enumerate(({"location": "false"}, {"location": 1}, {"interval_seconds": 3600.5},
                                  {"interval_seconds": True})):
            with self.subTest(body=body):
                r = await self.client.post("/api/nodes", json={"type": "companion", "name": f"Pat {i}", **body})
                self.assertEqual(r.status, 400)
        self.assertEqual(self.path.read_text(), before)
        r = await self.client.post("/api/nodes", json={"type": "companion", "name": "Pat", "location": False,
                                                       "interval_seconds": 3600.0})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.saved()["companion"], [{"name": "Pat", "location": False, "interval_seconds": 3600}])

    # ---- nodes
    async def test_add_node_saves_it_and_queues_a_poll(self):
        await self.login()
        r = await self.client.post("/api/nodes", json={"type": "companion", "name": "Pat's phone", "location": True})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.saved()["companion"], [{"name": "Pat's phone", "location": True}])
        self.assertIn("Pat's phone", self.col.force)
        r = await self.client.post("/api/nodes", json={"name": "hill"})
        self.assertEqual(r.status, 400)                 # names are unique, ignoring case

    async def test_edit_keeps_the_password_when_it_comes_back_masked(self):
        await self.login()
        r = await self.client.put("/api/nodes/Ridge", json={"name": "Ridge", "password": web.SECRET, "group": "North"})
        self.assertEqual(r.status, 200)
        ridge = next(n for n in self.saved()["repeater"] if n["name"] == "Ridge")
        self.assertEqual((ridge["password"], ridge["group"]), ("ridge-admin", "North"))

    async def test_rename_follows_into_schedules(self):
        await self.login()
        r = await self.client.put("/api/nodes/Hill", json={"name": "Hill Top", "password": web.SECRET})
        self.assertEqual(r.status, 200)
        sched = self.saved()["auto_update"]["schedules"][0]
        self.assertEqual(sched["canary"], "Hill Top")
        self.assertEqual(sched["nodes"], [{"name": "Hill Top"}, {"name": "Ridge", "relay": "Hill Top"}])

    async def test_delete_leaves_schedules(self):
        await self.login()
        r = await self.client.delete("/api/nodes/Hill", json={})
        self.assertEqual(r.status, 200)
        self.assertEqual([n["name"] for n in self.saved()["repeater"]], ["Ridge"])
        sched = self.saved()["auto_update"]["schedules"][0]
        self.assertNotIn("canary", sched)
        self.assertEqual(sched["nodes"], [{"name": "Ridge"}])
        self.assertEqual((await self.client.delete("/api/nodes/Nobody", json={})).status, 404)

    async def test_secret_extra_settings_are_refused(self):
        await self.login()
        r = await self.client.put("/api/nodes/Hill/firmware", json={"extra_settings": ["wifi.pwd"]})
        self.assertEqual(r.status, 400)
        self.assertNotIn("extra_settings", self.saved()["repeater"][0])

    # ---- radios
    async def test_radio_type_change_drops_the_old_fields_and_keeps_a_masked_pin(self):
        await self.login()
        r = await self.client.put("/api/radios", json={"radios": [
            {"name": "Poller", "was": "Poller", "type": "serial", "port": "/dev/ttyUSB0", "host": "10.0.0.5",
             "roles": ["poll"]},
            {"name": "Phone link", "was": "Phone link", "type": "ble", "address": "AA:BB:CC:DD:EE:FF",
             "pin": web.SECRET, "roles": []},
        ]})
        self.assertEqual(r.status, 200, await r.text())
        radios = {x["name"]: x for x in self.saved()["radios"]}
        self.assertEqual(radios["Poller"], {"name": "Poller", "type": "serial", "port": "/dev/ttyUSB0", "roles": ["poll"]})
        self.assertEqual(radios["Phone link"]["pin"], "123456")


if __name__ == "__main__":
    unittest.main()
