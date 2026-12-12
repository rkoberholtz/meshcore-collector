"""Radios and their roles: [[radios]], configs from before it, and what can send updates."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import radios as rd  # noqa: E402

TCP_POLLER = {"name": "Poller", "type": "tcp", "host": "10.0.0.5", "roles": ["poll"]}


class Parse(unittest.TestCase):
    def test_roles_and_lookups(self):
        r = rd.Radios.parse({"radios": [TCP_POLLER,
                                        {"name": "Sender", "type": "serial", "port": "/dev/ttyUSB0",
                                         "ota_host": "10.0.0.6", "roles": ["ota"]}]})
        self.assertEqual((r.poller.name, r.ota.name, r.shared), ("Poller", "Sender", False))
        self.assertEqual(r.get("sender").summary(), "USB /dev/ttyUSB0 + IP 10.0.0.6")
        self.assertEqual(r.poller.summary(), "TCP 10.0.0.5:5000")
        self.assertEqual(r.rollout_fields(), {"ota_radio": "10.0.0.6", "connection": "usb", "usb_port": "/dev/ttyUSB0"})

    def test_one_radio_for_both(self):
        r = rd.Radios.parse({"radios": [{**TCP_POLLER, "roles": ["poll", "ota", "poll"]}]})
        self.assertTrue(r.shared)
        self.assertEqual(r.poller.roles, ("poll", "ota"))
        self.assertEqual(r.rollout_fields(), {"ota_radio": "10.0.0.5", "connection": "tcp"})

    def test_refusals(self):
        cases = [
            ([{"name": ""}], "name must be"),
            ([{"name": "x" * 41}], "name must be"),
            ([{"name": "A", "colour": "red"}], "unknown setting"),
            ([{"name": "A", "type": "lora"}], "type must be"),
            ([{"name": "A", "type": "tcp", "host": "h", "port": 70000}], "1-65535"),
            ([{"name": "A", "type": "tcp", "host": "h", "port": "x"}], "1-65535"),
            ([{"name": "A", "roles": ["relay"]}], "unknown role"),
            ([{"name": "A"}, {"name": "a"}], "unique"),
            ([{"name": "A", "roles": ["poll"]}, {"name": "B", "roles": ["poll"]}], "only one radio polls"),
            ([{"name": "A", "roles": ["ota"]}, {"name": "B", "roles": ["ota"]}], "only one radio sends"),
        ]
        for radios, msg in cases:
            with self.subTest(radios=radios), self.assertRaisesRegex(ValueError, msg):
                rd.Radios.parse({"radios": radios})

    def test_ota_host_only_for_usb_and_blanks_dropped(self):
        r = rd.Radios.parse({"radios": [{"name": "A", "type": "tcp", "host": "h", "port": "", "ota_host": "x"}]}).radios[0]
        self.assertEqual((r.ota_host, r.conn), ("", {"type": "tcp", "host": "h"}))

    def test_no_ota_radio_or_bluetooth_gives_no_rollout_radio(self):
        self.assertEqual(rd.Radios.parse({"radios": [TCP_POLLER]}).rollout_fields(), {"ota_radio": ""})
        ble = {"name": "B", "type": "ble", "address": "AA:BB", "roles": ["ota"]}
        self.assertEqual(rd.Radios.parse({"radios": [ble]}).rollout_fields(), {"ota_radio": ""})


class Legacy(unittest.TestCase):
    def test_connection_only(self):
        self.assertEqual(rd.legacy({"connection": {"type": "serial", "port": "/dev/ttyACM0"}}),
                         [{"name": "Polling radio", "type": "serial", "port": "/dev/ttyACM0", "roles": ["poll"]}])

    def test_separate_ota_radio_over_tcp(self):
        raw = {"connection": {"type": "serial", "port": "/dev/ttyACM0"}, "rollout": {"ota_radio": "10.0.0.6"}}
        self.assertEqual(rd.legacy(raw)[1], {"name": "OTA radio", "type": "tcp", "host": "10.0.0.6", "port": 5000,
                                             "roles": ["ota"]})

    def test_same_usb_device_becomes_one_radio_with_both_roles(self):
        raw = {"connection": {"type": "serial", "port": "/dev/ttyACM0"},
               "rollout": {"ota_radio": "10.0.0.6", "connection": "usb", "usb_port": "/dev/ttyACM0"}}
        self.assertEqual(rd.legacy(raw), [{"name": "Polling radio", "type": "serial", "port": "/dev/ttyACM0",
                                           "roles": ["poll", "ota"], "ota_host": "10.0.0.6"}])

    def test_same_tcp_host_becomes_one_radio(self):
        raw = {"connection": {"type": "tcp", "host": "10.0.0.6"}, "rollout": {"ota_radio": "10.0.0.6"}}
        self.assertEqual([r["roles"] for r in rd.legacy(raw)], [["poll", "ota"]])

    def test_parse_reads_legacy_configs(self):
        raw = {"connection": {"type": "tcp", "host": "10.0.0.6"}, "rollout": {"ota_radio": "10.0.0.6"}}
        self.assertTrue(rd.Radios.parse(raw).shared)


class StaticReason(unittest.TestCase):
    def reason(self, **raw):
        return rd.static_reason(rd._radio({"name": "A", **raw}, "t"))

    def test_settings_that_rule_out_updates(self):
        self.assertIn("Bluetooth", self.reason(type="ble", address="AA:BB"))
        self.assertIn("port 5050", self.reason(type="tcp", host="h", port=5050))
        self.assertIn("IP address", self.reason(type="serial", port="/dev/ttyUSB0"))
        self.assertIn("isn't set up", self.reason(type="tcp"))

    def test_candidates_need_the_radio_asked(self):
        self.assertIsNone(self.reason(type="tcp", host="h"))
        self.assertIsNone(self.reason(type="serial", port="/dev/ttyUSB0", ota_host="10.0.0.6"))

    def test_signature_changes_with_what_the_check_depends_on(self):
        a = rd._radio({"name": "A", "type": "serial", "port": "/dev/ttyUSB0", "ota_host": "10.0.0.6"}, "t")
        b = rd._radio({"name": "A", "type": "serial", "port": "/dev/ttyUSB0", "ota_host": "10.0.0.7"}, "t")
        self.assertNotEqual(a.signature(), b.signature())


class SplitHost(unittest.TestCase):
    def test_host_with_and_without_port(self):
        self.assertEqual(rd.split_host("10.0.0.6", 5001), ("10.0.0.6", 5001))
        self.assertEqual(rd.split_host("10.0.0.6:6001", 5001), ("10.0.0.6", 6001))
        self.assertEqual(rd.split_host("radio.lan", 5002), ("radio.lan", 5002))


    def test_ipv6(self):
        self.assertEqual(rd.split_host("fd00::6", 5002), ("fd00::6", 5002))
        self.assertEqual(rd.split_host("[fd00::6]", 5002), ("fd00::6", 5002))
        self.assertEqual(rd.split_host("[fd00::6]:6002", 5002), ("fd00::6", 6002))

    def test_bad_port_says_so(self):
        for value in ("radio.lan:abc", "radio.lan:", "radio.lan:70000", "[fd00::6]:x"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "port"):
                rd.split_host(value, 5002)

if __name__ == "__main__":
    unittest.main()
