"""Config validation, the config and state files, and low-battery back-off."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import meshcore_influx as mi  # noqa: E402


def rpt(**kw) -> dict:
    return {"name": "Hill", **kw}


class BuildNode(unittest.TestCase):
    def test_defaults_come_from_poll_and_node_overrides_win(self):
        poll = {"interval_seconds": 600, "low_battery_mv": 3500, "recover_battery_mv": 3700}
        n = mi.build_node(rpt(), poll)
        self.assertEqual((n.interval, n.battery.low_mv, n.battery.recover_mv, n.battery.skip),
                         (600, 3500, 3700, ("neighbours",)))
        n = mi.build_node(rpt(interval_seconds=1800, low_battery_mv=0), poll)
        self.assertEqual((n.interval, n.battery.enabled), (1800, False))

    def test_recover_defaults_to_the_low_threshold(self):
        n = mi.build_node(rpt(low_battery_mv=3300), {})
        self.assertEqual(n.battery.recover_mv, 3300)

    def test_companion_only_asks_for_telemetry(self):
        n = mi.build_node({"name": "Pat", "location": True}, {}, "companion")
        self.assertEqual((n.status, n.telemetry, n.neighbours, n.history, n.location), (False, True, False, False, True))

    def test_bad_values_are_refused_with_the_node_name(self):
        cases = [
            (rpt(name=" "), "name is required"),
            (rpt(colour="red"), "unknown setting"),
            (rpt(low_battery_mv=3500, recover_battery_mv=3400), "must be >= low_battery_mv"),
            (rpt(low_battery_skip=["status", "gossip"]), "unknown item"),
            (rpt(pubkey_prefix="xyz"), "must be hex"),
            (rpt(interval_seconds=30), "interval_seconds: must be >= 60"),
            (rpt(interval_seconds="often"), "not a whole number"),
            (rpt(firmware="nosuch"), "Hill:"),
        ]
        for raw, msg in cases:
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, msg):
                mi.build_node(raw, {})

    def test_companions_take_no_repeater_settings(self):
        with self.assertRaisesRegex(ValueError, "unknown setting"):
            mi.build_node({"name": "Pat", "password": "x"}, {}, "companion")

    def test_prefix_is_lower_cased_and_group_trimmed(self):
        n = mi.build_node(rpt(pubkey_prefix="A1B2", group="  " + "g" * 50), {})
        self.assertEqual((n.pubkey_prefix, n.group), ("a1b2", "g" * mi.MAX_GROUP_NAME))


class FromRaw(unittest.TestCase):
    def test_names_are_unique_across_repeaters_and_companions(self):
        with self.assertRaisesRegex(ValueError, "unique"):
            mi.Config.from_raw({"repeater": [rpt()], "companion": [{"name": "HILL"}]})

    def test_interval_limits(self):
        for poll, msg in (({"local_stats_interval_seconds": 5}, "local_stats"),
                          ({"location_interval_seconds": 30}, "location_interval"),
                          ({"retries": 0}, "retries")):
            with self.subTest(poll=poll), self.assertRaisesRegex(ValueError, msg):
                mi.Config.from_raw({"poll": poll})
        self.assertEqual(mi.Config.from_raw({"poll": {"local_stats_interval_seconds": 0}}).local_interval, 0)

    def test_advert_interval_is_off_or_3_to_168_hours(self):
        self.assertEqual(mi.Config.from_raw({"advert": {"interval_hours": 0}}).advert_hours, 0)
        for h in (2, 169):
            with self.subTest(h=h), self.assertRaisesRegex(ValueError, "3-168"):
                mi.Config.from_raw({"advert": {"interval_hours": h}})

    def test_groups_keep_their_order_and_nodes_add_missing_ones(self):
        cfg = mi.Config.from_raw({"groups": {"names": ["South", "North"]},
                                  "repeater": [rpt(group="East"), {"name": "Ridge", "group": "North"}]})
        self.assertEqual(cfg.groups, ["South", "North", "East"])
        for names, msg in ((["A", "a"], "twice"), ([""], "1-40"), (["x" * 41], "1-40")):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, msg):
                mi.Config.from_raw({"groups": {"names": names}})

    def test_configured_flags(self):
        cfg = mi.Config.from_raw({})
        self.assertFalse(cfg.influx_configured)
        self.assertFalse(cfg.companion_configured)
        cfg = mi.Config.from_raw({"influxdb": {"url": "http://i:8086", "bucket": "b"},
                                  "radios": [{"name": "R", "type": "tcp", "host": "10.0.0.5", "roles": ["poll"]}]})
        self.assertTrue(cfg.influx_configured)
        self.assertTrue(cfg.companion_configured)


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def test_config_round_trip_keeps_blocks_and_is_private(self):
        raw = {"poll": {"interval_seconds": 600}, "web": {"port": 8080},
               "radios": [{"name": "R", "type": "tcp", "host": "10.0.0.5", "port": 5000, "roles": ["poll"]}],
               "repeater": [rpt(password="pw"), {"name": "Ridge"}], "companion": [{"name": "Pat"}],
               "auto_update": {"enabled": True, "schedules": [{"name": "S", "days": ["mon"], "start": "02:00",
                                                               "end": "04:00", "nodes": [{"name": "Hill"}]}]}}
        path = str(self.d / "config.toml")
        mi.write_raw(path, raw)
        self.assertEqual(mi.read_raw(path), raw)
        text = Path(path).read_text()
        self.assertEqual(text.count("[[repeater]]"), 2)
        self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        self.assertFalse(Path(path + ".tmp").exists())
        mi.Config.from_raw(mi.read_raw(path))

    def test_state_round_trip(self):
        path = str(self.d / "state.json")
        st = mi.RepeaterState(low_power=True, last_poll=100.0, battery_mv=3400, auto={"failures": 1})
        mi.save_state(path, {"Hill": st})
        self.assertEqual(mi.load_state(path), {"Hill": st})

    def test_state_file_missing_corrupt_or_from_another_version(self):
        path = self.d / "state.json"
        self.assertEqual(mi.load_state(str(path)), {})
        path.write_text("{not json")
        self.assertEqual(mi.load_state(str(path)), {})
        path.write_text(json.dumps({"Hill": {"battery_mv": 3600, "field_from_the_future": 1}}))
        self.assertEqual(mi.load_state(str(path))["Hill"].battery_mv, 3600)


class LowBattery(unittest.TestCase):
    def setUp(self):
        self.node = mi.build_node(rpt(low_battery_mv=3500, recover_battery_mv=3700, interval_seconds=900,
                                      low_battery_interval_seconds=3600), {})

    def readings(self, *mv, state=None):
        st = state or mi.RepeaterState()
        out = []
        for v in mv:
            st.update_battery(self.node, v)
            out.append(st.low_power)
        return st, out

    def test_first_reading_below_recover_starts_in_low_power(self):
        self.assertEqual(self.readings(3600)[1], [True])
        self.assertEqual(self.readings(3700)[1], [False])

    def test_hysteresis_between_the_thresholds(self):
        _, seen = self.readings(3800, 3600, 3500, 3499, 3600, 3699, 3700, 3600)
        self.assertEqual(seen, [False, False, False, True, True, True, False, False])

    def test_interval_follows_the_mode(self):
        st, _ = self.readings(3400)
        self.assertEqual(st.interval(self.node), 3600)
        st.last_poll = 1000.0
        self.assertEqual(st.next_due(self.node), 4600.0)
        st.update_battery(self.node, 3900)
        self.assertEqual(st.interval(self.node), 900)

    def test_no_reading_changes_nothing(self):
        st, _ = self.readings(3400)
        for v in (None, 0, -1):
            st.update_battery(self.node, v)
        self.assertEqual((st.low_power, st.battery_mv), (True, 3400))

    def test_policy_off_never_backs_off(self):
        node = mi.build_node(rpt(low_battery_mv=0), {})
        st = mi.RepeaterState(low_power=True)
        st.update_battery(node, 3000)
        self.assertEqual((st.low_power, st.interval(node)), (False, node.interval))


if __name__ == "__main__":
    unittest.main()
