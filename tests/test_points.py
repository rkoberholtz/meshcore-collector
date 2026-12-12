"""What gets written to InfluxDB: status, telemetry and neighbour points, the battery
fallback, and on-device history pages."""
import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import meshcore_influx as mi  # noqa: E402

NODE = mi.NodeCfg(name="Hill Top")
KEY = "a1b2c3d4e5f6" + "0" * 52
TS = 1765000000


def lp(p) -> str:
    return p.to_line_protocol()


class Status(unittest.TestCase):
    def test_fields_are_renamed_and_typed(self):
        p = mi.status_point(NODE, KEY, {"bat": 4012, "noise_floor": -110, "last_snr": 7.25, "unknown": 1}, TS)
        line = lp(p)
        self.assertTrue(line.startswith(r"meshcore_repeater_status,pubkey=a1b2c3d4e5f6,repeater=Hill\ Top "))
        for part in ("battery_mv=4012i", "noise_floor_dbm=-110i", "last_snr_db=7.25", "battery_v=4.012"):
            self.assertIn(part, line)
        self.assertNotIn("unknown", line)
        self.assertTrue(line.endswith(f" {TS}"))

    def test_a_missing_battery_reading_is_left_out(self):
        line = lp(mi.status_point(NODE, KEY, {"bat": None, "noise_floor": -110}, TS))
        self.assertNotIn("battery", line)
        self.assertIn("noise_floor_dbm=-110i", line)

    def test_nothing_known_writes_nothing(self):
        self.assertIsNone(mi.status_point(NODE, KEY, {"unknown": 1}, TS))


class Telemetry(unittest.TestCase):
    def test_one_point_per_sensor_with_scalar_dict_and_list_values(self):
        lpp = [{"channel": 1, "type": "voltage", "value": 4.01},
               {"channel": 2, "type": "gps", "value": {"latitude": 45.5, "longitude": -122.6}},
               {"channel": 3, "type": "accel", "value": [0.1, 0.2]},
               {"channel": 4, "type": "empty", "value": None}]
        lines = [lp(p) for p in mi.telemetry_points(NODE, KEY, lpp, TS)]
        self.assertEqual(len(lines), 3)
        self.assertIn("channel=1", lines[0])
        self.assertIn("sensor=voltage", lines[0])
        self.assertIn("value=4.01", lines[0])
        self.assertIn("latitude=45.5", lines[1])
        self.assertIn("longitude=-122.6", lines[1])
        self.assertIn("value_0=0.1", lines[2])
        self.assertIn("value_1=0.2", lines[2])

    def test_companion_measurement_and_tag(self):
        p = mi.telemetry_points(NODE, KEY, [{"channel": 1, "type": "voltage", "value": 3.9}], TS,
                                measurement="meshcore_companion_telemetry", tag="companion")[0]
        self.assertTrue(lp(p).startswith(r"meshcore_companion_telemetry,channel=1,companion=Hill\ Top"))

    def test_battery_fallback_reads_voltage_on_channel_1(self):
        self.assertEqual(mi.battery_from_telemetry([{"channel": 2, "type": "voltage", "value": 5.0},
                                                    {"channel": 1, "type": "voltage", "value": 3.987}]), 3987)
        self.assertIsNone(mi.battery_from_telemetry([{"channel": 1, "type": "voltage", "value": "n/a"}]))
        self.assertIsNone(mi.battery_from_telemetry(None))


class Neighbours(unittest.TestCase):
    def test_count_and_one_point_per_neighbour_named_when_known(self):
        class Mc:
            @staticmethod
            def get_contact_by_key_prefix(prefix):
                return {"adv_name": "Ridge"} if prefix == "bbbb" else None
        nb = {"neighbours_count": 2, "neighbours": [{"pubkey": "bbbb", "snr": 5.5, "secs_ago": 60},
                                                     {"pubkey": "cccc", "snr": -3, "secs_ago": 600}]}
        lines = [lp(p) for p in mi.neighbour_points(NODE, KEY, nb, Mc, TS)]
        self.assertIn("count=2i", lines[0])
        self.assertIn("neighbour_name=Ridge", lines[1])
        self.assertIn(f"last_heard={TS - 60}i", lines[1])
        self.assertIn("neighbour_name=cccc", lines[2])      # unknown: the key prefix stands in


def page(kind: int, start: int, step_min: int, body: bytes, count: int) -> str:
    raw = bytes([kind]) + start.to_bytes(4, "little") + bytes([step_min, count]) + body
    return "> " + base64.b64encode(raw).decode()


class HistoryPages(unittest.TestCase):
    def test_voltage_page(self):
        # none, below range, 1.88 V, 3.70 V, above range
        got = mi.decode_history_page(page(mi.HISTORY_VOLTAGE, TS, 30, bytes([0, 1, 2, 184, 255]), 5))
        self.assertEqual(got, ("battery_v", [(TS + 2 * 1800, 1.88), (TS + 3 * 1800, 3.70)]))

    def test_temperature_page(self):
        # three samples: value 21 C, missing, value -50 C; 2-bit status then 7-bit values, MSB first
        status = (0b01 << 6) | (0b00 << 4) | (0b01 << 2)
        values = (71 << 17) | (0 << 10) | (0 << 3)    # 24 bits: 21 + 50 = 71, then 0, then 0 (-50 C)
        body = bytes([status]) + values.to_bytes(3, "big")
        got = mi.decode_history_page(page(mi.HISTORY_TEMPERATURE, TS, 30, body, 3))
        self.assertEqual(got, ("temperature_c", [(TS, 21.0), (TS + 3600, -50.0)]))

    def test_not_a_page(self):
        for reply, msg in (("Error: unknown command", "Error"), ("", "empty"),
                           ("> " + base64.b64encode(b"\x12\x00").decode(), "too short"),
                           (page(mi.HISTORY_VOLTAGE, TS, 30, b"\x05", 3), "truncated"),
                           (page(0x7F, TS, 30, b"", 0), "unknown page type")):
            with self.subTest(reply=reply), self.assertRaisesRegex(ValueError, msg):
                mi.decode_history_page(reply)

    def test_pages_needed_for_a_gap(self):
        st = mi.RepeaterState()
        self.assertEqual(mi.history_pages_needed(st, 900, TS), 1)          # never written: one day
        st.history_through = TS - 1200
        self.assertEqual(mi.history_pages_needed(st, 900, TS), 0)          # under an hour: not worth it
        st.history_through = TS - 3 * 86400 + 60
        self.assertEqual(mi.history_pages_needed(st, 900, TS), 3)
        st.history_through = TS - 30 * 86400
        self.assertEqual(mi.history_pages_needed(st, 900, TS), mi.HISTORY_PAGES)
        st.history_through = TS - 7200
        self.assertEqual(mi.history_pages_needed(st, 7200, TS), 0)         # within 1.5 intervals


if __name__ == "__main__":
    unittest.main()
