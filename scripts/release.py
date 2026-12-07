#!/usr/bin/env python3
"""Build and publish a release of MeshCore Collector (meshcore-collector).

A release is a vX.Y.Z tag with a matching "## [X.Y.Z] - YYYY-MM-DD" entry in
CHANGELOG.md. The archive holds the files tracked at the tag (minus CI files and docs/)
plus a VERSION file, which install.sh copies when it installs from an unpacked
archive. The tar inside is reproducible: the same tag always gives the same
tar. The gzip around it can differ between Python builds (their zlib), so
compare a rebuild with `gunzip -c`, not the .tar.gz bytes.

Usage:
  release.py notes VERSION       print CHANGELOG.md's entry for VERSION (exit 1 if none)
  release.py build TAG OUT_DIR   write OUT_DIR/<name>-X.Y.Z.tar.gz and its .sha256
  release.py publish TAG OUT_DIR create the release TAG, notes from CHANGELOG.md, with
                                 both files attached; refuses if the release exists

publish goes to Gitea or GitHub (RELEASE_FORGE=gitea|github; default gitea when
any GITEA_* variable is set, since Gitea Actions also sets GITHUB_*):
  Gitea:  GITEA_SERVER_URL, GITEA_REPOSITORY, GITEA_TOKEN
  GitHub: GITHUB_REPOSITORY, GITHUB_TOKEN, GITHUB_API_URL (default https://api.github.com)
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
NAME = "meshcore-collector"
TAG = re.compile(r"v(\d+\.\d+\.\d+)")
EXCLUDE = re.compile(r"(\.gitea/.*|\.github/.*|\.gitignore|docs/.*)")   # CI, and README pictures + demo data


def version_of(tag: str) -> str:
    m = TAG.fullmatch(tag)
    if not m:
        raise SystemExit(f"{tag!r} is not a release tag (vX.Y.Z)")
    return m[1]


def changelog_entry(text: str, version: str) -> str:
    """The body of CHANGELOG.md's "## [X.Y.Z] - date" (or "## X.Y.Z") section, or ""."""
    head = re.compile(rf"## \[?{re.escape(version)}\]?(\s+-\s+\d{{4}}-\d{{2}}-\d{{2}})?\s*")
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if head.fullmatch(line.strip()):
            body = []
            for line in lines[i + 1:]:
                if line.startswith("## "):
                    break
                body.append(line)
            return "\n".join(body).strip()
    return ""


def git(*args: str, cwd: Path = HERE) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout


def archive_name(version: str) -> str:
    return f"{NAME}-{version}.tar.gz"


def build(tag: str, out_dir: Path, repo: Path = HERE) -> Path:
    """Write the archive of the files tracked at `tag`, and its .sha256. Returns the archive."""
    version = version_of(tag)
    if not changelog_entry(git("show", f"{tag}:CHANGELOG.md", cwd=repo).decode(), version):
        raise SystemExit(f"CHANGELOG.md at {tag} has no entry for {version}")
    mtime = int(git("log", "-1", "--format=%ct", f"{tag}^{{commit}}", cwd=repo))
    prefix = f"{NAME}-{version}/"
    files = []
    for line in git("ls-tree", "-r", "-z", tag, cwd=repo).split(b"\0"):
        if not line:
            continue
        meta, path = line.decode().split("\t", 1)
        mode, kind, obj = meta.split()
        if kind != "blob" or EXCLUDE.fullmatch(path):
            continue
        if mode == "120000":
            raise SystemExit(f"{path}: symlinks aren't supported in the archive")
        files.append((path, 0o755 if mode == "100755" else 0o644, git("cat-file", "blob", obj, cwd=repo)))
    files.append(("VERSION", 0o644, f"{tag}\n".encode()))

    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=mtime) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
        dirs = sorted({prefix + p[:i + 1] for p, _, _ in files for i, c in enumerate(p) if c == "/"} | {prefix})
        for d in dirs:
            tar.addfile(_info(d, tarfile.DIRTYPE, 0o755, 0, mtime))
        for path, mode, data in sorted(files):
            tar.addfile(_info(prefix + path, tarfile.REGTYPE, mode, len(data), mtime), io.BytesIO(data))
    out_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / archive_name(version)
    archive.write_bytes(buf.getvalue())
    digest = hashlib.sha256(buf.getvalue()).hexdigest()
    (out_dir / (archive.name + ".sha256")).write_text(f"{digest}  {archive.name}\n")
    print(f"{archive} ({len(buf.getvalue())} B, {len(files)} files) sha256 {digest}")
    return archive


def _info(name: str, kind: bytes, mode: int, size: int, mtime: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.size, info.mtime = kind, mode, size, mtime
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def forge() -> str:
    name = os.environ.get("RELEASE_FORGE") or (
        "gitea" if any(k.startswith("GITEA_") for k in os.environ) else "github")
    if name not in ("gitea", "github"):
        raise SystemExit(f"RELEASE_FORGE={name}: use gitea or github")
    return name


def repo() -> str:
    return os.environ["GITEA_REPOSITORY" if forge() == "gitea" else "GITHUB_REPOSITORY"]


def api(method: str, path: str, body: bytes | None = None, content_type: str = "application/json"):
    """A forge API call; `path` is relative to the API root, or a full URL."""
    if path.startswith(("https://", "http://")):
        url = path
    elif forge() == "gitea":
        url = os.environ["GITEA_SERVER_URL"].rstrip("/") + "/api/v1" + path
    else:
        url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/") + path
    req = urllib.request.Request(url, data=body, method=method)
    if forge() == "gitea":
        req.add_header("Authorization", "token " + os.environ["GITEA_TOKEN"])
    else:
        req.add_unredirected_header("Authorization", "Bearer " + os.environ["GITHUB_TOKEN"])
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", content_type)
    with urllib.request.urlopen(req, timeout=300) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else None


def release_exists(tag: str) -> bool:
    try:
        api("GET", f"/repos/{repo()}/releases/tags/{urllib.parse.quote(tag)}")
        return True
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return False
        raise


def upload(release: dict, path: Path) -> None:
    if forge() == "github":
        # GitHub takes the raw bytes at the release's upload_url ("...assets{?name,label}").
        url = release["upload_url"].split("{", 1)[0] + f"?name={urllib.parse.quote(path.name)}"
        api("POST", url, path.read_bytes(), "application/octet-stream")
        return
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"attachment\"; "
            f"filename=\"{path.name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    body += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    api("POST", f"/repos/{repo()}/releases/{release['id']}/assets"
                f"?name={urllib.parse.quote(path.name)}", body, f"multipart/form-data; boundary={boundary}")


def publish(tag: str, out_dir: Path) -> None:
    version = version_of(tag)
    if release_exists(tag):
        raise SystemExit(f"release {tag} already exists; a release is never replaced")
    archive = out_dir / archive_name(version)
    checksum = out_dir / (archive.name + ".sha256")
    for f in (archive, checksum):
        if not f.is_file():
            raise SystemExit(f"{f} is missing; run build first")
    notes = changelog_entry(git("show", f"{tag}:CHANGELOG.md").decode(), version)
    sha = checksum.read_text().split()[0]
    payload = {"tag_name": tag, "name": f"{NAME} {version}", "draft": False, "prerelease": False,
               "body": f"{notes}\n\n---\n\n`{archive.name}` SHA-256: `{sha}`\n\n"
                       f"Install or upgrade: unpack it, then `sudo ./install.sh` in the folder (see README.md)."}
    release = api("POST", f"/repos/{repo()}/releases", json.dumps(payload).encode())
    for f in (archive, checksum):
        print(f"uploading {f.name}")
        upload(release, f)
    print(f"published {tag}")


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "notes":
        entry = changelog_entry((HERE / "CHANGELOG.md").read_text(), argv[1].lstrip("v"))
        if not entry:
            print(f"CHANGELOG.md has no entry for {argv[1]}", file=sys.stderr)
            return 1
        print(entry)
        return 0
    if len(argv) == 3 and argv[0] == "build":
        build(argv[1], Path(argv[2]))
        return 0
    if len(argv) == 3 and argv[0] == "publish":
        publish(argv[1], Path(argv[2]))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
