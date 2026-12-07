"""scripts/migrate-old-name.sh: moving a meshcore-influx install to meshcore-collector.

Runs the real script with bash against a temporary root, with systemctl, getent and
usermod stubbed. Run: python3 -m unittest discover tests
"""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
OLD, NEW = "meshcore-influx", "meshcore-collector"

STUBS = {
    # A file "active" in the stub folder means the old service runs; disable --now stops
    # it unless "stuck" exists.
    "systemctl": """#!/bin/sh
echo "systemctl $*" >> "$STUB/calls"
case "$1" in
  is-active) [ -e "$STUB/active" ] ;;
  disable) [ -e "$STUB/stuck" ] || rm -f "$STUB/active" ;;
esac
""",
    "getent": """#!/bin/sh
echo "meshcore:x:999:999::$(cat "$STUB/home"):/usr/sbin/nologin"
""",
    "usermod": """#!/bin/sh
echo "usermod $*" >> "$STUB/calls"
""",
    # Fails when its source contains the text in "fail-mv". Not file permissions: root
    # (as in CI) can rename out of a read-only folder.
    "mv": """#!/bin/sh
if [ -s "$STUB/fail-mv" ]; then
  case "$1" in *"$(cat "$STUB/fail-mv")"*) echo "mv: injected failure" >&2; exit 1 ;; esac
fi
exec /bin/mv "$@"
""",
}

HARNESS = """set -euo pipefail
say() { echo "say: $*"; }
die() { echo "die: $*" >&2; exit 1; }
source "$1"
migrate_old_name
"""


class Migrate(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.stub = Path(tempfile.mkdtemp())
        for name, text in STUBS.items():
            (self.stub / name).write_text(text)
            (self.stub / name).chmod(0o755)
        (self.stub / "home").write_text(f"/var/lib/{OLD}")

    def old_install(self, running=True):
        for d, f, text in (("etc", "config.toml", "[web]\nport = 8080\n"),
                           ("var/lib", "state.json", '{"nodes": 3}'),
                           ("opt", "meshcore_influx.py", "code")):
            (self.root / d / OLD).mkdir(parents=True)
            (self.root / d / OLD / f).write_text(text)
        (self.root / "etc/systemd/system").mkdir(parents=True)
        (self.root / f"etc/systemd/system/{OLD}.service").write_text("[Unit]\n")
        if running:
            (self.stub / "active").touch()

    def run_migration(self):
        env = {**os.environ, "ROOT": str(self.root), "STUB": str(self.stub),
               "PATH": f"{self.stub}:{os.environ['PATH']}"}
        return subprocess.run(["bash", "-c", HARNESS, "harness", str(HERE / "scripts/migrate-old-name.sh")],
                              env=env, capture_output=True, text=True)

    def calls(self):
        f = self.stub / "calls"
        return f.read_text().splitlines() if f.exists() else []

    def assert_moved(self):
        self.assertEqual((self.root / f"etc/{NEW}/config.toml").read_text(), "[web]\nport = 8080\n")
        self.assertEqual((self.root / f"var/lib/{NEW}/state.json").read_text(), '{"nodes": 3}')
        for d in ("etc", "var/lib", "opt"):
            self.assertFalse((self.root / d / OLD).exists(), d)
        self.assertFalse((self.root / f"etc/systemd/system/{OLD}.service").exists())

    def test_moves_a_running_install(self):
        self.old_install()
        r = self.run_migration()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_moved()
        calls = self.calls()
        self.assertEqual(calls[0], f"systemctl disable --now {OLD}.service")
        self.assertIn(f"usermod -d /var/lib/{NEW} meshcore", calls)
        self.assertEqual(calls[-1], "systemctl daemon-reload")
        self.assertFalse((self.stub / "active").exists())

    def test_nothing_old_does_nothing(self):
        r = self.run_migration()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(r.stdout, "")

    def test_second_run_does_nothing(self):
        self.old_install()
        self.assertEqual(self.run_migration().returncode, 0)
        (self.stub / "calls").unlink()
        r = self.run_migration()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [])
        self.assert_moved()

    def test_refuses_when_old_and_new_both_exist(self):
        for d in ("etc", "var/lib"):
            with self.subTest(d=d):
                self.setUp()
                self.old_install()
                (self.root / d / NEW).mkdir(parents=True)
                (self.root / d / NEW / "mine").write_text("keep")
                r = self.run_migration()
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("both", r.stderr)
                self.assertEqual(self.calls(), [])                  # not even stopped
                self.assertEqual((self.root / d / NEW / "mine").read_text(), "keep")
                for dd in ("etc", "var/lib", "opt"):
                    self.assertTrue((self.root / dd / OLD).exists(), dd)

    def test_service_that_does_not_stop_moves_nothing(self):
        self.old_install()
        (self.stub / "stuck").touch()
        r = self.run_migration()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("still running", r.stderr)
        for d in ("etc", "var/lib", "opt"):
            self.assertTrue((self.root / d / OLD).exists(), d)
            self.assertFalse((self.root / d / NEW).exists(), d)

    def test_failed_move_keeps_old_data_and_finishes_on_rerun(self):
        self.old_install()
        (self.stub / "fail-mv").write_text(f"var/lib/{OLD}")   # renaming the state folder fails
        r = self.run_migration()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not move", r.stderr)
        self.assertEqual((self.root / f"var/lib/{OLD}/state.json").read_text(), '{"nodes": 3}')
        self.assertTrue((self.root / f"etc/{NEW}/config.toml").exists())   # this step was done
        self.assertTrue((self.root / f"opt/{OLD}").exists())                # not removed yet
        self.assertTrue((self.root / f"etc/systemd/system/{OLD}.service").exists())
        (self.stub / "fail-mv").unlink()
        r = self.run_migration()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_moved()

    def test_unit_already_gone_still_moves_the_data(self):
        self.old_install(running=False)
        (self.root / f"etc/systemd/system/{OLD}.service").unlink()
        r = self.run_migration()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assert_moved()
        self.assertNotIn(f"systemctl disable --now {OLD}.service", self.calls())

    def test_home_elsewhere_is_left_alone(self):
        self.old_install()
        (self.stub / "home").write_text("/home/meshcore")
        r = self.run_migration()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(any(c.startswith("usermod") for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
