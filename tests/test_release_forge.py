"""scripts/release.py publishing against fake Gitea and GitHub release APIs (local HTTP server)."""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("release_forge", HERE / "scripts" / "release.py")
rel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rel)


class Fake(BaseHTTPRequestHandler):
    routes: dict = {}
    seen: list = []

    def handle_one(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        self.seen.append((self.command, self.path, dict(self.headers), body))
        status, out = self.routes.get((self.command, self.path), (404, {"message": "Not Found"}))
        out = json.dumps(out).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = handle_one

    def log_message(self, *args):
        pass


class ForgeTest(unittest.TestCase):
    def setUp(self):
        Fake.routes, Fake.seen = {}, []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GITEA_", "GITHUB_", "RELEASE_FORGE"))}
        self.env = mock.patch.dict(os.environ, clean, clear=True)
        self.env.start()
        self.out = Path(tempfile.mkdtemp())
        (self.out / "meshcore-collector-1.0.0.tar.gz").write_bytes(b"\x1f\x8barchive")
        (self.out / "meshcore-collector-1.0.0.tar.gz.sha256").write_text("abc123  meshcore-collector-1.0.0.tar.gz\n")
        self.git = mock.patch.object(rel, "git", return_value=b"## [1.0.0] - 2026-12-06\n\n- first\n")
        self.git.start()

    def tearDown(self):
        self.git.stop()
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()


class Choice(ForgeTest):
    def test_gitea_wins_when_gitea_variables_are_set(self):
        os.environ.update(GITEA_REPOSITORY="o/r", GITHUB_REPOSITORY="x/y")
        self.assertEqual((rel.forge(), rel.repo()), ("gitea", "o/r"))

    def test_github_otherwise_and_bad_value_refused(self):
        os.environ.update(GITHUB_REPOSITORY="x/y")
        self.assertEqual((rel.forge(), rel.repo()), ("github", "x/y"))
        os.environ["RELEASE_FORGE"] = "gitlab"
        with self.assertRaises(SystemExit):
            rel.forge()


class GitHub(ForgeTest):
    def test_publish(self):
        os.environ.update(GITHUB_REPOSITORY="o/r", GITHUB_TOKEN="ghs_x", GITHUB_API_URL=self.base)
        Fake.routes[("POST", "/repos/o/r/releases")] = (201, {
            "id": 7, "upload_url": f"{self.base}/uploads/repos/o/r/releases/7/assets{{?name,label}}"})
        for name in ("meshcore-collector-1.0.0.tar.gz", "meshcore-collector-1.0.0.tar.gz.sha256"):
            Fake.routes[("POST", f"/uploads/repos/o/r/releases/7/assets?name={name}")] = (201, {"id": 1})
        rel.publish("v1.0.0", self.out)
        paths = [p for m, p, h, b in Fake.seen]
        self.assertEqual(paths[0], "/repos/o/r/releases/tags/v1.0.0")         # exists check (404)
        created = json.loads(Fake.seen[1][3])
        self.assertEqual(created["tag_name"], "v1.0.0")
        self.assertIn("- first", created["body"])
        upload = next((h, b) for m, p, h, b in Fake.seen if p.endswith("?name=meshcore-collector-1.0.0.tar.gz"))
        self.assertEqual(upload[1], b"\x1f\x8barchive")
        self.assertEqual(upload[0]["Content-Type"], "application/octet-stream")
        self.assertTrue(all(h["Authorization"] == "Bearer ghs_x" for m, p, h, b in Fake.seen))
        self.assertTrue(any(p.endswith(".sha256") for p in paths))

    def test_existing_release_is_not_replaced(self):
        os.environ.update(GITHUB_REPOSITORY="o/r", GITHUB_TOKEN="ghs_x", GITHUB_API_URL=self.base)
        Fake.routes[("GET", "/repos/o/r/releases/tags/v1.0.0")] = (200, {"id": 1})
        with self.assertRaises(SystemExit):
            rel.publish("v1.0.0", self.out)
        self.assertEqual([m for m, *_ in Fake.seen], ["GET"])


class Gitea(ForgeTest):
    def test_publish(self):
        os.environ.update(GITEA_REPOSITORY="o/r", GITEA_TOKEN="gt_x", GITEA_SERVER_URL=self.base)
        Fake.routes[("POST", "/api/v1/repos/o/r/releases")] = (201, {"id": 7})
        for name in ("meshcore-collector-1.0.0.tar.gz", "meshcore-collector-1.0.0.tar.gz.sha256"):
            Fake.routes[("POST", f"/api/v1/repos/o/r/releases/7/assets?name={name}")] = (201, {"id": 1})
        rel.publish("v1.0.0", self.out)
        uploads = [(h, b) for m, p, h, b in Fake.seen if "/assets?" in p]
        self.assertEqual(len(uploads), 2)
        self.assertTrue(uploads[0][0]["Content-Type"].startswith("multipart/form-data"))
        self.assertTrue(all(h["Authorization"] == "token gt_x" for m, p, h, b in Fake.seen))


if __name__ == "__main__":
    unittest.main()
