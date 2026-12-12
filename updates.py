"""
Firmware update monitoring for LoRa OTA repeaters.

Firmware builds are published as Gitea (or Forgejo) or GitHub releases (see meshcore-hazelwood-firmware):
each release carries a manifest.json listing every image with its OTA target id
and, for nRF52 images, the .hex delta base and its base_hash. A node reports the
base_hash of the image it runs (`ota self`). This module matches that hash to a
release (or to a .hex in a local archive folder), finds the newest release image
for the same target and variant, and checks with motatool whether an in-place
delta between them fits the node's flash. It does not send anything to nodes.

    node base_hash --> base image (release or archive) --+
                                                          +--> motatool build --> ready / needs DFU
    latest release manifest --> newest image, same variant +
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import aiohttp
from urllib.parse import urlsplit

import fileio

log = logging.getLogger("meshcore_influx.updates")

# <env>-<full|reduced>-ota-<version>-<commit8>.hex, as build.sh names nRF52 images.
HEX_NAME = re.compile(r"^(?P<env>.+?)-(?P<variant>full-ota|reduced-ota)-(?P<version>.+)-(?P<commit>[0-9a-f]{8})\.hex$")
TOO_BIG = "exceeds the authenticated staging span"
# v1.19.0.1-hz.111.1: upstream version, -<label>.<upstream commits since that version's tag>.<local>.
# The label is the firmware build's site label (hz for Hazelwood): 1-8 lowercase letters.
VERSION = re.compile(r"v?(\d+(?:\.\d+)*)(?:-[a-z]{1,8}\.(\d+)(?:\.(\d+))?)?")


# manifest.json (see the firmware build's README, "Release manifest"). A release with
# another schema, or a manifest that can't be read, is skipped and reported.
MANIFEST_SCHEMA = 1
BASE_HASH = re.compile(r"[0-9A-F]{16}")
VARIANTS = ("full-ota", "reduced-ota")


def manifest_problem(manifest) -> Optional[str]:
    """Why a release's manifest.json can't be used, or None if it can."""
    if not isinstance(manifest, dict):
        return "manifest.json is not a JSON object"
    if manifest.get("schema") != MANIFEST_SCHEMA:
        return (f"manifest.json schema {manifest.get('schema')!r}; this collector reads schema "
                f"{MANIFEST_SCHEMA} (a newer MeshCore Collector may read it)")
    if not isinstance(manifest.get("targets"), dict):
        return "manifest.json has no targets"
    return None


def delta_bases(manifest: dict):
    """(env, artifact) for each usable LoRa OTA delta base in a schema-1 manifest. Entries
    that aren't one (no base_hash: .uf2, .zip, logs) or are malformed are left out; the
    file name must be a plain .hex name, since it names a file in the cache."""
    for env, info in manifest["targets"].items():
        if not isinstance(info, dict) or not isinstance(info.get("artifacts"), list):
            continue
        for a in info["artifacts"]:
            if not isinstance(a, dict) or "base_hash" not in a:
                continue
            f = a.get("file")
            if (isinstance(a["base_hash"], str) and BASE_HASH.fullmatch(a["base_hash"])
                    and a.get("variant") in VARIANTS and isinstance(f, str) and f.endswith(".hex")
                    and f == os.path.basename(f) and f not in (".hex", "..hex")):
                yield env, a
            else:
                log.warning("manifest artifact skipped: %r", {k: a.get(k) for k in ("file", "variant", "base_hash")})


def version_key(label: str) -> Optional[tuple]:
    """Sort key for a firmware version label, or None if it isn't one."""
    m = VERSION.match(label or "")
    if not m:
        return None
    nums = tuple(int(x) for x in m[1].split("."))
    return (nums + (0,) * (6 - len(nums)))[:6] + (int(m[2] or 0), int(m[3] or 0))


def release_order(rel: dict, manifest: Optional[dict]) -> tuple:
    """Sort key, oldest first: firmware version, then publish time and id.

    By version, not publish time, so that a bridge release built later from an older
    upstream commit sorts before the newer releases. Releases whose version can't be
    read sort before all that can, by time. Not created_at alone: Gitea gives every
    release made from one tag push the same created_at; the id breaks ties."""
    key = version_key((manifest or {}).get("firmware_version", ""))
    return ((1, key) if key else (0, ()), rel.get("published_at") or rel.get("created_at", ""), rel.get("id", 0))


@dataclass
class Image:
    """One .hex delta base, from a release or a local archive folder."""
    base_hash: str
    env: str
    variant: str          # "full-ota" or "reduced-ota"
    version: str
    file: str             # file name
    tag: str = ""         # release tag ("" = local archive)
    path: str = ""        # local path once known/downloaded
    published: str = ""   # release publish time (ISO 8601), for ordering


GITHUB_HOSTS = ("github.com", "www.github.com")


def split_repo_url(value: str) -> tuple[str, str]:
    """("https://server[/prefix]", "owner/name") from a repository URL such as
    https://github.com/owner/name or http://gitea:3000/owner/name(.git). A bare
    "owner/name" (older configs, with a separate url) gives ("", "owner/name")."""
    value = value.strip().rstrip("/")
    if "://" not in value:
        return "", value.strip("/")
    parts = urlsplit(value)
    path = [p for p in parts.path.split("/") if p]
    if len(path) < 2:
        raise ValueError(f"[updates]: {value!r} is not a repository URL (https://server/owner/name)")
    owner, name = path[-2], path[-1].removesuffix(".git")
    return f"{parts.scheme}://{parts.netloc}" + "".join("/" + p for p in path[:-2]), f"{owner}/{name}"


@dataclass
class UpdatesCfg:
    enabled: bool = False
    provider: str = "gitea"           # "gitea" (also Forgejo) or "github"
    url: str = ""                     # server; "" with github = github.com
    repo: str = ""                    # owner/name (in the config also the repository's URL)
    token: str = ""                   # only needed for private repos
    interval_hours: int = 6           # release check interval
    motatool: str = "motatool"
    cache_dir: str = "updates"
    archive_dirs: tuple = ()          # folders with .hex images not published as releases

    @classmethod
    def from_raw(cls, raw: dict, state_dir: str) -> "UpdatesCfg":
        unknown = set(raw) - {"enabled", "provider", "url", "gitea_url", "repo", "token", "interval_hours",
                              "motatool", "cache_dir", "archive_dirs"}
        if unknown:
            raise ValueError(f"[updates]: unknown setting(s) {', '.join(sorted(unknown))}")
        url, repo = split_repo_url(str(raw.get("repo", "")))
        cfg = cls(
            enabled=bool(raw.get("enabled", False)),
            # A github.com repository URL needs no provider setting.
            provider=str(raw.get("provider") or ("github" if urlsplit(url).hostname in GITHUB_HOSTS else "gitea")).lower(),
            url=url or str(raw.get("url") or raw.get("gitea_url", "")).rstrip("/"),   # url/gitea_url: older configs
            repo=repo,
            token=str(raw.get("token", "")),
            interval_hours=int(raw.get("interval_hours", 6)),
            motatool=str(raw.get("motatool", "motatool")),
            cache_dir=str(raw.get("cache_dir", "") or os.path.join(state_dir, "updates")),
            archive_dirs=tuple(str(d) for d in raw.get("archive_dirs", [])),
        )
        if cfg.provider not in ("gitea", "github"):
            raise ValueError('[updates]: provider must be "gitea" or "github"')
        if cfg.enabled and not ((cfg.url or cfg.provider == "github") and cfg.repo.count("/") == 1):
            raise ValueError("[updates]: repo (the repository's URL, e.g. https://github.com/owner/name) "
                             "is required when enabled")
        if cfg.interval_hours < 1:
            raise ValueError("[updates]: interval_hours must be >= 1")
        return cfg


def hex_base_hash(path: str) -> tuple[int, str]:
    """(body_len, base_hash) of an Intel HEX image: sha256 of everything before the
    last EndF trailer, first 8 bytes in upper-case hex, as `ota self` reports it."""
    chunks: dict[int, bytes] = {}
    upper = 0
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line.startswith(":"):
                continue
            rec = bytes.fromhex(line[1:])
            n, addr, kind, data = rec[0], int.from_bytes(rec[1:3], "big"), rec[3], rec[4:4 + rec[0]]
            if kind == 0x00:
                chunks[upper + addr] = data
            elif kind == 0x02:
                upper = int.from_bytes(data, "big") << 4
            elif kind == 0x04:
                upper = int.from_bytes(data, "big") << 16
            elif kind == 0x01:
                break
    if not chunks:
        raise ValueError(f"{path}: no data records")
    start = min(chunks)
    image = bytearray(b"\xff" * (max(a + len(d) for a, d in chunks.items()) - start))
    for a, d in chunks.items():
        image[a - start:a - start + len(d)] = d
    endf = image.rfind(b"EndF")
    if endf < 0:
        raise ValueError(f"{path}: no EndF trailer")
    return endf, hashlib.sha256(image[:endf]).hexdigest()[:16].upper()


def parse_ota_self(reply: str) -> dict:
    """`self body=561888 image=561944 base_hash=DCD5DBA71C240589 | ... | internal store:308K |
    bootloader: delta apply OK` (or `| storage unsafe: <reason>`)."""
    out: dict = {}
    if m := re.search(r"base_hash=([0-9A-Fa-f]{16})", reply):
        out["base_hash"] = m.group(1).upper()
    if m := re.search(r"\bbody=(\d+)", reply):
        out["body"] = int(m.group(1))
    if m := re.search(r"(internal|QSPI|SD) store:(?:ERR )?(\d+)K", reply):
        out["store"] = f"{m.group(1)} {m.group(2)}K"
    if m := re.search(r"bootloader: ([^|]+)", reply):
        out["bootloader"] = m.group(1).strip()
    if m := re.search(r"storage unsafe: ([^|]+)", reply):
        out["storage_unsafe"] = m.group(1).strip()
    return out


def parse_ota_status(reply: str) -> dict:
    out: dict = {}
    if m := re.search(r"target:([0-9A-Fa-f]{8})", reply):
        out["target"] = "0x" + m.group(1).upper()
    return out


def parse_ota_config(reply: str) -> dict:
    m = re.search(r"\bhops=(\d+)", reply)
    return {"hops": int(m.group(1))} if m else {}


MOTATOOL_TIMEOUT = 600      # seconds for one `motatool build`


async def _stop(proc: Optional[asyncio.subprocess.Process]) -> None:
    """Kill a child process that is still running and reap it."""
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    await proc.wait()


class Updates:
    """Release index + per-node delta checks. All results are plain dicts for the state file."""

    def __init__(self, cfg: UpdatesCfg):
        self.cfg = cfg
        self.by_hash: dict[str, Image] = {}
        self.latest: dict[tuple[str, str], Image] = {}      # (env, variant) -> newest release image
        self.by_tag: dict[str, dict[tuple[str, str], Image]] = {}   # release -> its images, for pinning
        self.release_list: list[dict] = []                   # newest first: tag, version, published
        self.status: dict = {"checked": None, "error": None, "latest_tag": None, "releases": 0, "skipped": []}
        self._skipped: dict[str, str] = {}      # release tag -> why its manifest can't be used
        self._last_check = 0.0
        self._manifests: dict[str, dict] = {}                # tag -> manifest (cached)
        self._assets: dict[tuple[str, str], str] = {}        # (tag, file) -> GitHub asset API url
        self._too_big: dict[tuple[str, str], str] = {}       # (from, to) base_hash -> motatool's answer
        self._lock = asyncio.Lock()
        self._file_locks: dict[str, asyncio.Lock] = {}     # .mota or image path -> lock: one build or download of it at a time

    def due(self) -> bool:
        return self.cfg.enabled and time.time() - self._last_check >= self.cfg.interval_hours * 3600

    def next_due(self) -> Optional[float]:
        return self._last_check + self.cfg.interval_hours * 3600 if self.cfg.enabled else None

    def published(self, tag: str) -> Optional[float]:
        """Publish time (epoch) of a release in the index, for the auto-update soak time."""
        when = next((img.published for img in self.by_tag.get(tag, {}).values() if img.published), "")
        try:
            return datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp() if when else None
        except ValueError:
            return None

    # ---- index ----
    def _headers(self) -> dict:
        h = {"Accept": "application/vnd.github+json"} if self.cfg.provider == "github" else {}
        return {**h, "Authorization": f"token {self.cfg.token}"} if self.cfg.token else h

    def _releases_url(self) -> str:
        if self.cfg.provider == "github":
            # github.com has its API on api.github.com; GitHub Enterprise serves it under /api/v3.
            host = urlsplit(self.cfg.url).hostname or "github.com"
            api = "https://api.github.com" if host in ("github.com", "www.github.com") else f"{self.cfg.url}/api/v3"
            return f"{api}/repos/{self.cfg.repo}/releases?per_page=50"
        return f"{self.cfg.url}/api/v1/repos/{self.cfg.repo}/releases?limit=50"

    async def _download(self, http: aiohttp.ClientSession, tag: str, file: str) -> bytes:
        if self.cfg.provider == "github":
            # The asset API works for private repos too. It redirects to signed storage that
            # rejects our Authorization header, so follow the redirect without it.
            url = self._assets.get((tag, file))
            if not url:
                raise ValueError(f"{file} is not an asset of release {tag}")
            async with http.get(url, headers={"Accept": "application/octet-stream"}, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    url = resp.headers["Location"]
                else:
                    resp.raise_for_status()
                    return await resp.read()
            async with aiohttp.ClientSession(timeout=http.timeout) as plain, plain.get(url) as resp:
                resp.raise_for_status()
                return await resp.read()
        # Not browser_download_url: that uses Gitea's public ROOT_URL, which may not be
        # reachable from here when url is an internal address.
        async with http.get(f"{self.cfg.url}/{self.cfg.repo}/releases/download/{tag}/{file}") as resp:
            resp.raise_for_status()
            return await resp.read()

    async def refresh(self, force: bool = False) -> None:
        if not self.cfg.enabled or not (force or self.due()):
            return
        self._last_check = time.time()
        async with self._lock:
            try:
                await self._refresh()
                self.status.update(checked=time.time(), error=None)
            except Exception as e:  # noqa: BLE001 - keep the previous index
                self.status.update(checked=time.time(), error=str(e) or type(e).__name__)
                log.error("release check failed: %s", self.status["error"])

    async def _refresh(self) -> None:
        by_hash: dict[str, Image] = {}
        for d in self.cfg.archive_dirs:
            for root, _, files in os.walk(os.path.expanduser(d)):
                for name in files:
                    if not (m := HEX_NAME.match(name)):
                        continue
                    path = os.path.join(root, name)
                    try:
                        _, h = await asyncio.to_thread(hex_base_hash, path)
                    except (OSError, ValueError) as e:
                        log.warning("skipping archive image %s: %s", path, e)
                        continue
                    by_hash.setdefault(h, Image(h, m["env"], m["variant"], m["version"], name, path=path))

        api = self._releases_url()
        latest: dict[tuple[str, str], Image] = {}
        by_tag: dict[str, dict[tuple[str, str], Image]] = {}
        release_list: list[dict] = []
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(headers=self._headers(), timeout=timeout) as http:
            async with http.get(api) as resp:
                resp.raise_for_status()
                releases = await resp.json()
            releases = [r for r in releases if not r.get("draft")]
            for rel in releases:
                tag = rel["tag_name"]
                for a in rel.get("assets", []):
                    if a.get("url"):
                        self._assets[(tag, a["name"])] = a["url"]
                if (tag not in self._manifests and tag not in self._skipped
                        and any(a["name"] == "manifest.json" for a in rel.get("assets", []))):
                    try:
                        manifest = json.loads(await self._download(http, tag, "manifest.json"))
                    except ValueError as e:                 # not JSON (UnicodeDecodeError is one)
                        manifest, problem = None, f"manifest.json is not valid JSON ({e})"
                    else:
                        problem = manifest_problem(manifest)
                    if problem:
                        self._skipped[tag] = problem
                        log.warning("release %s skipped: %s", tag, problem)
                    else:
                        self._manifests[tag] = manifest
            releases.sort(key=lambda r: release_order(r, self._manifests.get(r["tag_name"])))
            for rel in releases:
                tag = rel["tag_name"]
                manifest = self._manifests.get(tag)
                if manifest is None:
                    continue
                for env, a in delta_bases(manifest):
                    img = Image(a["base_hash"], env, a["variant"], manifest.get("firmware_version", ""),
                                a["file"], tag=tag, published=rel.get("published_at") or rel.get("created_at", ""))
                    by_hash[img.base_hash] = img     # a release beats an archive copy of the same image
                    latest[(env, img.variant)] = img
                    by_tag.setdefault(tag, {})[(env, img.variant)] = img
                if tag in by_tag:
                    release_list.insert(0, {"tag": tag, "version": manifest.get("firmware_version", ""),
                                            "url": rel.get("html_url", ""),
                                            "published": rel.get("published_at") or rel.get("created_at", "")})
        self.by_hash, self.latest, self.by_tag, self.release_list = by_hash, latest, by_tag, release_list
        newest = releases[-1]["tag_name"] if releases else None
        if newest != self.status["latest_tag"]:
            log.info("firmware releases: %d, newest %s; %d known images", len(releases), newest, len(by_hash))
        present = {r["tag_name"] for r in releases}
        self.status.update(latest_tag=newest, releases=len(releases),
                           skipped=[{"tag": t, "reason": r} for t, r in self._skipped.items() if t in present])

    async def _local(self, img: Image) -> str:
        """Path to the image's .hex, downloading a release asset into the cache if needed."""
        if img.path and os.path.exists(img.path):
            return img.path
        path = os.path.join(self.cfg.cache_dir, "images", img.tag, img.file)
        async with self._file_locks.setdefault(path, asyncio.Lock()):   # one download of it at a time
            return await self._fetch(img, path)

    async def _fetch(self, img: Image, path: str) -> str:
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            async with aiohttp.ClientSession(headers=self._headers(),
                                             timeout=aiohttp.ClientTimeout(total=300)) as http:
                data = await self._download(http, img.tag, img.file)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            _, h = hex_base_hash(tmp)
            if h != img.base_hash:
                os.remove(tmp)
                raise ValueError(f"{img.file}: downloaded image hash {h} != manifest {img.base_hash}")
            fileio.replace_synced(tmp, path)
        img.path = path
        return path

    def candidates(self, base_hash: str, limit: int = 10) -> list[dict]:
        """Releases, newest first, newer (by firmware version) than the one the node runs and carrying an
        image for its target and variant: what it could be updated to. All of them when it
        runs an archive image; none when its image is unknown."""
        base = self.by_hash.get(base_hash)
        if base is None:
            return []
        out = []
        for rel in self.release_list:
            if base.tag and rel["tag"] == base.tag:
                break
            img = self.by_tag.get(rel["tag"], {}).get((base.env, base.variant))
            if img is not None and img.base_hash != base_hash:
                out.append(rel)
        return out[:limit]

    # ---- per-node check ----
    async def check(self, ota: dict, previous: Optional[dict] = None, tag: str = "") -> Optional[dict]:
        """Evaluate one node from its recorded `ota` info. Returns the update dict, or the
        previous one unchanged when neither the node's image nor the release index changed.
        tag: a pinned release (auto-update schedules) instead of the newest one; the dict
        then describes that release, with the same keys."""
        if not self.cfg.enabled or not ota.get("base_hash"):
            return None
        if not self.by_hash:      # index not loaded (e.g. the server is unreachable): keep what we had
            return previous
        base_hash = ota["base_hash"]
        key = f"{base_hash}:{tag or self.status['latest_tag']}"
        if previous and previous.get("key") == key and previous.get("status") != "error":
            return previous
        res: dict = {"key": key, "checked": time.time(), "base_hash": base_hash}

        base = self.by_hash.get(base_hash)
        if base is None:
            return {**res, "status": "unknown_base",
                    "message": "running image not found in any release or archive folder"}
        res.update(current_version=base.version, current_tag=base.tag or "archive",
                   env=base.env, variant=base.variant)
        if tag and tag not in self.by_tag:
            return {**res, "status": "no_release", "latest_tag": tag,
                    "message": f"pinned release {tag} is not among the last 50 releases (deleted?)"}
        target = (self.by_tag[tag] if tag else self.latest).get((base.env, base.variant))
        if target is None:
            return {**res, "status": "no_release",
                    "message": f"{tag or 'no release'} has no {base.env} {base.variant} image"}
        res.update(latest_version=target.version, latest_tag=target.tag)
        if target.base_hash == base_hash:
            return {**res, "status": "up_to_date", "message": ""}
        if "delta apply OK" not in ota.get("bootloader", ""):
            return {**res, "status": "no_delta_support",
                    "message": f"bootloader: {ota.get('bootloader') or ota.get('storage_unsafe') or 'unknown'}"}

        return {**res, **await self._delta(base, target)}

    async def _delta(self, base: Image, target: Image) -> dict:
        """Build (or reuse) the in-place delta base -> target: {status: ready|needs_dfu|error,
        message, and for ready delta_bytes and mota}. "Too big" answers are remembered too."""
        if (hit := self._too_big.get((base.base_hash, target.base_hash))) is not None:
            return {"status": "needs_dfu", "message": hit}
        try:
            base_path, target_path = await self._local(base), await self._local(target)
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "message": f"download failed: {e}"}
        out_dir = os.path.join(self.cfg.cache_dir, "motas", target.tag)
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, f"{base.base_hash}_to_{target.base_hash}.mota")
        # The release check, the Updates dialog and a rollout can ask for the same delta at
        # once; one builds it (through out + ".tmp"), the others then find it built.
        async with self._file_locks.setdefault(out, asyncio.Lock()):
            return await self._build_delta(base, target, base_path, target_path, out)

    async def _build_delta(self, base: Image, target: Image, base_path: str, target_path: str, out: str) -> dict:
        if (hit := self._too_big.get((base.base_hash, target.base_hash))) is not None:
            return {"status": "needs_dfu", "message": hit}
        if not os.path.exists(out):
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.cfg.motatool, "build", "--base", base_path, "--fw", target_path,
                    "--patch-type", "in-place", "--out", out + ".tmp",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                text = (await asyncio.wait_for(proc.communicate(), timeout=MOTATOOL_TIMEOUT))[0].decode(errors="replace")
            except (OSError, asyncio.TimeoutError) as e:
                await _stop(proc)
                return {"status": "error", "message": f"motatool: {e or type(e).__name__}"}
            except asyncio.CancelledError:
                await _stop(proc)        # nobody waits for it any more; it must not keep writing .tmp
                raise
            if proc.returncode != 0:
                msg = text.strip().splitlines()[-1] if text.strip() else f"exit {proc.returncode}"
                if TOO_BIG in text:
                    msg = "delta too big for in-place OTA: " + msg
                    self._too_big[(base.base_hash, target.base_hash)] = msg
                    return {"status": "needs_dfu", "message": msg}
                return {"status": "error", "message": "motatool: " + msg}
            fileio.replace_synced(out + ".tmp", out)
        return {"status": "ready", "delta_bytes": os.path.getsize(out), "mota": out, "message": ""}

    async def lora_path(self, ota: dict, tag: str, progress=None) -> dict:
        """When the running image -> release `tag` delta is too big for LoRa, look for a chain
        of LoRa-sized deltas through the releases in between. Greedy: from the current image,
        hop to the newest release (up to `tag`) whose delta fits, then repeat from there.
        {"hops": [{tag, version, delta_bytes}, ...]} ending at `tag`, or {"hops": [], "message"}.
        progress(text), if given, hears each delta it tries."""
        base = self.by_hash.get(ota.get("base_hash", ""))
        target = self.by_tag.get(tag, {}).get((base.env, base.variant)) if base else None
        if base is None or target is None:
            return {"hops": [], "message": "no image of that release for this node"}
        if "delta apply OK" not in ota.get("bootloader", ""):
            return {"hops": [], "message": "the bootloader can't apply deltas"}
        # Releases between the running one and `tag`, oldest first, then `tag` itself.
        newer = [r["tag"] for r in self.candidates(base.base_hash, limit=50)]
        if tag not in newer:
            return {"hops": [], "message": f"{tag} is not newer than the running release"}
        steps = [self.by_tag[t][(base.env, base.variant)] for t in reversed(newer[newer.index(tag):])]
        if len(steps) < 2:
            return {"hops": [], "message": "no release in between to step through"}
        hops, cur, i = [], base, 0          # steps[:i] are at or behind cur
        while cur is not target:
            for j in range(len(steps) - 1, i - 1, -1):
                if progress:
                    progress(f"delta {cur.version or cur.tag or 'running image'} → {steps[j].version or steps[j].tag}")
                d = await self._delta(cur, steps[j])
                if d["status"] == "ready":
                    hops.append({"tag": steps[j].tag, "version": steps[j].version,
                                 "delta_bytes": d["delta_bytes"]})
                    cur, i = steps[j], j + 1
                    break
                if d["status"] == "error":
                    return {"hops": [], "message": f"{cur.tag or 'running image'} -> {steps[j].tag}: {d['message']}"}
            else:
                return {"hops": [], "message": f"no release after {cur.tag or 'the running image'} "
                                               "has a delta small enough for LoRa"}
        return {"hops": hops, "message": ""}
