"""Release settings, the node's `ota` replies, and the LoRa-sized step search (the real one;
the update-options tests replace it with a stand-in)."""
import asyncio
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import autoupdate as au  # noqa: E402
import updates  # noqa: E402

ENV = ("heltec_v3", "full-ota")


class RepoUrl(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(updates.split_repo_url("https://github.com/me/fw"), ("https://github.com", "me/fw"))
        self.assertEqual(updates.split_repo_url("http://gitea:3000/me/fw.git/"), ("http://gitea:3000", "me/fw"))
        self.assertEqual(updates.split_repo_url("https://host/git/me/fw"), ("https://host/git", "me/fw"))
        self.assertEqual(updates.split_repo_url("me/fw"), ("", "me/fw"))           # older configs
        with self.assertRaisesRegex(ValueError, "not a repository URL"):
            updates.split_repo_url("https://host/fw")

    def test_settings(self):
        cfg = updates.UpdatesCfg.from_raw({"enabled": True, "repo": "https://github.com/me/fw"}, "/var/lib/mc")
        self.assertEqual((cfg.provider, cfg.url, cfg.repo, cfg.cache_dir), ("github", "https://github.com", "me/fw",
                                                                             "/var/lib/mc/updates"))
        cfg = updates.UpdatesCfg.from_raw({"repo": "me/fw", "gitea_url": "http://gitea:3000/"}, ".")
        self.assertEqual((cfg.provider, cfg.url), ("gitea", "http://gitea:3000"))
        for raw, msg in (({"colour": 1}, "unknown"), ({"provider": "gitlab"}, "provider"),
                         ({"enabled": True}, "required when enabled"), ({"interval_hours": 0}, "interval_hours")):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, msg):
                updates.UpdatesCfg.from_raw(raw, ".")


class OtaReplies(unittest.TestCase):
    def test_self(self):
        got = updates.parse_ota_self("self body=561888 image=561944 base_hash=dcd5dba71c240589 | x | "
                                     "internal store:308K | bootloader: delta apply OK")
        self.assertEqual(got, {"base_hash": "DCD5DBA71C240589", "body": 561888, "store": "internal 308K",
                               "bootloader": "delta apply OK"})
        got = updates.parse_ota_self("self body=1 base_hash=0000000000000000 | QSPI store:ERR 0K | storage unsafe: no qspi")
        self.assertEqual((got["store"], got["storage_unsafe"]), ("QSPI 0K", "no qspi"))
        self.assertEqual(updates.parse_ota_self("Error: unknown command"), {})

    def test_status_and_config(self):
        self.assertEqual(updates.parse_ota_status("idle target:1a2b3c4d"), {"target": "0x1A2B3C4D"})
        self.assertEqual(updates.parse_ota_config("window=10 hops=2"), {"hops": 2})
        self.assertEqual(updates.parse_ota_config("nothing"), {})


class LoraPath(unittest.TestCase):
    """Releases a (running) < b < c < d. A delta "fits" when its pair is in FITS."""

    def setUp(self):
        self.u = updates.Updates(updates.UpdatesCfg(enabled=True, url="http://gitea", repo="o/r"))
        self.imgs = {t: updates.Image(f"{t.upper() * 16}", *ENV, f"v1.{i}", f"{t}.hex", tag=t)
                     for i, t in enumerate("abcd")}
        for img in self.imgs.values():
            self.u.by_hash[img.base_hash] = img
            self.u.by_tag[img.tag] = {ENV: img}
        self.u.release_list = [{"tag": t} for t in "dcba"]          # newest first
        self.fits: set = set()
        self.errors: set = set()
        self.tried: list = []

        async def delta(cur, step):
            self.tried.append((cur.tag, step.tag))
            if (cur.tag, step.tag) in self.errors:
                return {"status": "error", "message": "motatool: boom"}
            if (cur.tag, step.tag) in self.fits:
                return {"status": "ready", "delta_bytes": 1000}
            return {"status": "needs_dfu", "message": "too big"}
        self.u._delta = delta

    def path(self, tag="d", bootloader="delta apply OK", base="a"):
        ota = {"base_hash": self.imgs[base].base_hash, "bootloader": bootloader}
        return asyncio.run(self.u.lora_path(ota, tag))

    def test_greedy_takes_the_newest_step_that_fits(self):
        self.fits = {("a", "c"), ("a", "b"), ("c", "d")}
        got = self.path()
        self.assertEqual([h["tag"] for h in got["hops"]], ["c", "d"])
        self.assertEqual(self.tried, [("a", "d"), ("a", "c"), ("c", "d")])

    def test_one_step_at_a_time_when_nothing_bigger_fits(self):
        self.fits = {("a", "b"), ("b", "c"), ("c", "d")}
        self.assertEqual([h["tag"] for h in self.path()["hops"]], ["b", "c", "d"])

    def test_no_route(self):
        self.fits = {("a", "b")}
        got = self.path()
        self.assertEqual(got["hops"], [])
        self.assertIn("no release after b", got["message"])

    def test_an_error_stops_the_search(self):
        self.errors = {("a", "d")}
        self.assertIn("motatool: boom", self.path()["message"])

    def test_reasons_there_are_no_steps(self):
        self.assertIn("bootloader", self.path(bootloader="no delta")["message"])
        self.assertIn("in between", self.path(tag="b")["message"])
        self.assertIn("not newer", self.path(tag="b", base="c")["message"])
        self.assertIn("no image", asyncio.run(self.u.lora_path({"base_hash": "F" * 16}, "d"))["message"])

    def test_publish_time(self):
        self.imgs["d"].published = "2026-12-01T02:00:00Z"
        self.assertEqual(self.u.published("d"), dt.datetime(2026, 12, 1, 2, tzinfo=dt.timezone.utc).timestamp())
        self.assertIsNone(self.u.published("c"))
        self.imgs["c"].published = "yesterday"
        self.assertIsNone(self.u.published("c"))


class Windows(unittest.TestCase):
    # Mon 2026-12-07 .. Sun 2026-12-13
    def sched(self, days=("mon", "fri"), start="22:00", end="02:00"):
        return au.Schedule("S", days, start, end)

    def test_a_window_past_midnight_belongs_to_the_day_it_starts(self):
        s = self.sched()
        self.assertEqual(s.window_at(dt.datetime(2026, 12, 8, 1, 30)),          # Tue 01:30: Monday's window
                         (dt.datetime(2026, 12, 7, 22), dt.datetime(2026, 12, 8, 2)))
        self.assertIsNone(s.window_at(dt.datetime(2026, 12, 8, 2, 0)))         # the end is not inside
        self.assertIsNone(s.window_at(dt.datetime(2026, 12, 8, 22, 30)))       # Tuesday isn't a day

    def test_next_start_wraps_the_week(self):
        s = self.sched()
        self.assertEqual(s.next_start(dt.datetime(2026, 12, 7, 23)), dt.datetime(2026, 12, 11, 22))   # Mon -> Fri
        self.assertEqual(s.next_start(dt.datetime(2026, 12, 12, 9)), dt.datetime(2026, 12, 14, 22))   # Sat -> Mon
        self.assertEqual(s.next_start(dt.datetime(2026, 12, 7, 21, 59)), dt.datetime(2026, 12, 7, 22))
        self.assertEqual(self.sched(days=("mon",)).next_start(dt.datetime(2026, 12, 7, 22)),
                         dt.datetime(2026, 12, 14, 22))

    def test_schedule_refusals(self):
        ok = {"name": "S", "days": ["Monday"], "start": "02:00", "end": "04:00", "nodes": [{"name": "Hill"}]}
        cfg = au.AutoUpdateCfg.from_raw({"schedules": [ok]}, {"Hill", "Ridge"})
        self.assertEqual((cfg.schedules[0].days, cfg.schedule_of("Hill")[0].name), (("mon",), "S"))
        self.assertIsNone(cfg.schedule_of("Ridge"))
        cases = [
            ({**ok, "name": ""}, "needs a name"),
            ({**ok, "days": []}, "at least one day"),
            ({**ok, "start": "2:00"}, "HH:MM"),
            ({**ok, "end": "02:00"}, "different"),
            ({**ok, "soak_hours": 2000}, "0-1440"),
            ({**ok, "soak_hours": "long"}, "whole number"),
            ({**ok, "canary": "Nobody"}, "canary"),
            ({**ok, "nodes": [{"name": "Nobody"}]}, "not a configured repeater"),
            ({**ok, "nodes": [{"name": "Hill", "relay": "Hill"}]}, "relay"),
            ({**ok, "release": "bad tag!"}, "release tag"),
            ({**ok, "method": "bluetooth"}, "method"),
            ({**ok, "colour": 1}, "unknown"),
        ]
        for s, msg in cases:
            with self.subTest(s=s), self.assertRaisesRegex(ValueError, msg):
                au.AutoUpdateCfg.from_raw({"schedules": [s]}, {"Hill", "Ridge"})
        with self.assertRaisesRegex(ValueError, "already in schedule"):
            au.AutoUpdateCfg.from_raw({"schedules": [ok, {**ok, "name": "T"}]}, {"Hill"})
        with self.assertRaisesRegex(ValueError, "two schedules"):
            au.AutoUpdateCfg.from_raw({"schedules": [ok, {**ok, "name": "s", "nodes": []}]}, {"Hill"})


if __name__ == "__main__":
    unittest.main()
