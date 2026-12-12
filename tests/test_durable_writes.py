"""Saved files reach the disk before they replace the old ones, so a power cut leaves the
old file or the new one, never an empty one: fileio.write_atomic fsyncs the file before the
rename and the folder after it, and every file the collector saves goes through it."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import fileio  # noqa: E402
import meshcore_influx as mi  # noqa: E402
import updates  # noqa: E402


class WriteAtomic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def test_file_synced_before_the_rename_and_the_folder_after(self):
        calls = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            calls.append(("fsync", "dir" if _is_dir(fd) else "file"))
            real_fsync(fd)

        def replace(a, b):
            calls.append(("replace", os.path.basename(a), os.path.basename(b)))
            real_replace(a, b)
        with mock.patch.object(os, "fsync", fsync), mock.patch.object(os, "replace", replace):
            fileio.write_atomic(str(self.d / "x.json"), "hello")
        self.assertEqual(calls, [("fsync", "file"), ("replace", "x.json.tmp", "x.json"), ("fsync", "dir")])
        self.assertEqual((self.d / "x.json").read_text(), "hello")

    def test_mode_and_bytes(self):
        p = self.d / "x"
        fileio.write_atomic(str(p), b"\x00\x01", mode=0o600)
        self.assertEqual((p.read_bytes(), p.stat().st_mode & 0o777), (b"\x00\x01", 0o600))

    def test_a_failed_write_leaves_the_old_file_and_no_temp_file(self):
        p = self.d / "x.json"
        p.write_text("old")
        with mock.patch.object(os, "fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            fileio.write_atomic(str(p), "new")
        self.assertEqual(p.read_text(), "old")
        self.assertEqual(os.listdir(self.d), ["x.json"])


def _is_dir(fd) -> bool:
    import stat
    return stat.S_ISDIR(os.fstat(fd).st_mode)


class EveryWriterUsesIt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        p = mock.patch.object(fileio, "write_atomic", wraps=fileio.write_atomic)
        self.spy = p.start()
        self.addCleanup(p.stop)

    def written(self) -> list:
        return [os.path.basename(c.args[0]) for c in self.spy.call_args_list]

    def test_config_and_state(self):
        mi.write_raw(str(self.d / "config.toml"), {"poll": {"interval_seconds": 600}})
        mi.save_state(str(self.d / "state.json"), {"Hill": mi.RepeaterState()})
        self.assertEqual(self.written(), ["config.toml", "state.json"])
        self.assertEqual((self.d / "config.toml").stat().st_mode & 0o777, 0o600)

    def test_collector_files(self):
        cfg = self.d / "config.toml"
        cfg.write_text(f'[poll]\nstate_file = "{self.d}/state.json"\n\n[[repeater]]\nname = "Hill"\n')
        col = mi.Collector(str(cfg))
        col._save_forwarding_restore()
        col._save_node_config()
        self.assertEqual(self.written(), [os.path.basename(col._fwd_file), os.path.basename(col._nodecfg_file)])


class Downloads(unittest.IsolatedAsyncioTestCase):
    """A downloaded image is checked before it is moved into the cache, then synced."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "cache", "fw.hex")
        self.u = updates.Updates(updates.UpdatesCfg(enabled=True, url="http://gitea", repo="o/r"))
        self.u._download = mock.AsyncMock(return_value=b":data")
        self.img = updates.Image("AAAA", "heltec_v3", "full-ota", "v1", "fw.hex", tag="t")

    async def test_good_image_is_synced_into_place(self):
        with mock.patch.object(updates, "hex_base_hash", return_value=(5, "AAAA")), \
                mock.patch.object(fileio, "replace_synced", wraps=fileio.replace_synced) as spy:
            await self.u._fetch(self.img, self.path)
        spy.assert_called_once_with(self.path + ".tmp", self.path)
        self.assertEqual(Path(self.path).read_bytes(), b":data")

    async def test_wrong_image_never_reaches_the_cache(self):
        with mock.patch.object(updates, "hex_base_hash", return_value=(5, "BBBB")), \
                self.assertRaisesRegex(ValueError, "hash"):
            await self.u._fetch(self.img, self.path)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), [])

if __name__ == "__main__":
    unittest.main()
