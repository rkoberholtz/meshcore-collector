"""Release ordering: by firmware version, so a bridge release published later sorts in between.

Run: python3 -m unittest discover tests
"""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import updates  # noqa: E402

ENV = "RAK_4631_repeater_unified_lora_ota"


def release(rid, tag, version, published, base_hash):
    """A Gitea release dict and its manifest, with one full-ota image."""
    rel = {"id": rid, "tag_name": tag, "published_at": published, "html_url": "",
           "assets": [{"name": "manifest.json"}]}
    manifest = {"schema": 1, "release_tag": tag, "firmware_version": version, "targets": {ENV: {"artifacts": [
        {"file": f"{ENV}-full-ota-{version}-{tag[-8:]}.hex", "variant": "full-ota", "base_hash": base_hash}]}}}
    return rel, manifest


# Published in this order; the two bridges come after 1.19 but are older firmware.
RELEASES = [
    release(1, "build-56e31e31", "v1.18.0.2-hz.933.1", "2026-11-12T10:00:00Z", "1180000000000000"),
    release(2, "build-9db3616e", "v1.19.0.1-hz.111.1", "2026-12-06T10:00:00Z", "1190000000000000"),
    release(3, "build-bridge01", "v1.18.0.3-hz.225.1", "2026-12-07T10:00:00Z", "B100000000000001"),
    release(4, "build-bridge02", "v1.18.0.3-hz.414.1", "2026-12-07T11:00:00Z", "B200000000000002"),
]


class FakeResponse:
    def __init__(self, data):
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    async def json(self):
        return self.data


class FakeSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        return FakeResponse([rel for rel, _ in RELEASES])


class VersionKey(unittest.TestCase):
    def test_orders_versions_then_upstream_commits_then_local(self):
        labels = ["v1.18.0.2-hz.933.1", "v1.18.0.3-hz.202.1", "v1.18.0.3-hz.414.1", "v1.19.0-hz.5.1",
                  "v1.19.0.1-hz.111.1", "v1.19.0.1-hz.111.2", "v1.19.0.1-hz.112.1", "v1.20"]
        self.assertEqual(sorted(labels, key=updates.version_key), labels)

    def test_any_site_label(self):
        """A fork's build label (site.toml) orders like -hz; upstream's own labels add nothing."""
        self.assertEqual(updates.version_key("v1.19.0.1-pdx.111.2"), updates.version_key("v1.19.0.1-hz.111.2"))
        labels = ["v1.19.0.1-pdx.100.1", "v1.19.0.1-pdx.111.1", "v1.19.0.1-pdx.111.2", "v1.19.0.2-pdx.3.1"]
        self.assertEqual(sorted(labels, key=updates.version_key), labels)
        self.assertEqual(updates.version_key("v1.19.0.1-halo-keymind-cascade-dev-d63a64a0"),
                         updates.version_key("v1.19.0.1"))
        self.assertEqual(updates.version_key("v1.19.0.1-toolongabc.5.1"), updates.version_key("v1.19.0.1"))

    def test_not_a_version(self):
        self.assertIsNone(updates.version_key(""))
        self.assertIsNone(updates.version_key("nightly"))

    def test_unreadable_versions_sort_first_by_time(self):
        rels = [({"tag_name": "b", "published_at": "2026-01-02"}, {"firmware_version": "v1.0-hz.1.1"}),
                ({"tag_name": "a", "published_at": "2026-01-03"}, {"firmware_version": ""}),
                ({"tag_name": "c", "published_at": "2026-01-01"}, None)]
        rels.sort(key=lambda rm: updates.release_order(*rm))
        self.assertEqual([r["tag_name"] for r, _ in rels], ["c", "a", "b"])


class Refresh(unittest.TestCase):
    def setUp(self):
        cfg = updates.UpdatesCfg(enabled=True, provider="gitea", url="http://gitea", repo="o/r")
        self.u = updates.Updates(cfg)
        manifests = {rel["tag_name"]: m for rel, m in RELEASES}

        async def download(http, tag, file):
            return json.dumps(manifests[tag]).encode()
        self.u._download = download
        with mock.patch.object(updates.aiohttp, "ClientSession", FakeSession):
            asyncio.run(self.u._refresh())

    def test_newest_is_the_highest_version_not_the_last_published(self):
        self.assertEqual(self.u.status["latest_tag"], "build-9db3616e")
        self.assertEqual(self.u.latest[(ENV, "full-ota")].base_hash, "1190000000000000")
        self.assertEqual([r["tag"] for r in self.u.release_list],
                         ["build-9db3616e", "build-bridge02", "build-bridge01", "build-56e31e31"])

    def test_node_on_119_is_not_offered_the_bridges(self):
        self.assertEqual(self.u.candidates("1190000000000000"), [])

    def test_node_on_118_sees_bridges_between_it_and_119(self):
        self.assertEqual([r["tag"] for r in self.u.candidates("1180000000000000")],
                         ["build-9db3616e", "build-bridge02", "build-bridge01"])
        self.assertEqual([r["tag"] for r in self.u.candidates("B100000000000001")], ["build-9db3616e", "build-bridge02"])


if __name__ == "__main__":
    unittest.main()
