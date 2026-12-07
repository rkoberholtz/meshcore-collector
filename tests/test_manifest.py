"""manifest.json checks: unknown schemas and malformed entries are skipped, not trusted."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import updates  # noqa: E402

ENV = "RAK_4631_repeater_unified_lora_ota"


def art(file=f"{ENV}-full-ota-v1.19.0.1-hz.1.1-abcdef12.hex", variant="full-ota", base_hash="0B78C0AB6F5F34D8"):
    return {"file": file, "variant": variant, "base_hash": base_hash}


def manifest(*artifacts, schema=1, version="v1.19.0.1-hz.1.1"):
    return {"schema": schema, "firmware_version": version, "targets": {ENV: {"artifacts": list(artifacts)}}}


class Problem(unittest.TestCase):
    def test_schema_1_is_usable(self):
        self.assertIsNone(updates.manifest_problem(manifest(art())))

    def test_other_or_missing_schema(self):
        self.assertIn("schema 2", updates.manifest_problem(manifest(art(), schema=2)))
        m = manifest(art())
        del m["schema"]
        self.assertIn("schema None", updates.manifest_problem(m))

    def test_not_an_object_or_no_targets(self):
        self.assertIn("not a JSON object", updates.manifest_problem([1]))
        self.assertIn("no targets", updates.manifest_problem({"schema": 1, "targets": []}))


class DeltaBases(unittest.TestCase):
    def files(self, *artifacts):
        return [a["file"] for _, a in updates.delta_bases(manifest(*artifacts))]

    def test_good_hex_kept_other_assets_ignored(self):
        uf2 = {"file": f"{ENV}-full-ota-x.uf2", "variant": "full-ota", "size": 1}
        self.assertEqual(self.files(art(), uf2), [art()["file"]])

    def test_paths_are_refused(self):
        with self.assertLogs("meshcore_influx.updates", "WARNING"):
            self.assertEqual(self.files(art(file="../../etc/x.hex"), art(file="/tmp/x.hex"),
                                        art(file="sub/x.hex"), art(file="..hex")), [])

    def test_bad_hash_variant_or_extension_refused(self):
        with self.assertLogs("meshcore_influx.updates", "WARNING"):
            self.assertEqual(self.files(art(base_hash="0b78c0ab"), art(base_hash=123), art(variant="tiny-ota"),
                                        art(file=f"{ENV}-full-ota-x.uf2")), [])

    def test_malformed_targets_are_skipped(self):
        m = {"schema": 1, "targets": {ENV: "nope", "B": {"artifacts": "nope"}, "C": {"artifacts": ["x", art()]}}}
        self.assertEqual([env for env, _ in updates.delta_bases(m)], ["C"])


class Session:
    releases: list = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        data = self.releases

        class R:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def raise_for_status(self):
                pass

            async def json(self):
                return data
        return R()


class Refresh(unittest.TestCase):
    def setUp(self):
        self.u = updates.Updates(updates.UpdatesCfg(enabled=True, provider="gitea", url="http://gitea", repo="o/r"))
        self.bodies = {
            "good": json.dumps(manifest(art())).encode(),
            "future": json.dumps(manifest(art(base_hash="1111111111111111"), schema=2)).encode(),
            "broken": b"{not json",
        }
        self.fetched = []

        async def download(http, tag, file):
            self.fetched.append(tag)
            return self.bodies[tag]
        self.u._download = download
        Session.releases = [{"id": i, "tag_name": t, "published_at": f"2026-12-0{i}T00:00:00Z",
                             "assets": [{"name": "manifest.json"}]} for i, t in enumerate(self.bodies, 1)]

    def refresh(self):
        with mock.patch.object(updates.aiohttp, "ClientSession", Session):
            asyncio.run(self.u._refresh())

    def test_bad_releases_are_skipped_and_reported_good_one_used(self):
        with self.assertLogs("meshcore_influx.updates", "WARNING"):
            self.refresh()
        self.assertEqual(set(self.u.by_hash), {"0B78C0AB6F5F34D8"})
        skipped = {s["tag"]: s["reason"] for s in self.u.status["skipped"]}
        self.assertEqual(set(skipped), {"future", "broken"})
        self.assertIn("schema 2", skipped["future"])
        self.assertIn("not valid JSON", skipped["broken"])

    def test_skipped_manifest_is_not_downloaded_again(self):
        with self.assertLogs("meshcore_influx.updates", "WARNING"):
            self.refresh()
        self.fetched.clear()
        self.refresh()
        self.assertEqual(self.fetched, [])

    def test_skipped_list_forgets_deleted_releases(self):
        with self.assertLogs("meshcore_influx.updates", "WARNING"):
            self.refresh()
        Session.releases = [r for r in Session.releases if r["tag_name"] == "good"]
        self.refresh()
        self.assertEqual(self.u.status["skipped"], [])


if __name__ == "__main__":
    unittest.main()
