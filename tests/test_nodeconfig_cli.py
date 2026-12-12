"""Secrets stay on the server: the console refuses them, and so do extra settings, which
would otherwise be read with `get` and shown in the browser and the export."""
import logging
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import meshcore_influx as mi  # noqa: E402
import nodeconfig as ncfg  # noqa: E402


class Console(unittest.TestCase):
    def test_each_secret_is_refused(self):
        for word in ncfg.SECRET_WORDS:
            for cmd in (f"get {word}", f"set {word} x", f"SET {word.upper()} x", f"get {word},"):
                with self.subTest(cmd=cmd), self.assertRaisesRegex(ValueError, "secret"):
                    ncfg.check_command(cmd)

    def test_admin_password_command_is_refused(self):
        with self.assertRaisesRegex(ValueError, "secret"):
            ncfg.check_command("password newpass")

    def test_one_line_only(self):
        for cmd in ("get tx\nreboot", "get tx\rreboot"):
            with self.subTest(cmd=repr(cmd)), self.assertRaisesRegex(ValueError, "one command"):
                ncfg.check_command(cmd)

    def test_blank_too_long_and_not_a_command(self):
        with self.assertRaisesRegex(ValueError, "give a command"):
            ncfg.check_command("   ")
        with self.assertRaisesRegex(ValueError, "longer than"):
            ncfg.check_command("get " + "x" * ncfg.MAX_CMD)
        with self.assertRaisesRegex(ValueError, "CLI command"):
            ncfg.check_command("$(reboot)")

    def test_ordinary_commands_pass_with_spacing_normalised(self):
        self.assertEqual(ncfg.check_command("  set   advert.interval  240 "), "set advert.interval 240")
        self.assertEqual(ncfg.check_command("ver"), "ver")


class ExtraSettings(unittest.TestCase):
    def test_secret_names_are_refused(self):
        for word in ncfg.SECRET_WORDS:
            for name in (word, word.upper()):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "secret"):
                    ncfg.extra_keys([name])

    def test_ordinary_names_are_kept_in_order_without_duplicates(self):
        self.assertEqual(ncfg.extra_keys(["flood.retry.count", " recent.repeater ", "", "flood.retry.count"]),
                         ("flood.retry.count", "recent.repeater"))

    def test_a_bad_name_is_refused(self):
        with self.assertRaisesRegex(ValueError, "letters, digits"):
            ncfg.extra_keys(["get tx; reboot"])

    def test_a_secret_already_in_the_config_file_is_dropped_not_read(self):
        """An existing config must still load (the collector has to start), without the secret."""
        with self.assertLogs("meshcore_influx", logging.WARNING) as logs:
            node = mi.build_node({"name": "Hill", "extra_settings": ["wifi.pwd", "recent.repeater"]}, {})
        self.assertEqual(node.extra, ("recent.repeater",))
        self.assertNotIn("wifi.pwd", [o.key for o in ncfg.options_for(node.firmware, node.extra)])
        self.assertIn("wifi.pwd", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
