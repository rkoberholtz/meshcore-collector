"""scripts/release.py: changelog entries, the archive, and publishing. Run: python3 -m unittest discover tests"""
import hashlib
import importlib.util
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("release", HERE / "scripts" / "release.py")
rel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rel)

CHANGELOG = """# Changelog

## Unreleased

- next thing

## [1.2.3] - 2026-12-06

### Added

- the thing

## [1.2.2] - 2026-11-01

- older
"""


class Changelog(unittest.TestCase):
    def test_entry_is_the_section_body(self):
        self.assertEqual(rel.changelog_entry(CHANGELOG, "1.2.3"), "### Added\n\n- the thing")
        self.assertEqual(rel.changelog_entry(CHANGELOG, "1.2.2"), "- older")

    def test_plain_heading(self):
        self.assertEqual(rel.changelog_entry("## 1.0.0\n\n- x\n", "1.0.0"), "- x")

    def test_missing_or_similar_versions(self):
        for v in ("1.2.4", "1.2", "2.3", "11.2.3"):
            self.assertEqual(rel.changelog_entry(CHANGELOG, v), "", v)
        self.assertEqual(rel.changelog_entry("## [1.0.0] - 2026-12-06\n\n## [0.9.0]\n- y\n", "1.0.0"), "")

    def test_tags(self):
        self.assertEqual(rel.version_of("v1.0.0"), "1.0.0")
        for bad in ("1.0.0", "v1.0", "v1.0.0-rc1", "release-1"):
            with self.assertRaises(SystemExit):
                rel.version_of(bad)


def git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_AUTHOR_DATE": "2026-12-06T12:00:00Z", "GIT_COMMITTER_DATE": "2026-12-06T12:00:00Z"}
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


class Build(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        git(self.repo, "init", "-q")
        files = {"CHANGELOG.md": CHANGELOG, "app.py": "print(1)\n", "static/index.html": "<p>",
                 "install.sh": "#!/bin/sh\n", ".gitignore": "out/\n", ".gitea/workflows/r.yml": "on: push\n",
                 ".github/workflows/r.yml": "on: push\n", "docs/screenshots/a.png": "png", "docs/demo/api.json": "{}"}
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)
        (self.repo / "install.sh").chmod(0o755)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "one")
        git(self.repo, "tag", "v1.2.3")
        (self.repo / "app.py").write_text("print('changed after the tag')\n")    # not in the release
        (self.repo / "untracked.txt").write_text("x")

    def members(self, archive):
        with tarfile.open(archive) as tar:
            return {m.name: (m, tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()}

    def test_contents(self):
        out = Path(tempfile.mkdtemp())
        archive = rel.build("v1.2.3", out, repo=self.repo)
        self.assertEqual(archive.name, "meshcore-collector-1.2.3.tar.gz")
        m = self.members(archive)
        p = "meshcore-collector-1.2.3/"
        self.assertEqual(sorted(n for n in m if m[n][0].isfile()),
                         [p + f for f in ("CHANGELOG.md", "VERSION", "app.py", "install.sh", "static/index.html")])
        self.assertEqual(m[p + "VERSION"][1], b"v1.2.3\n")
        self.assertEqual(m[p + "app.py"][1], b"print(1)\n")
        self.assertEqual(m[p + "install.sh"][0].mode, 0o755)
        self.assertEqual(m[p + "app.py"][0].mode, 0o644)
        self.assertTrue(m[p + "static"][0].isdir())
        self.assertFalse([n for n in m if n.startswith((p + "docs", p + ".github", p + ".gitea"))])
        self.assertTrue(m[p.rstrip("/")][0].isdir())
        digest, name = (out / (archive.name + ".sha256")).read_text().split()
        self.assertEqual(name, archive.name)
        self.assertEqual(digest, hashlib.sha256(archive.read_bytes()).hexdigest())

    def test_reproducible(self):
        a = rel.build("v1.2.3", Path(tempfile.mkdtemp()), repo=self.repo).read_bytes()
        b = rel.build("v1.2.3", Path(tempfile.mkdtemp()), repo=self.repo).read_bytes()
        self.assertEqual(a, b)

    def test_needs_a_changelog_entry(self):
        git(self.repo, "tag", "v1.2.4")
        with self.assertRaises(SystemExit) as ctx:
            rel.build("v1.2.4", Path(tempfile.mkdtemp()), repo=self.repo)
        self.assertIn("no entry for 1.2.4", str(ctx.exception))


class Publish(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp())
        (self.out / "meshcore-collector-1.0.0.tar.gz").write_bytes(b"tgz")
        (self.out / "meshcore-collector-1.0.0.tar.gz.sha256").write_text(
            "abc123  meshcore-collector-1.0.0.tar.gz\n")
        env = mock.patch.dict(os.environ, {"GITEA_REPOSITORY": "o/r"})
        env.start()
        self.addCleanup(env.stop)

    def test_never_replaces_a_release(self):
        with mock.patch.object(rel, "release_exists", return_value=True), mock.patch.object(rel, "api") as api:
            with self.assertRaises(SystemExit):
                rel.publish("v1.0.0", self.out)
        api.assert_not_called()

    def test_publishes_notes_and_both_files(self):
        posted, uploaded = [], []
        with mock.patch.object(rel, "release_exists", return_value=False), \
                mock.patch.object(rel, "git", return_value=b"## [1.0.0] - 2026-12-06\n\n- first\n"), \
                mock.patch.object(rel, "api", side_effect=lambda m, p, b=None, *a: posted.append(json.loads(b)) or {"id": 7}), \
                mock.patch.object(rel, "upload", side_effect=lambda r, f: uploaded.append((r["id"], f.name))):
            rel.publish("v1.0.0", self.out)
        self.assertEqual(posted[0]["tag_name"], "v1.0.0")
        self.assertIn("- first", posted[0]["body"])
        self.assertIn("abc123", posted[0]["body"])
        self.assertEqual(uploaded, [(7, "meshcore-collector-1.0.0.tar.gz"),
                                    (7, "meshcore-collector-1.0.0.tar.gz.sha256")])

    def test_needs_the_built_files(self):
        (self.out / "meshcore-collector-1.0.0.tar.gz.sha256").unlink()
        with mock.patch.object(rel, "release_exists", return_value=False), mock.patch.object(rel, "api") as api:
            with self.assertRaises(SystemExit):
                rel.publish("v1.0.0", self.out)
        api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
