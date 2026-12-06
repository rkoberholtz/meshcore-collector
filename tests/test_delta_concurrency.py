"""Two requests for the same delta at once build it once. Run: python3 -m unittest discover tests"""
import asyncio
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import updates  # noqa: E402

# Stands in for motatool: counts its runs, takes a moment, writes --out.
FAKE = """#!/bin/sh
echo run >> "$FAKE_LOG"
sleep 0.2
while [ $# -gt 0 ]; do [ "$1" = --out ] && printf 'mota' > "$2"; shift; done
"""


class SameDeltaAtOnce(unittest.TestCase):
    def test_built_once_and_downloaded_once(self):
        tmp = Path(tempfile.mkdtemp())
        tool = tmp / "motatool"
        tool.write_text(FAKE)
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        os.environ["FAKE_LOG"] = str(tmp / "runs")
        u = updates.Updates(updates.UpdatesCfg(enabled=True, url="http://gitea", repo="o/r",
                                               motatool=str(tool), cache_dir=str(tmp / "cache")))
        base = updates.Image("AAAA", "env", "full-ota", "v1", "a.hex", path=str(tmp / "a.hex"))
        Path(base.path).write_text("a")
        target = updates.Image("BBBB", "env", "full-ota", "v2", "b.hex", tag="build-b")
        downloads = []

        async def fetch(img, path):          # as Updates._fetch, minus the network
            if os.path.exists(path):
                img.path = path
                return path
            downloads.append(path)
            await asyncio.sleep(0.1)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            Path(path).write_text("b")
            img.path = path
            return path
        u._fetch = fetch

        async def main():
            return await asyncio.gather(u._delta(base, target), u._delta(base, target), u._delta(base, target))
        results = asyncio.run(main())
        self.assertEqual([r["status"] for r in results], ["ready"] * 3)
        self.assertEqual((tmp / "runs").read_text().count("run"), 1)
        self.assertEqual(len(downloads), 1)


if __name__ == "__main__":
    unittest.main()
