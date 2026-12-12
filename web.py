"""
Web UI for meshcore_influx: status, node (repeater/companion) management, companion radio and
InfluxDB settings. Runs inside the collector's event loop (aiohttp).

Security model: one admin password (scrypt hash in [web] password_hash),
in-memory session tokens in an HttpOnly SameSite=Strict cookie, and every
mutating /api/ request must be JSON, with or without a body (auth_mw; blocks
form posts and bare requests from other pages, including other ports on this host). Secrets are
never sent to the browser; they come back as SECRET and are left unchanged.
"""

import asyncio
import copy
import datetime
import glob
import importlib.metadata
import json
import logging
import os
import platform
import re
import secrets
import subprocess
import time
from pathlib import Path

from aiohttp import web

import meshcore_influx as mi
import nodeconfig as ncfg
import radios as rd
import rollout as ro

log = logging.getLogger("meshcore_influx.web")

STATIC = Path(__file__).with_name("static")
STARTED = time.time()
SOURCE = "https://github.com/rkoberholtz/meshcore-collector"


def _git(app_dir: Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(app_dir), *args], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def collector_build(app_dir: Path = Path(__file__).parent) -> dict:
    """The running build. install.sh writes VERSION (`git describe`, or the release tag) and,
    from a checkout, BRANCH; without them (run from a checkout) ask git. A branch other than
    main goes into the version name: "v2.4.0-3-g7cb6615 (dev)"."""
    describe = _read(app_dir / "VERSION")
    branch = _read(app_dir / "BRANCH") if describe else ""
    if not describe:
        describe = _git(app_dir, "describe", "--always", "--dirty", "--tags")
        branch = _git(app_dir, "rev-parse", "--abbrev-ref", "HEAD") if describe else ""
    branch = "" if branch in ("", "HEAD") else branch
    describe = describe or "unknown"
    return {"version": describe + (f" ({branch})" if branch and branch != "main" else ""),
            "branch": branch, "ref": changelog_ref(describe)}


def collector_version(app_dir: Path = Path(__file__).parent) -> str:
    return collector_build(app_dir)["version"]


def changelog_ref(describe: str) -> str:
    """Where the running code's CHANGELOG is: its commit for a build after a tag
    (v2.4.0-3-g7cb6615 → 7cb6615), the tag for a release, main when unknown."""
    d = re.sub(r"-dirty$", "", describe)
    if m := re.search(r"-g([0-9a-f]{7,40})$", d):
        return m.group(1)
    if re.fullmatch(r"[0-9a-f]{7,40}|v?\d+(\.\d+)*", d):
        return d
    return "main"


def about_info() -> dict:
    """For the About page."""
    libs = {}
    for lib in ("meshcore", "aiohttp", "influxdb-client"):
        try:
            libs[lib] = importlib.metadata.version(lib)
        except importlib.metadata.PackageNotFoundError:
            pass
    build = collector_build()
    return {"name": "MeshCore Collector", "version": build["version"], "branch": build["branch"], "started": STARTED,
            "python": platform.python_version(), "libraries": libs, "license": "MIT",
            "copyright": "© 2026 Rich O.", "source": SOURCE,
            "changelog": f"{SOURCE}/blob/{build['ref']}/CHANGELOG.md"}
SECRET = "__unchanged__"
SESSION_TTL = 7 * 86400
COOKIE = "mcsession"

# One [[radios]] entry; port is the serial device, or the TCP port.
RADIO_KEYS = {"name": str, "type": str, "port": str, "baudrate": int, "host": str, "address": str, "pin": str,
              "ota_host": str, "roles": list}
INFLUX_KEYS = {"url": str, "token": str, "org": str, "bucket": str}
POLL_KEYS = {"interval_seconds": int, "retries": int, "timeout_seconds": float,
             "low_battery_mv": int, "recover_battery_mv": int,
             "low_battery_interval_seconds": int, "low_battery_skip": list,
             "local_stats_interval_seconds": int, "location_interval_seconds": int}
REPEATER_KEYS = {"name": str, "password": str, "pubkey_prefix": str, "enabled": bool,
                 "status": bool, "telemetry": bool, "neighbours": bool, "history": bool,
                 "interval_seconds": int, "low_battery_mv": int, "recover_battery_mv": int,
                 "low_battery_interval_seconds": int, "low_battery_skip": list, "group": str,
                 "firmware": str, "extra_settings": list}
COMPANION_KEYS = {"name": str, "pubkey_prefix": str, "enabled": bool, "location": bool,
                  "interval_seconds": int, "low_battery_mv": int, "recover_battery_mv": int,
                  "low_battery_interval_seconds": int, "group": str}
NODE_SCHEMAS = {"repeater": REPEATER_KEYS, "companion": COMPANION_KEYS}
ADVERT_KEYS = {"interval_hours": int, "flood": bool}
# OTA settings the UI may change. Paths to programs and folders stay file-only: a web
# password must not be enough to make the collector run something else.
UPDATES_KEYS = {"enabled": bool, "provider": str, "url": str, "repo": str, "token": str, "interval_hours": int}
ROLLOUT_KEYS = {"enabled": bool, "temp_radio": str, "temp_radio_minutes": int, "method": str, "temp_radio2": str}
SECRET_KEYS = {"token", "password", "pin"}


class Api:
    def __init__(self, col: "mi.Collector", logbuf: "mi.LogBuffer"):
        self.col = col
        self.logbuf = logbuf
        self.sessions: dict[str, float] = {}
        self.fail_delay = 0.0

    # ------------------------------------------------------------ helpers
    def _authed(self, request: web.Request) -> bool:
        tok = request.cookies.get(COOKIE)
        exp = self.sessions.get(tok or "")
        if exp and exp > time.time():
            return True
        self.sessions.pop(tok or "", None)
        return False

    @staticmethod
    async def _json(request: web.Request) -> dict:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON required")
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="invalid JSON") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="expected a JSON object")
        return body

    @staticmethod
    def _clean(body: dict, schema: dict, old: dict) -> dict:
        """Coerce types, drop blanks (= inherit/default), keep secrets that came back masked."""
        out = {}
        for k, typ in schema.items():
            if k not in body:
                if k in old:
                    out[k] = old[k]
                continue
            v = body[k]
            if k in SECRET_KEYS and v == SECRET:
                if k in old:
                    out[k] = old[k]
                continue
            if v is None or v == "":
                continue
            try:
                if typ is bool:
                    if not isinstance(v, bool):           # bool("false") is True
                        raise ValueError
                    out[k] = v
                elif typ in (int, float) and isinstance(v, bool):
                    raise ValueError
                elif typ is int and isinstance(v, float):
                    if not v.is_integer():                # int(3.7) is 3
                        raise ValueError
                    out[k] = int(v)
                elif typ is list:
                    if not isinstance(v, list):
                        raise ValueError
                    out[k] = [str(x) for x in v]
                else:
                    out[k] = typ(v)
                    if typ is str:
                        out[k] = out[k].strip() if k not in SECRET_KEYS else out[k]
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text=f"{k}: invalid value {v!r}") from None
        return out

    @staticmethod
    def _mask(d: dict) -> dict:
        return {k: (SECRET if k in SECRET_KEYS and v else v) for k, v in d.items()}

    async def _apply(self, raw: dict, renamed=None) -> web.Response:
        try:
            await self.col.update_config(raw, renamed)
        except mi.ConfigChanged as e:
            raise web.HTTPConflict(text=str(e)) from None
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e)) from None
        except OSError as e:
            raise web.HTTPInternalServerError(text=f"could not save config: {e}") from None
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ auth
    async def login(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        stored = self.col.cfg.web.get("password_hash", "")
        if not stored:
            raise web.HTTPForbidden(text="No web password set. On the server run: "
                                         "meshcore_influx.py -c <config> --set-password")
        if not mi.verify_password(str(body.get("password", "")), stored):
            self.fail_delay = min(self.fail_delay + 1, 5)
            await asyncio.sleep(self.fail_delay)
            raise web.HTTPUnauthorized(text="wrong password")
        self.fail_delay = 0
        tok = secrets.token_urlsafe(32)
        now = time.time()
        self.sessions = {t: e for t, e in self.sessions.items() if e > now}
        self.sessions[tok] = now + SESSION_TTL
        resp = web.json_response({"ok": True})
        resp.set_cookie(COOKIE, tok, max_age=SESSION_TTL, httponly=True, samesite="Strict",
                        secure=request.secure)
        return resp

    async def logout(self, request: web.Request) -> web.Response:
        self.sessions.pop(request.cookies.get(COOKIE, ""), None)
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE)
        return resp

    async def change_password(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        if not mi.verify_password(str(body.get("current", "")), self.col.cfg.web.get("password_hash", "")):
            raise web.HTTPBadRequest(text="current password is wrong")
        new = str(body.get("new", ""))
        if len(new) < 8:
            raise web.HTTPBadRequest(text="new password must be at least 8 characters")
        raw = copy.deepcopy(self.col.raw)
        raw.setdefault("web", {})["password_hash"] = mi.hash_password(new)
        current = request.cookies.get(COOKIE, "")
        self.sessions = {current: self.sessions[current]} if current in self.sessions else {}
        return await self._apply(raw)

    # ------------------------------------------------------------ read
    async def status(self, request: web.Request) -> web.Response:
        col, now = self.col, time.time()
        nodes = []
        for r in col.cfg.nodes:
            st = col.states.get(r.name, mi.RepeaterState())
            nodes.append({
                "name": r.name, "type": r.kind, "enabled": r.enabled, "group": r.group,
                "low_power": bool(st.low_power) and r.battery.enabled,
                "battery_mv": st.battery_mv,
                "interval": st.interval(r),
                "last_poll": st.last_poll or None,
                "last_success": st.last_success or None,
                "next_due": st.next_due(r) if r.enabled else None,
                "polling": col.polling == r.name,
                "queued": r.name in col.force,
                "result": st.last_result,
                "ota": st.ota,
                "update": {k: v for k, v in st.update.items() if k not in ("key", "mota")},
                # the release the node runs, when its image is one of them
                "running_tag": getattr(col.updates.by_hash.get(st.ota.get("base_hash", "")), "tag", "") or None,
                "upgrade": (ro.is_upgrade(st.firmware, st.update.get("latest_version", ""))
                            if st.update.get("status") == "ready" else None),
                "auto": col.auto_status(r.name, now),
            })
        return web.json_response({
            "now": now,
            "companion": {**col.companion, "configured": col.cfg.companion_configured,
                          "radio": col.cfg.radios.poller.name if col.cfg.radios.poller else None},
            "radios": [{"name": r.name, "type": r.type, "roles": list(r.roles), "summary": r.summary(),
                        "check": col.radio_check(r)} for r in col.cfg.radios.radios],
            "ota_ready": col.ota_ready(),
            "influx": {**col.influx_status, "configured": col.cfg.influx_configured,
                       "url": col.cfg.influx.get("url", ""), "bucket": col.cfg.influx.get("bucket", "")},
            "nodes": nodes,
            "local": {**col.local, "interval": col.cfg.local_interval,
                      "pubkey": (col.mc.self_info or {}).get("public_key", "")[:12] if col.mc else ""},
            "advert": {**col.advert, "interval_hours": col.cfg.advert_hours, "flood_default": col.cfg.advert_flood,
                       "next_auto": col.advert_next_due()},
            "updates": {**col.updates.status, "enabled": col.cfg.updates.enabled,
                        "release_list": col.updates.release_list,
                        "repo": col.cfg.updates.repo, "next_check": col.updates.next_due(),
                        "check": "running" if col.update_checking else
                                 "queued" if col._update_check_requested else None,
                        "options": col.update_options_overview()},
            "ota_radio": col.ota_radio,
            "rollout": {**col.rollout.state, "enabled": col.cfg.rollout.enabled,
                        "forwarding_restore": {n: {"repeat": fr["repeat"], "error": fr.get("error"),
                                                   "attempts": fr.get("attempts", 0)}
                                               for n, fr in col.forwarding_restore.items()},
                        "default_temp_radio": col.cfg.rollout.temp_radio,
                        "default_temp_radio2": col.cfg.rollout.temp_radio2,
                        "default_method": col.cfg.rollout.method,
                        "temp_radio_minutes": col.cfg.rollout.temp_radio_minutes},
            "auto_update": {"enabled": col.cfg.auto_update.enabled, "tz": time.strftime("%Z"),
                            "schedules": [{"name": s.name, "window_open": s.window_at(
                                              datetime.datetime.fromtimestamp(now)) is not None,
                                           "next_window": (n.timestamp() if (n := s.next_start(
                                              datetime.datetime.fromtimestamp(now))) else None)}
                                          for s in col.cfg.auto_update.schedules]},
            "dry_run": col.dry_run,
        })

    async def get_config(self, request: web.Request) -> web.Response:
        raw, c = self.col.raw, self.col.cfg
        poll = {k: v for k, v in raw.get("poll", {}).items() if k in POLL_KEYS}
        return web.json_response({
            "radios": [self._mask(r) for r in (raw["radios"] if "radios" in raw else rd.legacy(raw))],
            "influxdb": self._mask(raw.get("influxdb", {})),
            "poll": poll,
            "nodes": [{**self._mask(r), "type": kind} for kind in NODE_SCHEMAS for r in raw.get(kind, [])],
            "advert": raw.get("advert", {}),
            "updates": self._mask(raw.get("updates", {})),
            "rollout": raw.get("rollout", {}),
            "auto_update": raw.get("auto_update", {}),
            "groups": c.groups,
            # what the file-only settings resolve to, for display
            "ota_paths": {"runner": c.rollout.runner, "python": c.rollout.python, "meshcli": c.rollout.meshcli,
                          "motatool": c.rollout.motatool, "work_dir": c.rollout.work_dir,
                          "cache_dir": c.updates.cache_dir, "archive_dirs": list(c.updates.archive_dirs)},
            "web": {k: v for k, v in raw.get("web", {}).items() if k != "password_hash"},
        })

    async def contacts(self, request: web.Request) -> web.Response:
        configured = {r.name.lower() for r in self.col.cfg.nodes}
        prefixes = [r.pubkey_prefix for r in self.col.cfg.nodes if r.pubkey_prefix]
        out = []
        for c in self.col.contacts():
            c["configured"] = c["name"].lower() in configured or any(c["pubkey"].startswith(p) for p in prefixes)
            out.append(c)
        out.sort(key=lambda c: ({2: 0, 1: 1}.get(c["type"], 2), -c["last_advert"]))
        return web.json_response({"connected": self.col.companion["connected"], "contacts": out})

    async def serial_ports(self, request: web.Request) -> web.Response:
        ports = []
        for path in sorted(glob.glob("/dev/serial/by-id/*")):
            ports.append({"path": path, "desc": os.path.basename(path), "target": os.path.realpath(path)})
        try:
            from serial.tools import list_ports
            seen = {p["target"] for p in ports}
            for p in list_ports.comports():
                if p.device not in seen:
                    ports.append({"path": p.device, "desc": p.description or "", "target": p.device})
        except Exception:  # noqa: BLE001 - pyserial missing or platform quirk
            pass
        return web.json_response({"ports": ports})

    async def logs(self, request: web.Request) -> web.Response:
        return web.json_response({"lines": list(self.logbuf.lines)[-300:]})

    # ------------------------------------------------------------ write
    async def put_section(self, request: web.Request) -> web.Response:
        section = request.match_info["section"]
        schema = {"influxdb": INFLUX_KEYS, "poll": POLL_KEYS,
                  "advert": ADVERT_KEYS, "updates": UPDATES_KEYS, "rollout": ROLLOUT_KEYS}.get(section)
        if schema is None:
            raise web.HTTPNotFound()
        body = await self._json(request)
        raw = copy.deepcopy(self.col.raw)
        old = raw.get(section, {})
        new = self._clean(body, schema, old)
        # keep keys we don't manage from the UI (e.g. poll.state_file)
        new.update({k: v for k, v in old.items() if k not in schema})
        if section == "updates":
            new.pop("gitea_url", None)       # older name of url
            if "://" in str(new.get("repo", "")):
                new.pop("url", None)         # repo is the whole repository URL now
        raw[section] = new
        return await self._apply(raw)

    async def put_radios(self, request: web.Request) -> web.Response:
        """The whole [[radios]] list. Each entry may carry "was" (its name before an edit) so
        a masked PIN keeps its stored value. Replaces [connection] and the OTA radio keys
        of [rollout] in older configs; Config.from_raw validates it."""
        body = await self._json(request)
        raw = copy.deepcopy(self.col.raw)
        old = {r.get("name", "").lower(): r for r in (raw["radios"] if "radios" in raw else rd.legacy(raw))}
        radios = []
        for r in body.get("radios", []):
            if not isinstance(r, dict):
                raise web.HTTPBadRequest(text="radios: invalid value")
            prev = old.get(str(r.get("was") or r.get("name", "")).lower(), {})
            new = self._clean(r, RADIO_KEYS, {k: v for k, v in prev.items() if k in SECRET_KEYS})
            kind = new.get("type", "serial")
            # only the fields of its type (e.g. no stale host after switching to USB)
            keep = {"serial": ("port", "baudrate", "ota_host"), "tcp": ("host", "port"),
                    "ble": ("address", "pin")}.get(kind, ())
            new = {k: v for k, v in new.items() if k in ("name", "type", "roles", *keep)}
            if kind == "tcp" and "port" in new:
                try:
                    new["port"] = int(new["port"])
                except ValueError:
                    raise web.HTTPBadRequest(text=f"{new.get('name')}: TCP port must be a number") from None
            new.setdefault("roles", [])
            radios.append(new)
        raw["radios"] = radios
        raw.pop("connection", None)
        for k in rd.LEGACY_ROLLOUT_KEYS:
            raw.get("rollout", {}).pop(k, None)
        return await self._apply(raw)

    async def check_radio(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(await self.col.check_radio(request.match_info["name"], identify=True))
        except ValueError as e:
            raise web.HTTPNotFound(text=str(e)) from None

    async def put_auto_update(self, request: web.Request) -> web.Response:
        """The whole [auto_update] section: enabled and the schedules with their nodes.
        Config.from_raw validates it (days, times, node and relay names)."""
        body = await self._json(request)
        try:
            schedules = [{
                "name": str(s.get("name", "")).strip(), "days": [str(d) for d in s.get("days", [])],
                "start": str(s.get("start", "")), "end": str(s.get("end", "")),
                "soak_hours": int(s.get("soak_hours", 24)),
                **({"canary": str(s["canary"])} if s.get("canary") else {}),
                **({"release": str(s["release"]).strip()} if s.get("release") else {}),
                **({"method": str(s["method"])} if s.get("method") else {}),
                "nodes": [{"name": str(n.get("name", "")), **({"relay": str(n["relay"])} if n.get("relay") else {})}
                          for n in s.get("nodes", [])],
            } for s in body.get("schedules", [])]
        except (TypeError, ValueError, AttributeError):
            raise web.HTTPBadRequest(text="schedules: invalid value") from None
        raw = copy.deepcopy(self.col.raw)
        raw["auto_update"] = {"enabled": bool(body.get("enabled", False)), "schedules": schedules}
        return await self._apply(raw)

    async def put_groups(self, request: web.Request) -> web.Response:
        """The Nodes list groups, in order: {"groups": [names], "renamed": {old: new}}.
        Nodes follow a rename; nodes in a group that is no longer listed become ungrouped."""
        body = await self._json(request)
        groups = [str(g).strip() for g in body.get("groups", []) if str(g).strip()]
        renamed = {str(k): str(v).strip() for k, v in (body.get("renamed") or {}).items()}
        raw = copy.deepcopy(self.col.raw)
        for kind in NODE_SCHEMAS:
            for n in raw.get(kind, []):
                g = renamed.get(n.get("group", ""), n.get("group", ""))
                if g in groups:
                    n["group"] = g
                else:
                    n.pop("group", None)
        raw["groups"] = {"names": groups}
        return await self._apply(raw)

    async def auto_resume(self, request: web.Request) -> web.Response:
        try:
            self.col.resume_auto(request.match_info["name"])
        except ValueError as e:
            raise web.HTTPNotFound(text=str(e)) from None
        return web.json_response({"ok": True})

    async def test_influx(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        ic = self._clean(body, INFLUX_KEYS, self.col.raw.get("influxdb", {}))
        return web.json_response(await mi.influx_test(ic))

    def _find(self, raw: dict, name: str) -> tuple[str, int]:
        for kind in NODE_SCHEMAS:
            for i, r in enumerate(raw.get(kind, [])):
                if r.get("name", "").lower() == name.lower():
                    return kind, i
        raise web.HTTPNotFound(text=f"no node named {name!r}")

    async def add_node(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        kind = body.pop("type", "repeater")
        if kind not in NODE_SCHEMAS:
            raise web.HTTPBadRequest(text="type must be repeater or companion")
        raw = copy.deepcopy(self.col.raw)
        raw.setdefault(kind, []).append(self._clean(body, NODE_SCHEMAS[kind], {}))
        resp = await self._apply(raw)
        self.col.request_poll(raw[kind][-1]["name"])
        return resp

    async def update_node(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        body.pop("type", None)          # a node's type can't change; delete and re-add instead
        raw = copy.deepcopy(self.col.raw)
        kind, i = self._find(raw, request.match_info["name"])
        old = raw[kind][i]
        # Override fields absent from the body mean "inherit": don't carry the old value over.
        # The password, firmware variant and extra settings are managed elsewhere (never in this
        # form), so they are kept as they are.
        keep = {k: v for k, v in old.items() if k in ("password", "firmware", "extra_settings") or k in body}
        new = self._clean(body, NODE_SCHEMAS[kind], keep)
        raw[kind][i] = new
        renamed = {old["name"]: new["name"]} if new.get("name") and new["name"] != old["name"] else None
        if renamed:
            _schedules_rename(raw, old["name"], new["name"])
        return await self._apply(raw, renamed)

    async def delete_node(self, request: web.Request) -> web.Response:
        raw = copy.deepcopy(self.col.raw)
        kind, i = self._find(raw, request.match_info["name"])
        _schedules_rename(raw, raw[kind][i]["name"], None)
        del raw[kind][i]
        return await self._apply(raw)

    async def poll_now(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        if not any(r.name == name for r in self.col.cfg.nodes):
            raise web.HTTPNotFound(text=f"no node named {name!r}")
        self.col.request_poll(name)
        return web.json_response({"ok": True})

    async def check_updates(self, request: web.Request) -> web.Response:
        if not self.col.cfg.updates.enabled:
            raise web.HTTPConflict(text="update checks are not enabled ([updates] in the config)")
        self.col.request_update_check()
        return web.json_response({"ok": True, "queued": True})

    async def forwarding(self, request: web.Request) -> web.Response:
        """A relay candidate's `repeat` setting, read over the collector's companion."""
        name = request.match_info["name"]
        try:
            return web.json_response({"repeat": await self.col.get_forwarding(name)})
        except ValueError as e:
            raise web.HTTPNotFound(text=str(e)) from None
        except (RuntimeError, asyncio.TimeoutError) as e:
            raise web.HTTPServiceUnavailable(text=str(e) or "timed out") from None

    # ------------------------------------------------------------ a repeater's own settings
    def _repeater(self, request: web.Request) -> "mi.NodeCfg":
        name = request.match_info["name"]
        rpt = next((r for r in self.col.cfg.nodes if r.name.lower() == name.lower()), None)
        if rpt is None:
            raise web.HTTPNotFound(text=f"no node named {name!r}")
        if rpt.kind != "repeater":
            raise web.HTTPBadRequest(text=f"{rpt.name} is a companion; it has no settings to manage")
        return rpt

    async def node_config(self, request: web.Request) -> web.Response:
        """The node's settings as it last reported them, with the catalogue to render them."""
        rpt = self._repeater(request)
        snap = self.col.node_config.get(rpt.name) or {}
        return web.json_response({
            "node": rpt.name, "ts": snap.get("ts"), "job": self.col.config_jobs.get(rpt.name),
            "firmware": rpt.firmware, "extra": list(rpt.extra),
            "variants": [{"id": v.id, "label": v.label, "help": v.help, "extra": len(v.options)}
                         for v in ncfg.VARIANTS],
            "options": [ncfg.view(o, (snap.get("opts") or {}).get(o.key))
                        for o in ncfg.options_for(rpt.firmware, rpt.extra)],
        })

    async def refresh_node_config(self, request: web.Request) -> web.Response:
        """Read settings from the node in the background; GET the config for progress.
        {"keys": [...]} reads just those, an empty body reads every setting."""
        body = await self._json(request)
        keys = body.get("keys") or None
        if keys is not None and not isinstance(keys, list):
            raise web.HTTPBadRequest(text="keys must be a list of setting names")
        rpt = self._repeater(request)
        try:
            job = self.col.request_config_read(rpt.name, keys)
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e)) from None
        return web.json_response({"ok": True, "job": job})

    async def put_node_firmware(self, request: web.Request) -> web.Response:
        """Which firmware this node runs (a catalogue variant) and any settings it has that
        the catalogue doesn't know: {"firmware": "keymind", "extra_settings": ["a.b"]}.
        Leaves the rest of the node's entry alone."""
        body = await self._json(request)
        raw = copy.deepcopy(self.col.raw)
        kind, i = self._find(raw, request.match_info["name"])
        if kind != "repeater":
            raise web.HTTPBadRequest(text="a companion has no settings to manage")
        node = raw[kind][i]
        if "firmware" in body:
            firmware = str(body["firmware"] or "").strip().lower()
            try:
                ncfg.variant(firmware)
            except ValueError as e:
                raise web.HTTPBadRequest(text=str(e)) from None
            if firmware:
                node["firmware"] = firmware
            else:
                node.pop("firmware", None)
        if "extra_settings" in body:
            try:
                extra = ncfg.extra_keys(body["extra_settings"])
            except (TypeError, ValueError) as e:
                raise web.HTTPBadRequest(text=str(e)) from None
            if extra:
                node["extra_settings"] = list(extra)
            else:
                node.pop("extra_settings", None)
        return await self._apply(raw)

    async def put_node_config(self, request: web.Request) -> web.Response:
        """One setting at a time: it is written to the node, then read back."""
        body = await self._json(request)
        if "value" not in body:
            raise web.HTTPBadRequest(text="value is required")
        rpt, key = self._repeater(request), request.match_info["key"]
        try:
            entry = await self.col.write_node_config(rpt.name, key, body["value"])
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e)) from None
        except (RuntimeError, asyncio.TimeoutError) as e:
            raise web.HTTPServiceUnavailable(text=str(e) or "the node did not answer") from None
        return web.json_response({"ok": True, "changed": entry.pop("changed", False),
                                  "option": ncfg.view(ncfg.lookup(key, rpt.firmware, rpt.extra), entry)})

    async def node_cli_command(self, request: web.Request) -> web.Response:
        """Run one CLI command on a repeater: {"cmd": "get tx"} -> its reply. The settings
        window's console; the same queue as polls and settings reads, so nothing overlaps."""
        body = await self._json(request)
        if isinstance(body.get("cmd"), (list, tuple, dict)):
            raise web.HTTPBadRequest(text="one command at a time")
        rpt = self._repeater(request)
        try:
            out = await self.col.run_node_command(rpt.name, str(body.get("cmd") or ""))
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e)) from None
        except (RuntimeError, asyncio.TimeoutError) as e:
            raise web.HTTPServiceUnavailable(text=str(e) or "the node did not answer") from None
        return web.json_response({"ok": True, **out})

    async def export_node_config(self, request: web.Request) -> web.Response:
        """The settings as last read, as a JSON file: values, the CLI commands that would set
        them, and what the node doesn't have. Secrets stay on the server."""
        rpt = self._repeater(request)
        snap = self.col.node_config.get(rpt.name) or {}
        opts = snap.get("opts") or {}
        settings, commands, unsupported, errors, secrets = {}, [], [], {}, []
        for o in ncfg.options_for(rpt.firmware, rpt.extra):
            e = opts.get(o.key) or {}
            if e.get("unsupported"):
                unsupported.append(o.key)
                continue
            if e.get("err"):
                errors[o.key] = e["err"]
                continue
            value = e.get("v")
            if value is None:
                continue                      # never read, or the node gave no value to keep
            if o.kind == "secret":
                secrets.append(o.key)
                settings[o.key] = ncfg.MASK
                continue          # a secret is not written back out of the server
            settings[o.key] = value
            if o.set_cmd and o.roundtrip:
                try:
                    commands.append(o.cmd_set(value))
                except (TypeError, ValueError, KeyError):
                    pass          # a value the node reported but this form can't rebuild
        body = json.dumps({
            "node": rpt.name,
            "read": (datetime.datetime.fromtimestamp(snap["ts"]).astimezone()
                     .isoformat(timespec="seconds") if snap.get("ts") else None),
            "settings": settings,
            "commands": commands,
            "unsupported": unsupported,
            "errors": errors,
            "secrets_omitted": secrets,
        }, indent=2) + "\n"
        filename = re.sub(r"[^A-Za-z0-9._-]+", "-", rpt.name).strip("-") or "repeater"
        return web.Response(text=body, content_type="application/json", headers={
            "Content-Disposition": f'attachment; filename="{filename}-settings.json"'})

    async def node_updates(self, request: web.Request) -> web.Response:
        """The releases a node could be updated to (Collector._work_out_update_options), as
        worked out in the background. Until that is done: {"pending": true, "state":
        working|queued, ...}, with this node moved to the front; ask again."""
        name = request.match_info["name"]
        if not any(r.name == name for r in self.col.cfg.nodes):
            raise web.HTTPNotFound(text=f"no node named {name!r}")
        if not self.col.cfg.updates.enabled:
            raise web.HTTPConflict(text="update checks are not enabled ([updates] in the config)")
        answer = self.col.update_options.result(name, self.col.update_options_key(name))
        if answer is None:
            self.col.want_update_options([name], front=True)
            return web.json_response({"node": name, "pending": True, **self.col.update_options.status(name)})
        if "error" in answer:
            raise web.HTTPInternalServerError(text=f"couldn't work out the updates: {answer['error']}")
        return web.json_response(answer)

    async def install(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        relay = str(body.get("relay", "") or "")
        enabled_fwd = False
        update = None
        chain = None
        if tag := str(body.get("tag", "") or ""):
            name = request.match_info["name"]
            st = self.col.states.get(name)
            if st is None or not st.ota.get("base_hash"):
                raise web.HTTPBadRequest(text=f"{name}'s running image isn't known yet (poll it first)")
            if tag not in {r["tag"] for r in self.col.updates.candidates(st.ota["base_hash"], limit=50)}:
                raise web.HTTPBadRequest(text=f"{tag} is not an available update for {name}")
            update = await self.col.updates.check(st.ota, tag=tag) or {}
            if update.get("status") == "needs_dfu":
                raise web.HTTPBadRequest(text=f"{tag} is too big to send over LoRa; update {name} over Bluetooth")
            if (final := str(body.get("chain_to", "") or "")) and final != tag:
                # A multi-step update: recompute the steps, and they must start with `tag`.
                try:
                    update, chain = await self.col.lora_chain(name, final)
                except ValueError as e:
                    raise web.HTTPBadRequest(text=f"no LoRa path to {final} through {tag}: {e}") from None
                if chain[0]["tag"] != tag:
                    raise web.HTTPBadRequest(text=f"no LoRa path to {final} through {tag}: "
                                                  "the steps changed; reopen Updates…")
        try:
            minutes = body.get("temp_radio_minutes")
            minutes = None if minutes in (None, "") else int(minutes)
            if relay:
                if self.col.rollout.running:
                    raise RuntimeError(f"a rollout to {self.col.rollout.state['node']} is already running")
                # A relay with forwarding off would drop every packet for the target.
                if await self.col.get_forwarding(relay) == "off":
                    if not body.get("relay_enable_forwarding"):
                        raise ValueError(f"{relay} has forwarding off (repeat off), so it can't relay; "
                                         "allow it to be turned on for this update")
                    enabled_fwd = True
                    await self.col.enable_forwarding_for_update(relay)
            await self.col.start_rollout(request.match_info["name"], str(body.get("temp_radio", "")),
                                   bool(body.get("allow_non_upgrade", False)), minutes, relay,
                                   update=update, method=str(body.get("method", "") or ""), chain=chain)
        except (ValueError, RuntimeError, asyncio.TimeoutError) as e:
            if enabled_fwd and relay in self.col.forwarding_restore:
                self.col.forwarding_restore[relay]["next_try"] = 0     # nothing started: put it back now
                self.col.wake.set()
            if isinstance(e, ValueError):
                raise web.HTTPBadRequest(text=str(e)) from None
            raise web.HTTPConflict(text=str(e) or "timed out talking to the relay") from None
        if enabled_fwd:
            self.col.rollout.state["relay_forwarding"] = "turned on for this update; set back to off afterwards"
        return web.json_response({"ok": True})

    async def rollout_status(self, request: web.Request) -> web.Response:
        try:
            since = int(request.query.get("since", 0))
        except ValueError:
            raise web.HTTPBadRequest(text="since must be a number") from None
        r = self.col.rollout
        return web.json_response({"state": r.state,
                                  "lines": [{"seq": n, "ts": ts, "text": t} for n, ts, t in r.lines_since(since)]})

    async def rollout_history(self, request: web.Request) -> web.Response:
        nodes = tuple(r.name for r in self.col.cfg.nodes)
        return web.json_response({"runs": await asyncio.to_thread(self.col.rollout.history, nodes)})

    async def rollout_run_log(self, request: web.Request) -> web.Response:
        try:
            text = await asyncio.to_thread(self.col.rollout.run_log, request.match_info["id"])
        except (ValueError, OSError):
            raise web.HTTPNotFound(text="no log for that run") from None
        return web.Response(text=text, content_type="text/plain")

    async def rollout_cancel(self, request: web.Request) -> web.Response:
        await self._json(request)
        dropped = self.col.cancel_chain()    # no further steps of a multi-step update
        try:
            self.col.rollout.cancel()
        except RuntimeError as e:
            if not dropped:
                raise web.HTTPConflict(text=str(e)) from None
        return web.json_response({"ok": True})

    async def poll_local(self, request: web.Request) -> web.Response:
        self.col._local_last = 0.0
        self.col.wake.set()
        return web.json_response({"ok": True})

    async def send_advert(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        if not self.col.companion["connected"]:
            raise web.HTTPConflict(text="companion radio not connected")
        self.col.request_advert(bool(body.get("flood", False)))
        return web.json_response({"ok": True, "queued": True})

    async def contact_qr(self, request: web.Request) -> web.Response:
        uri = self.col.companion.get("uri")
        if not uri:
            raise web.HTTPNotFound(text="contact card not available (companion not connected?)")
        import io
        import segno
        buf = io.BytesIO()
        segno.make(uri, error="m").save(buf, kind="svg", scale=5, border=2, dark="#000", light="#fff",
                                       xmldecl=False, svgns=True)
        return web.Response(body=buf.getvalue(), content_type="image/svg+xml")

    async def reconnect(self, request: web.Request) -> web.Response:
        self.col._reconnect = True
        self.col._next_connect = 0.0
        self.col.wake.set()
        return web.json_response({"ok": True})


def _schedules_rename(raw: dict, old: str, new) -> None:
    """Follow a node rename (new = name) or deletion (new = None) in [auto_update]."""
    for s in raw.get("auto_update", {}).get("schedules", []):
        if s.get("canary") == old:
            if new:
                s["canary"] = new
            else:
                s.pop("canary")
        nodes = []
        for n in s.get("nodes", []):
            if n.get("relay") == old:
                n = {k: v for k, v in n.items() if k != "relay"} | ({"relay": new} if new else {})
            if n.get("name") == old:
                if not new:
                    continue
                n = {**n, "name": new}
            nodes.append(n)
        s["nodes"] = nodes


@web.middleware
async def auth_mw(request: web.Request, handler):
    api: Api = request.app["api"]
    api.col.reload_if_changed()
    path = request.path
    if path.startswith("/api/") and path not in ("/api/login", "/api/session"):
        if not api._authed(request):
            raise web.HTTPUnauthorized(text="login required")
    # Every change is JSON, even one without a body. A form post or a bare request from
    # another page can't be: the session cookie is SameSite=Strict, but another port on
    # this host counts as the same site, and only a JSON request needs CORS approval.
    if path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS") \
            and request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="JSON required")
    resp = await handler(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


def build_app(col: "mi.Collector", logbuf: "mi.LogBuffer") -> web.Application:
    app = web.Application(middlewares=[auth_mw], client_max_size=64 * 1024)
    api = Api(col, logbuf)
    app["api"] = api

    async def index(request):
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    async def session(request):
        return web.json_response({"authed": api._authed(request),
                                  "password_set": bool(col.cfg.web.get("password_hash"))})

    app.router.add_get("/", index)
    app.router.add_get("/api/session", session)
    app.router.add_post("/api/login", api.login)
    app.router.add_post("/api/logout", api.logout)
    app.router.add_post("/api/password", api.change_password)
    app.router.add_get("/api/status", api.status)
    app.router.add_get("/api/about", lambda request: web.json_response(about_info()))
    app.router.add_get("/api/config", api.get_config)
    app.router.add_put("/api/config/{section}", api.put_section)
    app.router.add_post("/api/influxdb/test", api.test_influx)
    app.router.add_get("/api/contacts", api.contacts)
    app.router.add_get("/api/serial-ports", api.serial_ports)
    app.router.add_get("/api/logs", api.logs)
    app.router.add_post("/api/companion/reconnect", api.reconnect)
    app.router.add_post("/api/companion/refresh", api.poll_local)
    app.router.add_post("/api/companion/advert", api.send_advert)
    app.router.add_get("/api/companion/qr.svg", api.contact_qr)
    app.router.add_post("/api/nodes", api.add_node)
    app.router.add_put("/api/nodes/{name}", api.update_node)
    app.router.add_delete("/api/nodes/{name}", api.delete_node)
    app.router.add_post("/api/nodes/{name}/poll", api.poll_now)
    app.router.add_post("/api/updates/check", api.check_updates)
    app.router.add_get("/api/nodes/{name}/updates", api.node_updates)
    app.router.add_post("/api/nodes/{name}/install", api.install)
    app.router.add_get("/api/rollout", api.rollout_status)
    app.router.add_get("/api/nodes/{name}/forwarding", api.forwarding)
    app.router.add_get("/api/nodes/{name}/config", api.node_config)
    app.router.add_post("/api/nodes/{name}/config/refresh", api.refresh_node_config)
    app.router.add_put("/api/nodes/{name}/config/{key}", api.put_node_config)
    app.router.add_get("/api/nodes/{name}/config/export", api.export_node_config)
    app.router.add_put("/api/nodes/{name}/firmware", api.put_node_firmware)
    app.router.add_post("/api/nodes/{name}/cli", api.node_cli_command)
    app.router.add_post("/api/rollout/cancel", api.rollout_cancel)
    app.router.add_get("/api/rollout/history", api.rollout_history)
    app.router.add_get("/api/rollout/history/{id}/log", api.rollout_run_log)
    app.router.add_put("/api/auto-update", api.put_auto_update)
    app.router.add_put("/api/radios", api.put_radios)
    app.router.add_post("/api/radios/{name}/check", api.check_radio)
    app.router.add_put("/api/groups", api.put_groups)
    app.router.add_post("/api/nodes/{name}/auto-resume", api.auto_resume)
    return app


async def start(col: "mi.Collector", logbuf: "mi.LogBuffer") -> web.AppRunner:
    host = col.cfg.web.get("listen", "0.0.0.0")
    port = int(col.cfg.web.get("port", 8080))
    runner = web.AppRunner(build_app(col, logbuf), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("web UI listening on http://%s:%d/", host, port)
    if not col.cfg.web.get("password_hash"):
        log.warning("no web UI password set; run with --set-password to enable login")
    return runner
