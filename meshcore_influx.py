#!/usr/bin/env python3
"""
Poll MeshCore repeaters (status, telemetry, neighbours) and remote companions
(telemetry, where their owners allow it) over the mesh via a locally attached
companion radio, plus that companion's own stats, and write it all to InfluxDB.
Includes a web interface for managing nodes and the InfluxDB target.

    companion radio (USB / TCP / BLE)  ->  mesh  ->  repeater(s)
                  |
            this script  ->  InfluxDB  ->  Grafana
                  |
              web UI (:8080)

Usage:
    python meshcore_influx.py -c config.toml                  # run forever (+ web UI)
    python meshcore_influx.py -c config.toml --once           # poll due nodes (cron)
    python meshcore_influx.py -c config.toml --once --dry-run # print, don't write
    python meshcore_influx.py -c config.toml --set-password   # set web UI password
"""

import argparse
import asyncio
import base64
import collections
import datetime
import getpass
import json
import logging
import math
import os
import signal
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Optional

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
import tomli_w

from meshcore import MeshCore, EventType
from meshcore.packets import BinaryReqType
from influxdb_client import Point, WritePrecision
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync

import autoupdate as au
import nodeconfig as ncfg
import radios as rd
import rollout as ro
import update_options as uopt
import updates as upd

log = logging.getLogger("meshcore_influx")

# Status response key (meshcore lib) -> InfluxDB field name.
# Counters are cumulative since the repeater last booted (they live in RAM),
# so graph them with non_negative_derivative / increase().
log = logging.getLogger("meshcore_influx")

# Status response key (meshcore lib) -> InfluxDB field name.
# Counters are cumulative since the repeater last booted (they live in RAM),
# so graph them with non_negative_derivative / increase().
STATUS_FIELDS = {
    "bat": "battery_mv",
    "tx_queue_len": "tx_queue_len",
    "noise_floor": "noise_floor_dbm",
    "last_rssi": "last_rssi_dbm",
    "last_snr": "last_snr_db",
    "nb_recv": "packets_recv",
    "nb_sent": "packets_sent",
    "airtime": "tx_airtime_s",
    "rx_airtime": "rx_airtime_s",
    "uptime": "uptime_s",
    "sent_flood": "sent_flood",
    "sent_direct": "sent_direct",
    "recv_flood": "recv_flood",
    "recv_direct": "recv_direct",
    "direct_dups": "direct_dups",  # uint16 on the wire: wraps at 65536
    "flood_dups": "flood_dups",    # uint16 on the wire: wraps at 65536
    "full_evts": "err_flags",      # sticky bitmask: 1=queue full, 2=CAD timeout, 4=startRX timeout
    "recv_errors": "recv_errors",  # firmware >= v1.12
}
FLOAT_STATUS_FIELDS = {"last_snr"}


REQUEST_KINDS = ("status", "telemetry", "neighbours")


@dataclass
class BatteryPolicy:
    """Low-battery back-off with hysteresis: enter below low_mv, leave at/above recover_mv."""
    low_mv: int = 0                 # 0 = disabled
    recover_mv: int = 0
    interval: int = 3600            # poll interval while in low-power mode
    skip: tuple[str, ...] = ("neighbours",)   # requests to skip while in low-power mode

    @property
    def enabled(self) -> bool:
        return self.low_mv > 0


# Keys that may be set in [poll] and overridden per [[repeater]].
POLICY_KEYS = ("interval_seconds", "low_battery_mv", "recover_battery_mv",
               "low_battery_interval_seconds", "low_battery_skip")
REPEATER_KEYS = ("name", "password", "pubkey_prefix", "enabled", *REQUEST_KINDS, "history", "group",
                 "firmware", "extra_settings")
COMPANION_KEYS = ("name", "pubkey_prefix", "enabled", "location", "group")
MAX_GROUP_NAME = 40
NODE_SECTIONS = {"repeater": REPEATER_KEYS, "companion": COMPANION_KEYS}   # TOML [[section]] -> keys

# Telemetry permission bits (firmware SensorManager.h)
TELEM_PERM_BASE, TELEM_PERM_LOCATION, TELEM_PERM_ENVIRONMENT = 0x01, 0x02, 0x04


@dataclass
class NodeCfg:
    """A polled node: a repeater (login + status/telemetry/neighbours) or a
    remote companion (telemetry only, if its owner allows it)."""
    name: str                       # contact name as seen by the companion
    kind: str = "repeater"          # "repeater" or "companion"
    password: str = ""              # repeater: admin or guest password ("" = blank/guest login)
    pubkey_prefix: str = ""         # optional, used instead of name if set
    enabled: bool = True
    status: bool = True
    telemetry: bool = True
    neighbours: bool = True
    location: bool = False          # companion: also request GPS location telemetry
    history: bool = False           # repeater: backfill gaps from its on-device history (admin only)
    interval: int = 900
    battery: BatteryPolicy = field(default_factory=BatteryPolicy)
    group: str = ""                 # the user's own grouping for the Nodes list ("" = ungrouped)
    firmware: str = ""              # a firmware variant's id (nodeconfig.py); "" = stock MeshCore
    extra: tuple = ()               # extra CLI settings this node has that the catalogue doesn't


def _int(v, what: str, minimum: int = 0) -> int:
    try:
        i = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what}: {v!r} is not a whole number") from None
    if i < minimum:
        raise ValueError(f"{what}: must be >= {minimum}")
    return i


def build_node(raw: dict, poll: dict, kind: str = "repeater") -> NodeCfg:
    name = str(raw.get("name", "")).strip()
    if not name:
        raise ValueError(f"{kind} name is required")
    unknown = set(raw) - set(NODE_SECTIONS[kind]) - set(POLICY_KEYS)
    if unknown:
        raise ValueError(f"{name}: unknown setting(s) {', '.join(sorted(unknown))}")
    eff = {k: raw.get(k, poll.get(k)) for k in POLICY_KEYS}
    low = _int(eff["low_battery_mv"] or 0, f"{name}: low_battery_mv")
    recover = _int(eff["recover_battery_mv"] or low, f"{name}: recover_battery_mv")
    if recover < low:
        raise ValueError(f"{name}: recover_battery_mv ({recover}) must be >= low_battery_mv ({low})")
    skip = eff["low_battery_skip"] if eff["low_battery_skip"] is not None else ["neighbours"]
    if bad := set(skip) - set(REQUEST_KINDS):
        raise ValueError(f"{name}: low_battery_skip has unknown item(s) {', '.join(sorted(bad))}")
    pol = BatteryPolicy(
        low_mv=low,
        recover_mv=recover,
        interval=_int(eff["low_battery_interval_seconds"] or 3600, f"{name}: low_battery_interval_seconds", 60),
        skip=tuple(skip),
    )
    prefix = str(raw.get("pubkey_prefix", "")).strip().lower()
    if prefix and any(c not in "0123456789abcdef" for c in prefix):
        raise ValueError(f"{name}: pubkey_prefix must be hex")
    firmware = str(raw.get("firmware", "") or "").strip().lower()
    try:
        ncfg.variant(firmware)
        extra = ncfg.extra_keys(raw.get("extra_settings", ()), drop_secrets=True)
    except ValueError as e:
        raise ValueError(f"{name}: {e}") from None
    if kind == "companion":
        # Companions only answer telemetry requests; there is no login.
        raw = {**raw, "status": False, "telemetry": True, "neighbours": False, "history": False}
    return NodeCfg(
        name=name,
        kind=kind,
        password=str(raw.get("password", "")),
        pubkey_prefix=prefix,
        enabled=bool(raw.get("enabled", True)),
        status=bool(raw.get("status", True)),
        telemetry=bool(raw.get("telemetry", True)),
        neighbours=bool(raw.get("neighbours", True)),
        location=bool(raw.get("location", False)),
        history=bool(raw.get("history", False)),
        interval=_int(eff["interval_seconds"] or 900, f"{name}: interval_seconds", 60),
        battery=pol,
        group=str(raw.get("group", "") or "").strip()[:MAX_GROUP_NAME],
        firmware=firmware,
        extra=extra,
    )


@dataclass
class Config:
    connection: dict               # the polling radio's (radios.py)
    influx: dict
    web: dict
    retries: int = 3
    timeout: float = 0             # 0 = use the radio's suggested timeout
    state_file: str = "state.json"
    local_interval: int = 60       # local companion stats; 0 = off
    location_interval: int = 900   # node locations from the contact list; 0 = off
    advert_hours: int = 0          # automatic self-advert interval; 0 = off
    advert_flood: bool = True      # automatic adverts: flood (whole mesh) or zero-hop
    nodes: list[NodeCfg] = field(default_factory=list)
    updates: upd.UpdatesCfg = field(default_factory=upd.UpdatesCfg)
    rollout: ro.RolloutCfg = field(default_factory=ro.RolloutCfg)
    auto_update: au.AutoUpdateCfg = field(default_factory=au.AutoUpdateCfg)
    groups: list[str] = field(default_factory=list)   # Nodes list group order (may include empty groups)
    radios: rd.Radios = field(default_factory=rd.Radios)

    @property
    def companion_configured(self) -> bool:
        c = self.connection
        return bool({"serial": c.get("port"), "tcp": c.get("host"), "ble": c.get("address")}.get(c.get("type")))

    @property
    def influx_configured(self) -> bool:
        return bool(self.influx.get("url") and self.influx.get("bucket"))

    @classmethod
    def from_raw(cls, raw: dict) -> "Config":
        """Build and validate. Raises ValueError with a user-readable message."""
        poll = raw.get("poll", {})
        radios = rd.Radios.parse(raw)
        conn = dict(radios.poller.conn) if radios.poller else {"type": "serial"}
        nodes = [build_node(r, poll, kind) for kind in NODE_SECTIONS for r in raw.get(kind, [])]
        names = [n.name.lower() for n in nodes]
        if len(names) != len(set(names)):
            raise ValueError("node names must be unique (across repeaters and companions)")
        local_interval = _int(poll.get("local_stats_interval_seconds", 60), "local_stats_interval_seconds")
        if 0 < local_interval < 10:
            raise ValueError("local_stats_interval_seconds: must be 0 (off) or >= 10")
        location_interval = _int(poll.get("location_interval_seconds", 900), "location_interval_seconds")
        if 0 < location_interval < 60:
            raise ValueError("location_interval_seconds: must be 0 (off) or >= 60")
        adv = raw.get("advert", {})
        advert_hours = _int(adv.get("interval_hours", 0), "advert interval_hours")
        if advert_hours and not 3 <= advert_hours <= 168:
            # Same range the repeater firmware enforces for its own flood adverts.
            raise ValueError("advert interval_hours: must be 0 (off) or 3-168")
        state_file = poll.get("state_file", "state.json")
        updates = upd.UpdatesCfg.from_raw(raw.get("updates", {}), os.path.dirname(state_file) or ".")
        rollout_raw = {k: v for k, v in raw.get("rollout", {}).items() if k not in rd.LEGACY_ROLLOUT_KEYS}
        rollout = ro.RolloutCfg.from_raw({**rollout_raw, **radios.rollout_fields()}, updates.motatool)
        groups = []
        for g in raw.get("groups", {}).get("names", []):
            g = str(g).strip()
            if not g or len(g) > MAX_GROUP_NAME:
                raise ValueError(f"[groups]: names must be 1-{MAX_GROUP_NAME} characters")
            if g.lower() in (x.lower() for x in groups):
                raise ValueError(f"[groups]: {g!r} is listed twice")
            groups.append(g)
        # A group set by hand on a node but missing from the list still shows, at the end.
        groups += sorted({n.group for n in nodes if n.group and n.group not in groups})
        auto_update = au.AutoUpdateCfg.from_raw(raw.get("auto_update", {}),
                                                {n.name for n in nodes if n.kind == "repeater"})
        return cls(
            connection=conn,
            influx=dict(raw.get("influxdb", {})),
            web=dict(raw.get("web", {})),
            retries=_int(poll.get("retries", 3), "retries", 1),
            timeout=float(poll.get("timeout_seconds", 0) or 0),
            state_file=state_file,
            local_interval=local_interval,
            location_interval=location_interval,
            advert_hours=advert_hours,
            advert_flood=bool(adv.get("flood", True)),
            nodes=nodes,
            updates=updates,
            rollout=rollout,
            auto_update=auto_update,
            groups=groups,
            radios=radios,
        )


def read_raw(path: str) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


class ConfigChanged(ValueError):
    """The config file changed on disk after the settings a save was built on were read."""


def write_raw(path: str, raw: dict) -> None:
    """Atomically rewrite the config (comments are not preserved), keeping it private."""
    order = ["connection", "influxdb", "poll", "advert", "updates", "rollout", "auto_update", "groups", "web"]
    rest = {k: raw[k] for k in order if k in raw}
    blocks = ("radios", *NODE_SECTIONS)
    rest.update({k: v for k, v in raw.items() if k not in order and k not in blocks})
    text = "# Managed by the MeshCore Collector web UI; hand edits are picked up automatically.\n\n"
    text += tomli_w.dumps(rest)
    # tomli_w inlines short arrays of tables; keep [[radios]]/[[repeater]]/[[companion]] blocks.
    for section in blocks:
        for r in raw.get(section, []):
            text += f"\n[[{section}]]\n" + tomli_w.dumps(r)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Per-repeater schedule / low-power state (persisted so --once from cron works)
# --------------------------------------------------------------------------

@dataclass
class RepeaterState:
    low_power: Optional[bool] = None   # None = no battery reading yet
    last_poll: float = 0.0             # wall-clock epoch of last poll attempt
    battery_mv: Optional[int] = None
    last_success: float = 0.0          # epoch of last fully successful poll
    last_result: dict = field(default_factory=dict)   # summary for the web UI
    firmware: str = ""                 # version string from the owner-info request
    firmware_checked: float = 0.0      # epoch of the last owner-info request
    uptime_s: Optional[int] = None     # last reported uptime, to spot reboots (and possible upgrades)
    history_through: float = 0.0       # epoch up to which battery/temperature are written (live or backfilled)
    ota: dict = field(default_factory=dict)      # running image from `ota self/status/config` (admin)
    ota_checked: float = 0.0           # epoch of the last OTA query
    update: dict = field(default_factory=dict)   # result of the last update check (updates.py)
    auto: dict = field(default_factory=dict)     # automatic updates (autoupdate.py): failures, paused, last
    pinned: dict = field(default_factory=dict)   # update to its schedule's pinned release ({} = no pin)

    def interval(self, rpt: NodeCfg) -> int:
        return rpt.battery.interval if self.low_power else rpt.interval

    def next_due(self, rpt: NodeCfg) -> float:
        return self.last_poll + self.interval(rpt)

    def update_battery(self, rpt: NodeCfg, mv: Optional[int]) -> None:
        pol = rpt.battery
        if mv is None or mv <= 0:      # no reading (failed poll, or board can't measure)
            return
        self.battery_mv = mv
        if not pol.enabled:
            self.low_power = False
            return
        was = self.low_power
        if was is None:
            # Unknown history (first run): be conservative for solar nodes.
            self.low_power = mv < pol.recover_mv
        elif was and mv >= pol.recover_mv:
            self.low_power = False
        elif not was and mv < pol.low_mv:
            self.low_power = True
        if self.low_power != was:
            log.log(logging.INFO if was is None else logging.WARNING,
                    "%s: battery %d mV -> %s mode, polling every %ds", rpt.name, mv,
                    "LOW-POWER" if self.low_power else "normal", self.interval(rpt))


def load_state(path: str) -> dict[str, RepeaterState]:
    known = {f.name for f in fields(RepeaterState)}
    try:
        with open(path) as f:
            return {k: RepeaterState(**{kk: vv for kk, vv in v.items() if kk in known})
                    for k, v in json.load(f).items()}
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001 - corrupt state is not fatal
        log.warning("ignoring unreadable state file %s: %s", path, e)
        return {}


def save_state(path: str, states: dict[str, RepeaterState]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({k: asdict(v) for k, v in states.items()}, f, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Companion radio
# --------------------------------------------------------------------------

async def connect_companion(cx: dict) -> MeshCore:
    kind = cx.get("type", "serial")
    if kind == "serial":
        mc = await MeshCore.create_serial(cx["port"], int(cx.get("baudrate", 115200)))
    elif kind == "tcp":
        mc = await MeshCore.create_tcp(cx["host"], int(cx.get("port", 5000)))
    elif kind == "ble":
        mc = await MeshCore.create_ble(cx.get("address"), pin=cx.get("pin"))
    else:
        raise ValueError(f"unknown connection type {kind!r}")
    if mc is None:
        raise ConnectionError(f"could not connect to companion radio ({kind})")
    log.info("connected to companion %s", mc.self_info.get("name", "?"))
    return mc


def find_contact(mc: MeshCore, rpt: NodeCfg) -> Optional[dict]:
    if rpt.pubkey_prefix:
        return mc.get_contact_by_key_prefix(rpt.pubkey_prefix)
    return mc.get_contact_by_name(rpt.name)


async def retry(what: str, attempts: int, coro_fn):
    """Mesh requests are lossy; retry a few times before giving up."""
    for i in range(1, attempts + 1):
        try:
            res = await coro_fn()
            if res is not None:
                return res
            log.warning("%s: no response (attempt %d/%d)", what, i, attempts)
        except Exception as e:  # noqa: BLE001 - lib raises assorted errors
            log.warning("%s: %s (attempt %d/%d)", what, e, i, attempts)
        if i < attempts:
            await asyncio.sleep(2 * i)
    return None


async def login(mc: MeshCore, contact: dict, rpt: NodeCfg, cfg: Config) -> Optional[dict]:
    """Returns the LOGIN_SUCCESS payload (is_admin, server_timestamp, ...), or None."""
    async def _do():
        ev = await mc.commands.send_login_sync(contact, rpt.password, timeout=cfg.timeout)
        if ev is None or ev.type != EventType.LOGIN_SUCCESS:
            return None
        return ev
    ev = await retry(f"{rpt.name} login", cfg.retries, _do)
    if ev is None:
        return None
    log.info("%s: logged in (admin=%s)", rpt.name, ev.payload.get("is_admin"))
    return ev.payload or {}


async def repeater_cli(mc: MeshCore, rpt: NodeCfg, cfg: Config, cmds: list[str],
                       progress=None, give_up_after: int = 0) -> list[Optional[str]]:
    """Log in and run CLI commands on one repeater; each reply, or None if it never came.
    progress(i, command, reply) is called after each one (for the web UI's progress bar).
    give_up_after=N (> 0): stop once N commands in a row got no reply (after their retries)
    and return the replies so far, a list shorter than cmds; the rest are never sent."""
    await mc.ensure_contacts(follow=True)
    contact = find_contact(mc, rpt)
    if contact is None:
        raise RuntimeError(f"{rpt.name} is not in the companion's contact list")
    if await login(mc, contact, rpt, cfg) is None:
        raise RuntimeError(f"could not log in to {rpt.name}")
    cli = CliSession(mc, contact, cfg.timeout)
    await cli.start()
    out: list[Optional[str]] = []
    missed = 0                      # commands in a row with no reply
    for i, cmd in enumerate(cmds):
        ts_cmd = cli.next_ts()
        reply = await retry(f"{rpt.name} {cmd}", cfg.retries,
                            lambda cmd=cmd, ts_cmd=ts_cmd: cli.send(cmd, ts_cmd))
        out.append(reply)
        if progress is not None:
            progress(i, cmd, reply)
        missed = missed + 1 if reply is None else 0
        if give_up_after > 0 and missed >= give_up_after and i + 1 < len(cmds):
            log.warning("%s: %d commands in a row got no reply; not sending the other %d",
                        rpt.name, missed, len(cmds) - i - 1)
            break
    return out


def cli_value(reply: Optional[str]) -> Optional[str]:
    """'> off' -> 'off'."""
    return reply.strip().lstrip(">").strip() if reply else None


REQ_TYPE_GET_OWNER_INFO = 0x07   # repeater firmware; not in meshcore's BinaryReqType yet


async def req_owner_info(mc: MeshCore, contact: dict, timeout: float) -> Optional[dict]:
    """Firmware version, node name and owner info ("ver\\nname\\nowner"). Guests may ask."""
    res = await mc.commands.send(b"\x32" + bytes.fromhex(contact["public_key"]) + bytes([REQ_TYPE_GET_OWNER_INFO]),
                                 [EventType.MSG_SENT, EventType.ERROR])
    if res is None or res.type == EventType.ERROR:
        return None
    wait = timeout or res.payload["suggested_timeout"] / 800
    ev = await mc.dispatcher.wait_for_event(EventType.BINARY_RESPONSE,
                                            attribute_filters={"tag": res.payload["expected_ack"].hex()},
                                            timeout=wait)
    if ev is None:
        return None
    text = bytes.fromhex(ev.payload["data"]).decode("utf-8", "replace").strip("\x00")
    firmware, _, rest = text.partition("\n")
    _, _, owner = rest.partition("\n")
    return {"firmware": firmware.strip(), "owner": owner.strip()} if firmware.strip() else None


class CliSession:
    """Remote CLI commands to a logged-in repeater. The repeater drops a command whose
    timestamp isn't newer than the last one it saw from us (including the login, which
    the companion stamps with its own clock), and replays its cached reply when the same
    timestamp is resent, so each command gets a fresh, increasing timestamp and retries
    reuse it."""

    def __init__(self, mc: MeshCore, contact: dict, timeout: float):
        self.mc, self.contact, self.timeout = mc, contact, timeout
        self.last_ts = 0

    async def start(self) -> None:
        dev = 0
        try:
            ev = await self.mc.commands.get_time()
            if ev is not None and ev.type != EventType.ERROR:
                dev = int(ev.payload.get("time", 0))
        except Exception as e:  # noqa: BLE001
            log.debug("companion clock read failed: %s", e)
        self.last_ts = max(int(time.time()), dev)

    def next_ts(self) -> int:
        self.last_ts = max(int(time.time()), self.last_ts + 1)
        return self.last_ts

    async def send(self, cmd: str, ts: int) -> Optional[str]:
        res = await self.mc.commands.send_cmd(self.contact, cmd, timestamp=ts)
        if res is None or res.type == EventType.ERROR:
            return None
        deadline = time.monotonic() + (self.timeout or res.payload["suggested_timeout"] / 800)
        prefix = self.contact["public_key"][:12]
        # The reply is queued on the companion like any message; fetch until it turns up.
        while time.monotonic() < deadline:
            while True:
                ev = await self.mc.commands.get_msg()
                if ev is None or ev.type in (EventType.NO_MORE_MSGS, EventType.ERROR):
                    break
                p = ev.payload
                if ev.type == EventType.CONTACT_MSG_RECV and p.get("pubkey_prefix") == prefix and p.get("txt_type") == 1:
                    return p.get("text", "")
                log.info("discarded a %s message from %s while waiting for a CLI reply",
                         ev.type.value, p.get("pubkey_prefix") or p.get("channel_idx", "?"))
            await asyncio.sleep(1)
        return None


# On-device telemetry history (keymind/Cascade repeater firmware): `get telemetry.temp N` and
# `get telemetry.volt N` return one day (48 half-hour samples) per page as Base64. Page 1 is
# the newest; there are 7. The history lives in RAM, so a reboot clears it.
HISTORY_TEMPERATURE, HISTORY_VOLTAGE = 0x11, 0x12
HISTORY_PAGES = 7
HISTORY_COMMANDS = {"temperature_c": "get telemetry.temp", "battery_v": "get telemetry.volt"}


def decode_history_page(reply: str) -> tuple[str, list[tuple[int, float]]]:
    """Decode one history page into (field, [(epoch, value), ...]).
    Missing and out-of-range samples are dropped. Raises ValueError if it isn't a page."""
    text = reply.strip()
    if not text.startswith(">"):
        raise ValueError(text[:80] or "empty reply")
    raw = base64.b64decode(text[1:].strip(), validate=True)
    if len(raw) < 7:
        raise ValueError("page too short")
    kind, start, step, count = raw[0], int.from_bytes(raw[1:5], "little"), raw[5] * 60, raw[6]
    body = raw[7:]
    out: list[tuple[int, float]] = []
    if kind == HISTORY_VOLTAGE:
        if len(body) < count:
            raise ValueError("voltage page truncated")
        # 0 = none, 1 = below 1.88 V, 2..254 = 1.88..4.40 V in 10 mV steps, 255 = above 4.40 V
        for i, code in enumerate(body[:count]):
            if 2 <= code <= 254:
                out.append((start + i * step, round((1880 + (code - 2) * 10) / 1000, 2)))
        return "battery_v", out
    if kind == HISTORY_TEMPERATURE:
        # 2-bit status per sample (1 = value), then 7-bit values (0 = -50 C), both MSB first.
        status_len, data_len = (count * 2 + 7) // 8, (count * 7 + 7) // 8
        if len(body) < status_len + data_len:
            raise ValueError("temperature page truncated")
        status = int.from_bytes(body[:status_len], "big")
        values = int.from_bytes(body[status_len:status_len + data_len], "big")
        for i in range(count):
            if (status >> (status_len * 8 - 2 * (i + 1))) & 0x3 == 1:
                out.append((start + i * step, float(((values >> (data_len * 8 - 7 * (i + 1))) & 0x7F) - 50)))
        return "temperature_c", out
    raise ValueError(f"unknown page type 0x{kind:02x}")


def history_pages_needed(state: "RepeaterState", interval: int, now: float) -> int:
    """How many days of history cover the gap since the last data we wrote (0 = no gap)."""
    if not state.history_through:
        return 1
    gap = now - state.history_through
    if gap < max(3600, 1.5 * interval):   # samples are half-hourly; smaller gaps aren't worth the airtime
        return 0
    return min(HISTORY_PAGES, math.ceil(gap / 86400))


async def fetch_history(cli: CliSession, rpt: NodeCfg, key: str, pages: int, cfg: Config,
                        now: float) -> Optional[list[Point]]:
    """Fetch and decode `pages` days of battery and temperature history. None on failure."""
    pts: list[Point] = []
    for fld, cmd in HISTORY_COMMANDS.items():
        for page in range(1, pages + 1):
            ts = cli.next_ts()
            reply = await retry(f"{rpt.name} {cmd} {page}", cfg.retries, lambda: cli.send(f"{cmd} {page}", ts))
            if reply is None:
                return None
            if "history is empty" in reply:
                break
            try:
                got, samples = decode_history_page(reply)
            except ValueError as e:
                log.warning("%s: %s %d: unexpected reply: %s", rpt.name, cmd, page, e)
                return None
            if got != fld:
                log.warning("%s: %s %d: got %s page", rpt.name, cmd, page, got)
                return None
            for t, v in samples:
                if SANE_EPOCH <= t <= now + 1800:
                    pts.append(Point("meshcore_repeater_history").tag("repeater", rpt.name)
                               .tag("pubkey", key[:12]).field(fld, v).time(t, WritePrecision.S))
    return pts


# --------------------------------------------------------------------------
# Conversion to InfluxDB points
# --------------------------------------------------------------------------

def status_point(rpt: NodeCfg, key: str, st: dict, ts: int) -> Optional[Point]:
    p = Point("meshcore_repeater_status").tag("repeater", rpt.name).tag("pubkey", key[:12])
    n = 0
    for src, dst in STATUS_FIELDS.items():
        if src in st and st[src] is not None:
            v = float(st[src]) if src in FLOAT_STATUS_FIELDS else int(st[src])
            p = p.field(dst, v)
            n += 1
    if "bat" in st:
        p = p.field("battery_v", st["bat"] / 1000.0)
    return p.time(ts, WritePrecision.S) if n else None


def telemetry_points(rpt: NodeCfg, key: str, lpp: list[dict], ts: int,
                     measurement: str = "meshcore_repeater_telemetry", tag: str = "repeater") -> list[Point]:
    """One point per LPP entry: tags channel + sensor type, value(s) as float fields."""
    pts = []
    for item in lpp or []:
        p = (Point(measurement)
             .tag(tag, rpt.name).tag("pubkey", key[:12])
             .tag("channel", str(item.get("channel")))
             .tag("sensor", str(item.get("type"))))
        val = item.get("value")
        if isinstance(val, dict):
            for k, v in val.items():
                p = p.field(k, float(v))
        elif isinstance(val, (list, tuple)):
            for i, v in enumerate(val):
                p = p.field(f"value_{i}", float(v))
        elif val is not None:
            p = p.field("value", float(val))
        else:
            continue
        pts.append(p.time(ts, WritePrecision.S))
    return pts


def neighbour_points(rpt: NodeCfg, key: str, nb: dict, mc: MeshCore, ts: int) -> list[Point]:
    pts = [Point("meshcore_repeater_neighbours")
           .tag("repeater", rpt.name).tag("pubkey", key[:12])
           .field("count", int(nb.get("neighbours_count", 0)))
           .time(ts, WritePrecision.S)]
    for n in nb.get("neighbours", []):
        known = mc.get_contact_by_key_prefix(n["pubkey"])
        name = known.get("adv_name", "") if known else ""
        pts.append(Point("meshcore_repeater_neighbour")
                   .tag("repeater", rpt.name).tag("pubkey", key[:12])
                   .tag("neighbour", n["pubkey"])
                   .tag("neighbour_name", name or n["pubkey"])
                   .field("snr_db", float(n["snr"]))
                   .field("secs_ago", int(n["secs_ago"]))
                   .field("last_heard", int(ts - n["secs_ago"]))
                   .time(ts, WritePrecision.S))
    return pts


# --------------------------------------------------------------------------
# Polling
# --------------------------------------------------------------------------

def battery_from_telemetry(lpp: Optional[list[dict]]) -> Optional[int]:
    """Fallback battery reading: LPP voltage on the 'self' channel (1)."""
    for item in lpp or []:
        if item.get("type") == "voltage" and item.get("channel") == 1:
            try:
                return int(round(float(item["value"]) * 1000))
            except (TypeError, ValueError):
                return None
    return None



async def poll_repeater(mc: MeshCore, rpt: NodeCfg, cfg: Config, state: RepeaterState) -> list[Point]:
    t0 = time.monotonic()
    ts = int(time.time())
    state.last_poll = time.time()
    pts: list[Point] = []
    low = bool(state.low_power) and rpt.battery.enabled
    wanted = {k: getattr(rpt, k) and not (low and k in rpt.battery.skip) for k in REQUEST_KINDS}
    ok = {k: False for k in wanted}
    battery_mv: Optional[int] = None

    await mc.ensure_contacts(follow=True)
    contact = find_contact(mc, rpt)
    if contact is None:
        msg = "not in companion's contact list (wait for its advert, or add it)"
        log.error("%s: %s", rpt.name, msg)
        state.last_result = {"ts": ts, "success": False, "error": msg}
        return [Point("meshcore_poll").tag("repeater", rpt.name).field("success", 0)
                .field("error", "contact not found").time(ts, WritePrecision.S)]
    key = contact["public_key"]

    session = await login(mc, contact, rpt, cfg)
    logged_in = session is not None
    rebooted = False
    history: Optional[str] = None      # backfill outcome for the UI: None = not attempted
    if logged_in:
        # Status first: it carries the battery reading.
        if wanted["status"]:
            st = await retry(f"{rpt.name} status", cfg.retries,
                             lambda: mc.commands.req_status_sync(contact, timeout=cfg.timeout))
            if st and (p := status_point(rpt, key, st, ts)):
                pts.append(p)
                ok["status"] = True
                battery_mv = st.get("bat")
                if (up := st.get("uptime")) is not None:
                    rebooted = state.uptime_s is not None and up < state.uptime_s
                    state.uptime_s = int(up)

        if wanted["telemetry"]:
            lpp = await retry(f"{rpt.name} telemetry", cfg.retries,
                              lambda: mc.commands.req_telemetry_sync(contact, timeout=cfg.timeout))
            if lpp is not None:
                pts += telemetry_points(rpt, key, lpp, ts)
                ok["telemetry"] = True
                if not battery_mv:
                    battery_mv = battery_from_telemetry(lpp)

        if wanted["neighbours"]:
            nb = await retry(f"{rpt.name} neighbours", cfg.retries,
                             lambda: mc.commands.fetch_all_neighbours(contact, timeout=cfg.timeout))
            if nb is not None:
                pts += neighbour_points(rpt, key, nb, mc, ts)
                ok["neighbours"] = True

        # Firmware version: daily, and after a reboot (which is how an upgrade shows up).
        fw_changed = False
        if not state.firmware or rebooted or time.time() - state.firmware_checked > 86400:
            info = await retry(f"{rpt.name} owner info", cfg.retries,
                               lambda: req_owner_info(mc, contact, cfg.timeout))
            state.firmware_checked = time.time()   # also on failure: old firmware may never answer
            if info:
                changed = bool(state.firmware) and info["firmware"] != state.firmware
                if changed:
                    log.warning("%s: firmware changed %s -> %s", rpt.name, state.firmware, info["firmware"])
                fw_changed = changed
                state.firmware = info["firmware"]
                pts.append(Point("meshcore_repeater_info")
                           .tag("repeater", rpt.name).tag("pubkey", key[:12])
                           .field("firmware", info["firmware"]).field("owner", info["owner"])
                           .field("changed", int(changed))
                           .time(ts, WritePrecision.S))

        # Running image for update checks (LoRa OTA firmware, admin only): daily, and after a
        # reboot or firmware change. `ota config` first: newer builds only probe their OTA
        # storage on an OTA command other than status/self, and `ota self` reports it.
        # ota["firmware"] is the version the image was read from: until a reply for the
        # current version arrives, every poll asks again (the poll right after an update's
        # reboot often gets no reply, and the old image would otherwise stay for a day).
        stale = bool(state.ota and state.firmware and state.ota.get("firmware") != state.firmware)
        if (cfg.updates.enabled and session.get("is_admin")
                and (not state.ota or rebooted or fw_changed or stale
                     or time.time() - state.ota_checked > 86400)):
            cli = CliSession(mc, contact, cfg.timeout)
            await cli.start()
            ota: dict = {}
            for cmd, parse in (("ota config", upd.parse_ota_config), ("ota self", upd.parse_ota_self),
                               ("ota status", upd.parse_ota_status)):
                ts_cmd = cli.next_ts()
                reply = await retry(f"{rpt.name} {cmd}", cfg.retries, lambda: cli.send(cmd, ts_cmd))
                if reply is not None:
                    ota.update(parse(reply))
            if ota.get("base_hash"):
                ota["checked"] = time.time()
                ota["firmware"] = state.firmware
                if state.ota.get("base_hash") not in (None, ota["base_hash"]):
                    log.warning("%s: running image changed %s -> %s", rpt.name,
                                state.ota["base_hash"], ota["base_hash"])
                state.ota = ota
                state.ota_checked = time.time()
                log.info("%s: OTA image %s (%s B), %s, bootloader: %s, hops=%s", rpt.name,
                         ota["base_hash"], ota.get("body"), ota.get("store") or ota.get("storage_unsafe"),
                         ota.get("bootloader"), ota.get("hops"))
            elif state.ota and state.ota.get("firmware") != state.firmware:
                log.warning("%s: no `ota self` reply since the firmware changed; asking again next poll",
                            rpt.name)
            else:
                log.warning("%s: no usable `ota self` reply (firmware without LoRa OTA?)", rpt.name)
                state.ota_checked = time.time()   # don't retry every poll

        # Fill the gap since the last good poll from the repeater's own half-hourly history.
        live = ok["status"] or ok["telemetry"]
        if live and rpt.history and (pages := history_pages_needed(state, state.interval(rpt), ts)):
            clock = session.get("server_timestamp")
            if not session.get("is_admin"):
                history = "needs the admin password"
            elif clock and abs(clock - ts) > 3600:
                history = f"repeater clock is off by {int(clock - ts)}s"
            else:
                cli = CliSession(mc, contact, cfg.timeout)
                await cli.start()
                got = await fetch_history(cli, rpt, key, pages, cfg, ts)
                if got is None:
                    history = "failed (firmware without telemetry history?)"
                else:
                    pts += got
                    history = f"backfilled {len(got)} samples from {pages} day(s)"
                    state.history_through = ts
            log.info("%s: history %s", rpt.name, history)
        if live and history is None:   # no gap to fill (or backfill is off)
            state.history_through = ts

        try:
            await mc.commands.send_logout(contact)
        except Exception:  # noqa: BLE001 - best effort
            pass

    state.update_battery(rpt, battery_mv)
    success = logged_in and all(ok[k] for k in ok if wanted[k])
    duration = round(time.monotonic() - t0, 2)
    if success:
        state.last_success = time.time()
    missing = [k for k in ok if wanted[k] and not ok[k]]
    state.last_result = {
        "ts": ts, "success": success, "logged_in": logged_in, "ok": ok, "wanted": wanted,
        "battery_mv": battery_mv, "duration_s": duration, "path_len": contact.get("out_path_len", -1),
        "pubkey": key[:12], "firmware": state.firmware, "history": history,
        "error": "" if success else ("login failed (wrong password or no response)" if not logged_in
                                     else "no response for: " + ", ".join(missing)),
    }

    # Poll health + power-management state: for alerting and dashboards.
    p = (Point("meshcore_poll")
         .tag("repeater", rpt.name).tag("pubkey", key[:12])
         .field("success", int(success))
         .field("login_ok", int(logged_in))
         .field("status_ok", int(ok["status"]))
         .field("telemetry_ok", int(ok["telemetry"]))
         .field("neighbours_ok", int(ok["neighbours"]))
         .field("path_len", int(contact.get("out_path_len", -1)))
         .field("duration_s", float(duration))
         .field("low_power_mode", int(bool(state.low_power)))
         .field("interval_s", int(state.interval(rpt))))
    if history is not None:
        p = p.field("history_ok", int(history.startswith("backfilled")))
    if rpt.battery.enabled:
        p = (p.field("low_battery_v", rpt.battery.low_mv / 1000.0)
              .field("recover_battery_v", rpt.battery.recover_mv / 1000.0))
    pts.append(p.time(ts, WritePrecision.S))
    log.info("%s: polled in %.1fs, battery=%s mV, mode=%s, next in %ds %s", rpt.name, duration,
             battery_mv, "low-power" if state.low_power else "normal", state.interval(rpt), ok)
    return pts


async def req_telemetry(mc: MeshCore, contact: dict, want: int, timeout: float) -> Optional[list]:
    """Telemetry request asking only for the permission categories in `want`.
    The first request byte is an inverse mask the node applies to what it allows."""
    res = await mc.commands.send_binary_req(contact, BinaryReqType.TELEMETRY,
                                            data=bytes([~want & 0xFF, 0, 0]), timeout=timeout)
    if res is None or res.type == EventType.ERROR:
        return None
    wait = timeout or res.payload["suggested_timeout"] / 800
    ev = await mc.dispatcher.wait_for_event(EventType.TELEMETRY_RESPONSE,
                                            attribute_filters={"tag": res.payload["expected_ack"].hex()},
                                            timeout=wait)
    return ev.payload["lpp"] if ev else None


async def poll_companion(mc: MeshCore, node: NodeCfg, cfg: Config, state: RepeaterState) -> list[Point]:
    """Remote companion: telemetry only, no login. Only answers if its owner allows
    telemetry (for everyone, or for contacts they've flagged) and it knows us."""
    t0 = time.monotonic()
    ts = int(time.time())
    state.last_poll = time.time()

    await mc.ensure_contacts(follow=True)
    contact = find_contact(mc, node)
    if contact is None:
        msg = "not in companion's contact list (wait for its advert, or add it)"
        log.error("%s: %s", node.name, msg)
        state.last_result = {"ts": ts, "success": False, "error": msg}
        return [Point("meshcore_companion_poll").tag("companion", node.name).field("success", 0)
                .time(ts, WritePrecision.S)]
    key = contact["public_key"]

    want = TELEM_PERM_BASE | TELEM_PERM_ENVIRONMENT | (TELEM_PERM_LOCATION if node.location else 0)
    lpp = await retry(f"{node.name} telemetry", cfg.retries,
                      lambda: req_telemetry(mc, contact, want, cfg.timeout))
    pts: list[Point] = []
    battery_mv = None
    if lpp is not None:
        pts += telemetry_points(node, key, lpp, ts, "meshcore_companion_telemetry", "companion")
        if p := gps_location_point(node, contact, lpp, ts):
            pts.append(p)
        battery_mv = battery_from_telemetry(lpp)
    state.update_battery(node, battery_mv)
    success = lpp is not None
    duration = round(time.monotonic() - t0, 2)
    if success:
        state.last_success = time.time()
    state.last_result = {
        "ts": ts, "success": success, "battery_mv": battery_mv, "duration_s": duration,
        "path_len": contact.get("out_path_len", -1), "pubkey": key[:12],
        "error": "" if success else
                 "no telemetry reply (owner may not share telemetry, may not have us as a contact, or is out of range)",
    }
    pts.append(Point("meshcore_companion_poll")
               .tag("companion", node.name).tag("pubkey", key[:12])
               .field("success", int(success))
               .field("path_len", int(contact.get("out_path_len", -1)))
               .field("duration_s", float(duration))
               .field("low_power_mode", int(bool(state.low_power)))
               .field("interval_s", int(state.interval(node)))
               .time(ts, WritePrecision.S))
    log.info("%s: companion telemetry %s in %.1fs, battery=%s mV, next in %ds", node.name,
             "ok" if success else "FAILED", duration, battery_mv, state.interval(node))
    return pts


async def poll_node(mc: MeshCore, node: NodeCfg, cfg: Config, state: RepeaterState) -> list[Point]:
    if node.kind == "companion":
        return await poll_companion(mc, node, cfg, state)
    return await poll_repeater(mc, node, cfg, state)


# Local companion stats (CMD_GET_STATS): response key -> InfluxDB field
LOCAL_STATS_FIELDS = {
    "battery_mv": "battery_mv", "uptime_secs": "uptime_s", "errors": "err_flags", "queue_len": "tx_queue_len",
    "noise_floor": "noise_floor_dbm", "last_rssi": "last_rssi_dbm", "last_snr": "last_snr_db",
    "tx_air_secs": "tx_airtime_s", "rx_air_secs": "rx_airtime_s",
    "recv": "packets_recv", "sent": "packets_sent", "flood_tx": "sent_flood", "direct_tx": "sent_direct",
    "flood_rx": "recv_flood", "direct_rx": "recv_direct", "recv_errors": "recv_errors",
}
CONTACT_TYPES = {1: "chat", 2: "repeater", 3: "room", 4: "sensor"}


async def collect_local(mc: MeshCore) -> tuple[dict, Optional[list], list[str]]:
    """Stats from the attached companion over USB/TCP/BLE: no mesh airtime.
    Returns (stats, self-telemetry LPP, unsupported request names)."""
    stats: dict = {}
    unsupported: list[str] = []
    for name, fn in (("core", mc.commands.get_stats_core), ("radio", mc.commands.get_stats_radio),
                     ("packets", mc.commands.get_stats_packets)):
        try:
            ev = await fn()
        except Exception as e:  # noqa: BLE001 - older firmware may just not answer
            log.debug("local stats %s failed: %s", name, e)
            ev = None
        if ev is None or ev.type == EventType.ERROR:
            unsupported.append(name)
        else:
            stats.update({k: v for k, v in ev.payload.items() if v is not None})
    lpp = None
    try:
        ev = await mc.commands.get_self_telemetry()
        if ev is not None and ev.type != EventType.ERROR:
            lpp = ev.payload.get("lpp")
    except Exception as e:  # noqa: BLE001
        log.debug("self telemetry failed: %s", e)
    if lpp is None:
        unsupported.append("telemetry")
    # What the companion hears: contact counts by type, and how many advertised in the last hour.
    now = time.time()
    contacts = list((mc.contacts or {}).values())
    stats["contacts"] = len(contacts)
    for t, label in CONTACT_TYPES.items():
        stats[f"contacts_{label}"] = sum(1 for c in contacts if c.get("type") == t)
    stats["heard_1h"] = sum(1 for c in contacts if now - c.get("last_advert", 0) < 3600)
    if "battery_mv" not in stats and (mv := battery_from_telemetry(lpp)):
        stats["battery_mv"] = mv
    return stats, lpp, unsupported


def local_points(name: str, key: str, stats: dict, lpp: Optional[list], ts: int) -> list[Point]:
    p = Point("meshcore_local_stats").tag("companion", name).tag("pubkey", key[:12])
    for src, dst in LOCAL_STATS_FIELDS.items():
        if src in stats:
            v = stats[src]
            p = p.field(dst, float(v) if src == "last_snr" else int(v))
    if "battery_mv" in stats:
        p = p.field("battery_v", stats["battery_mv"] / 1000.0)
    for k in ("contacts", "heard_1h", *(f"contacts_{t}" for t in CONTACT_TYPES.values())):
        p = p.field(k, int(stats[k]))
    pts = [p.time(ts, WritePrecision.S)]
    pts += telemetry_points(NodeCfg(name=name), key, lpp or [], ts, "meshcore_local_telemetry", "companion")
    return pts


# A node's position can come from its adverts or from GPS telemetry. Each is written to
# meshcore_node_location with the time the position was *observed*, so the newest point
# per node is the most current position whichever source it came from.
SANE_EPOCH = 1672531200   # 2023-01-01: advert timestamps before this are a node's unset clock


def location_point(name: str, contact: dict, lat: float, lon: float, observed: float,
                   source: str, polled: bool) -> Point:
    key = contact.get("public_key", "")
    return (Point("meshcore_node_location")
            .tag("name", name).tag("pubkey", key[:12])
            .tag("type", CONTACT_TYPES.get(contact.get("type"), "other"))
            .tag("source", source)
            .field("lat", float(lat)).field("lon", float(lon))
            .field("hops", int(contact.get("out_path_len", -1)))
            .field("last_advert", int(contact.get("last_advert", 0)))
            .field("seen", int(observed))
            .field("from_gps", int(source == "gps"))
            .field("polled", int(polled))
            .time(int(observed), WritePrecision.S))


def gps_location_point(node: NodeCfg, contact: dict, lpp: Optional[list], ts: int) -> Optional[Point]:
    """Position from a companion's shared GPS telemetry, if it sent one."""
    for item in lpp or []:
        v = item.get("value")
        if item.get("type") == "gps" and isinstance(v, dict):
            lat, lon = v.get("latitude"), v.get("longitude")
            if lat and lon:
                return location_point(node.name, contact, lat, lon, ts, "gps", True)
    return None


def advert_location_points(mc: MeshCore, nodes: list[NodeCfg], seen: dict, now: float) -> list[Point]:
    """Positions from adverts in the companion's contact list (public broadcasts), plus
    the companion's own advertised position. `seen` maps pubkey -> (last_advert, observed)
    and is updated in place: a changed advert timestamp means a new advert just arrived."""
    polled = {}
    for n in nodes:
        c = find_contact(mc, n)
        if c:
            polled[c["public_key"]] = n.name
    pts = []
    for c in (mc.contacts or {}).values():
        lat, lon = c.get("adv_lat", 0), c.get("adv_lon", 0)
        if not lat and not lon:
            continue
        key, adv = c.get("public_key", ""), int(c.get("last_advert", 0))
        prev = seen.get(key)
        if prev and prev[0] == adv:
            observed = prev[1]                 # same advert as last scan
        elif prev is None and SANE_EPOCH < adv <= now + 60:
            observed = adv                     # first scan: trust a plausible advert clock
        else:
            observed = now                     # new advert since last scan, or bogus clock
        seen[key] = (adv, observed)
        name = polled.get(key) or c.get("adv_name") or key[:12]
        pts.append(location_point(name, c, lat, lon, observed, "advert", key in polled))
    info = mc.self_info or {}
    if info.get("adv_lat") or info.get("adv_lon"):
        me = {"public_key": info.get("public_key", ""), "out_path_len": 0, "last_advert": int(now)}
        p = location_point(info.get("name") or "companion", me, info["adv_lat"], info["adv_lon"],
                           now, "advert", False)
        pts.append(p.tag("type", "self"))
    return pts


def _influx_client(ic: dict) -> InfluxDBClientAsync:
    return InfluxDBClientAsync(url=ic["url"], token=ic.get("token", ""), org=ic.get("org") or "-",
                               timeout=10_000)


async def influx_test(ic: dict) -> dict:
    """Check reachability and write access by writing one marker point."""
    if not (ic.get("url") and ic.get("bucket")):
        return {"ok": False, "error": "URL and bucket are required"}
    try:
        async with _influx_client(ic) as client:
            if not await client.ping():
                return {"ok": False, "error": f"no response from {ic['url']}"}
            try:
                version = await client.version()
            except Exception:  # noqa: BLE001 - 1.x may not report it
                version = "unknown"
            await client.write_api().write(
                bucket=ic["bucket"],
                record=Point("meshcore_collector").field("test_write", 1).time(int(time.time()), WritePrecision.S))
        return {"ok": True, "version": version}
    except Exception as e:  # noqa: BLE001 - report anything to the UI
        return {"ok": False, "error": str(e).strip().splitlines()[0][:300]}


# --------------------------------------------------------------------------
# Web UI password (scrypt, stdlib only)
# --------------------------------------------------------------------------

def hash_password(pw: str) -> str:
    import hashlib
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt$16384$8$1${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    import hashlib
    import hmac
    try:
        _, n, r, p, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p))
        return hmac.compare_digest(calc.hex(), h)
    except (ValueError, TypeError):
        return False


class LogBuffer(logging.Handler):
    """Keeps recent log lines for the web UI."""

    def __init__(self, size: int = 500):
        super().__init__()
        self.lines: collections.deque = collections.deque(maxlen=size)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append({"ts": record.created, "level": record.levelname, "msg": record.getMessage()})
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# Collector: owns config, radio connection and schedule; the web UI drives it
# --------------------------------------------------------------------------

class Collector:
    RECONNECT_DELAY = 60

    def __init__(self, cfg_path: str, dry_run: bool = False):
        self.cfg_path = cfg_path
        self.dry_run = dry_run
        self.raw = read_raw(cfg_path)
        self.cfg = Config.from_raw(self.raw)
        self.states = load_state(self.cfg.state_file)
        for r in self.cfg.nodes:
            self.states.setdefault(r.name, RepeaterState())
        self.mc: Optional[MeshCore] = None
        self.companion = {"connected": False, "name": None, "error": None, "since": None, "lent": False}
        self.influx_status: dict = {"ok": None, "error": None, "last_write": None, "points": 0}
        self.ota_radio: dict = {"ok": None, "ts": None, "error": None}   # OTA radio reachability, for the web UI
        self.local: dict = {"ts": None, "stats": {}, "unsupported": [], "error": None}
        self._local_last = 0.0
        self._location_last = 0.0
        self._advert_seen: dict = {}       # pubkey -> (last_advert, observed time)
        self.advert: dict = {"ts": None, "flood": None, "ok": None, "error": None, "auto": False, "pending": None}
        self._advert_file = os.path.join(os.path.dirname(self.cfg.state_file) or ".", "advert.json")
        self._advert_last_auto = self._load_advert_time()
        self.updates = upd.Updates(self.cfg.updates)
        # Each node's Updates… list, worked out in the background (update_options.py).
        self.update_options = uopt.UpdateOptions(self._work_out_update_options)
        self.work_out_update_options = True          # off for --once: nothing would wait for it
        self._update_check_requested = False
        self.update_checking = False         # a release check is running (for the web UI)
        self.rollout = ro.Rollout(self.cfg.rollout, self._rollout_done)
        # A multi-step LoRa update (updates.lora_path): node, steps [{tag, version}], the
        # current step's index and the install options; the next step starts when one succeeds.
        self.chain: Optional[dict] = None
        self._auto_task: Optional[asyncio.Task] = None   # an automatic start (may wait on a relay check)
        # CLI work for the web UI, run by the main loop between polls:
        # (node, commands, future, progress callback or None)
        self._cli_jobs: list[tuple[str, list[str], asyncio.Future, object, int]] = []   # name, cmds, fut, progress, give_up_after
        # Relays whose forwarding was switched on for an update: node -> {"repeat": saved value, ...}.
        # Kept on disk until the old value is read back, so a restart still restores it.
        self._fwd_file = os.path.join(os.path.dirname(self.cfg.state_file) or ".", "forwarding-restore.json")
        self.forwarding_restore: dict = self._load_json(self._fwd_file)
        # OTA checks per radio name (radios.py), kept across restarts; checks queued by name
        # (True: also connect to read its identity).
        self._radio_file = os.path.join(os.path.dirname(self.cfg.state_file) or ".", "radios.json")
        self.radio_checks: dict = self._load_json(self._radio_file)
        self._radio_queue: dict[str, bool] = {}
        self._radio_event = asyncio.Event()
        self._radio_lock = asyncio.Lock()
        # A repeater's own settings as last read (nodeconfig.py), and the progress of a read
        # started from the web UI.
        self._nodecfg_file = os.path.join(os.path.dirname(self.cfg.state_file) or ".", "node-config.json")
        self.node_config: dict = self._load_json(self._nodecfg_file)
        self.config_jobs: dict[str, dict] = {}
        # asyncio keeps only a weak reference to a task, and a settings read runs for minutes.
        self._config_tasks: dict[str, asyncio.Task] = {}
        # One radio for polling and updates: lent to the updater while an update runs.
        self.radio_lent = False
        self._lend_req: Optional[asyncio.Future] = None
        self.polling: Optional[str] = None
        self.force: set[str] = set()
        self.wake = asyncio.Event()
        self._update_check_event = asyncio.Event()   # wakes update_check_loop
        self.stopping = False
        self._reconnect = False
        self._next_connect = 0.0
        self._mtime = self._config_mtime()

    # ---- config changes (from the web UI) ----
    async def update_config(self, raw: dict, renamed: Optional[dict] = None) -> None:
        """Validate, persist and apply a new raw config. Raises ValueError if invalid.
        A node that is being updated (the target or relay of a running update, or a
        multi-step update between steps) keeps its name until the update has finished:
        the update's result is recorded under it."""
        if self._config_mtime() != self._mtime:
            # raw was built on the settings from before a hand edit: saving it would undo the edit
            self.reload_if_changed()
            raise ConfigChanged("the config file was changed on the server meanwhile; "
                                "reload the page and make your change again")
        cfg = Config.from_raw(raw)
        busy = set(self.rollout.busy_nodes) | ({self.chain["node"]} if self.chain else set())
        kept = {r.name for r in cfg.nodes} - set((renamed or {}).values())
        if stuck := sorted(n for n in busy if n not in kept or n in (renamed or {})):
            raise ValueError(f"{', '.join(stuck)} is being updated; rename or delete it when the update has finished")
        write_raw(self.cfg_path, raw)
        self._mtime = self._config_mtime()
        self._apply(raw, cfg, renamed)

    def reload_if_changed(self) -> None:
        """Pick up edits to the config file made outside the web UI (e.g. --set-password)."""
        m = self._config_mtime()
        if m is None or m == self._mtime:
            return
        self._mtime = m
        try:
            raw = read_raw(self.cfg_path)
            cfg = Config.from_raw(raw)
        except Exception as e:  # noqa: BLE001 - keep running on the old config
            log.error("config file changed but is invalid, keeping current settings: %s", e)
            return
        log.info("config file changed on disk; reloaded")
        self._apply(raw, cfg)

    def _config_mtime(self) -> Optional[int]:
        try:
            return os.stat(self.cfg_path).st_mtime_ns
        except OSError:
            return None

    def _apply(self, raw: dict, cfg: Config, renamed: Optional[dict] = None) -> None:
        old = self.cfg
        self.raw, self.cfg = raw, cfg
        fwd_moved = False
        for old_name, new_name in (renamed or {}).items():
            if old_name in self.states:
                self.states[new_name] = self.states.pop(old_name)
            if old_name in self.node_config:
                self.node_config[new_name] = self.node_config.pop(old_name)
            if old_name in self.forwarding_restore:      # still to be set back, under its new name
                self.forwarding_restore[new_name] = self.forwarding_restore.pop(old_name)
                fwd_moved = True
            if old_name in self.force:
                self.force.discard(old_name)
                self.force.add(new_name)
        if fwd_moved:
            self._save_forwarding_restore()
        names = {r.name for r in cfg.nodes}
        self.force &= names
        for n in list(self.states):
            if n not in names:
                del self.states[n]
        for n in list(self.node_config):
            if n not in names:
                del self.node_config[n]
        for n in names:
            self.states.setdefault(n, RepeaterState())
        self._save_node_config()
        if cfg.connection != old.connection:
            self._reconnect = True
            self._next_connect = 0.0
        before = {r.name: r.signature() for r in old.radios.radios}
        changed = [r.name for r in cfg.radios.radios if before.get(r.name) != r.signature()]
        if changed:
            self.request_radio_check(*changed, identify=True)
        if cfg.updates != old.updates:
            self.updates = upd.Updates(cfg.updates)
            self._update_check_requested = cfg.updates.enabled
            self._update_check_event.set()
        self.rollout.cfg = cfg.rollout      # a running rollout keeps the arguments it started with
        self._save_state()
        log.info("configuration updated")
        self.wake.set()

    def request_poll(self, name: str) -> None:
        self.force.add(name)
        self.wake.set()

    def request_update_check(self) -> None:
        self._update_check_requested = True
        self._update_check_event.set()

    # ---- remote CLI for the web UI, and relay forwarding for rollouts ----
    @staticmethod
    def _load_json(path: str) -> dict:
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_forwarding_restore(self) -> None:
        if self.dry_run:
            return
        try:
            tmp = self._fwd_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.forwarding_restore, f, indent=2)
            os.replace(tmp, self._fwd_file)
        except OSError as e:
            log.error("could not save %s: %s", self._fwd_file, e)

    async def node_cli(self, name: str, cmds: list[str], timeout: float = 240, progress=None,
                       give_up_after: int = 0) -> list[Optional[str]]:
        """Queue CLI commands for a repeater and wait for the main loop to run them.
        give_up_after: see repeater_cli (the result can then be shorter than cmds)."""
        rpt = next((r for r in self.cfg.nodes if r.name == name), None)
        if rpt is None or rpt.kind != "repeater":
            raise ValueError(f"no repeater named {name!r}")
        if name in self.rollout.busy_nodes:
            raise RuntimeError(f"{name} is part of the running update")
        fut = asyncio.get_running_loop().create_future()
        self._cli_jobs.append((name, cmds, fut, progress, give_up_after))
        self.wake.set()
        return await asyncio.wait_for(fut, timeout)

    async def service_cli_jobs(self) -> None:
        while self._cli_jobs and not self.stopping:
            name, cmds, fut, progress, give_up_after = self._cli_jobs.pop(0)
            if fut.done():
                continue
            rpt = next((r for r in self.cfg.nodes if r.name == name), None)
            try:
                if self.radio_lent:
                    raise RuntimeError("the polling radio is in use for a firmware update")
                if rpt is None or not await self._ensure_companion() or self.mc is None:
                    raise RuntimeError("the collector's companion radio is not connected")
                self.polling = name
                fut.set_result(await repeater_cli(self.mc, rpt, self.cfg, cmds, progress, give_up_after))
            except Exception as e:  # noqa: BLE001 - reported to the web UI
                if not fut.done():
                    fut.set_exception(RuntimeError(str(e)))
            finally:
                self.polling = None

    # ---- a repeater's own settings (nodeconfig.py), read and written for the web UI ----
    def _save_node_config(self) -> None:
        if self.dry_run:
            return
        try:
            tmp = self._nodecfg_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.node_config, f, indent=2)
            os.replace(tmp, self._nodecfg_file)
        except OSError as e:
            log.error("could not save %s: %s", self._nodecfg_file, e)

    def repeater(self, name: str) -> NodeCfg:
        rpt = next((r for r in self.cfg.nodes if r.name == name), None)
        if rpt is None or rpt.kind != "repeater":
            raise ValueError(f"no repeater named {name!r}")
        return rpt

    @staticmethod
    def _config_options(rpt: NodeCfg) -> tuple:
        """The settings this node's catalogue has: stock, its firmware variant and its extras."""
        return ncfg.options_for(rpt.firmware, rpt.extra)

    def request_config_read(self, name: str, keys=None) -> dict:
        """Start reading a repeater's settings in the background; progress in config_jobs[name].
        keys reads just those settings, None reads the lot. Returns the job (already running
        if it was)."""
        rpt = self.repeater(name)
        opts = self._config_options(rpt)
        if keys:
            chosen = {ncfg.lookup(k, rpt.firmware, rpt.extra).key for k in keys}
            opts = tuple(o for o in opts if o.key in chosen)
        job = self.config_jobs.get(name)
        if job and job.get("state") == "reading":
            return job
        self.config_jobs[name] = {"state": "reading", "done": 0, "total": len(opts),
                                  "keys": [o.key for o in opts],
                                  "cmd": "", "no_reply": 0, "started": time.time(),
                                  "finished": None, "error": ""}
        task = asyncio.get_running_loop().create_task(self._read_config(name, keys))
        self._config_tasks[name] = task
        task.add_done_callback(lambda _t, name=name: self._config_tasks.pop(name, None))
        return self.config_jobs[name]

    async def _read_config(self, name: str, keys=None) -> None:
        job = self.config_jobs[name]
        try:
            rpt = self.repeater(name)
        except ValueError as e:
            job.update(state="error", cmd="", error=str(e), finished=time.time())
            return
        opts = [o for o in self._config_options(rpt) if not keys or o.key in set(keys)]

        def progress(i, cmd, reply):
            job["done"], job["cmd"] = i + 1, cmd
            if reply is None:
                job["no_reply"] += 1

        try:
            replies = await self.node_cli(name, [o.cmd_get() for o in opts],
                                          timeout=120 + 30 * len(opts), progress=progress,
                                          give_up_after=self.CONFIG_READ_GIVE_UP)
        except Exception as e:  # noqa: BLE001 - shown in the web UI
            job.update(state="error", cmd="", error=str(e) or type(e).__name__, finished=time.time())
            log.warning("%s: reading its settings failed: %s", name, e)
            return
        # Only the settings asked: one never sent keeps what was read before.
        got = {o.key: ncfg.parse(o, r) for o, r in zip(opts, replies)}
        snap = self.node_config.setdefault(name, {"ts": time.time(), "opts": {}})
        snap["opts"].update(got)
        snap["ts"] = time.time()
        self._save_node_config()
        if len(replies) < len(opts):
            error = (f"stopped after {self.CONFIG_READ_GIVE_UP} settings in a row got no reply; "
                     f"{len(opts) - len(replies)} of {len(opts)} not read (is the node in reach?)")
            job.update(state="error", cmd="", error=error, finished=time.time())
            log.warning("%s: reading its settings %s", name, error)
            return
        job.update(state="done", cmd="", finished=time.time())
        log.info("%s: read %d settings (%d not answered, %d not supported)",
                 name, len(got), job["no_reply"], sum(1 for e in got.values() if e["unsupported"]))

    async def write_node_config(self, name: str, key: str, value) -> dict:
        """Change one setting on a repeater and read it back. -> its cache entry plus
        {"changed": did the node end up with what was asked}. Raises ValueError when the
        value is wrong or the node refused it, RuntimeError when it didn't answer."""
        rpt = self.repeater(name)
        opt = ncfg.lookup(key, rpt.firmware, rpt.extra)
        wanted = ncfg.clean(opt, value)
        reply, back = await self.node_cli(name, [opt.cmd_set(wanted), opt.cmd_get()], timeout=240)
        entry, why = ncfg.parse(opt, back), ncfg.problem(reply)
        if why or entry["err"]:
            raise ValueError(f"{name}: {why or entry['err']}")
        snap = self.node_config.setdefault(name, {"ts": time.time(), "opts": {}})
        snap["opts"][key] = entry
        snap["ts"] = time.time()
        self._save_node_config()
        changed = ncfg.same(opt, wanted, entry)
        if changed:
            log.info("%s: %s is now %s", name, key, ncfg.cli_value(opt, wanted))
            if key == "repeat" and name in self.forwarding_restore:
                # Someone has taken over this relay's forwarding; don't switch it off again
                # when the update that changed it ends.
                del self.forwarding_restore[name]
                self._save_forwarding_restore()
        else:
            log.warning("%s: %s was set to %s but the node reports %s",
                        name, key, ncfg.cli_value(opt, wanted), entry["raw"] or "nothing")
        return {**entry, "changed": changed}

    async def run_node_command(self, name: str, cmd: str, timeout: float = 240) -> dict:
        """Run one CLI command on a repeater and return its reply, for the settings window's
        console. A `set` of a known setting is read back and cached, so the window doesn't keep
        showing the value it had before. Raises ValueError for a command we won't send,
        RuntimeError when the node doesn't answer."""
        rpt = self.repeater(name)
        line = ncfg.check_command(cmd)
        started = time.time()
        replies = await self.node_cli(name, [line], timeout=timeout)
        reply = replies[0] if replies else None
        out = {"cmd": line, "reply": reply or "", "ms": int((time.time() - started) * 1000),
               "answered": reply is not None, "ts": time.time()}
        words = line.split()
        if len(words) > 1 and words[0].lower() == "set":
            try:
                opt = ncfg.lookup(words[1], rpt.firmware, rpt.extra)
            except ValueError:
                opt = None
            if opt is not None and opt.key == words[1]:
                back = await self.node_cli(name, [opt.cmd_get()], timeout=timeout)
                entry = ncfg.parse(opt, back[0] if back else None)
                snap = self.node_config.setdefault(name, {"ts": time.time(), "opts": {}})
                snap["opts"][opt.key] = entry
                snap["ts"] = time.time()
                self._save_node_config()
                out["refresh"] = {opt.key: entry}
        log.info("%s: ran %r -> %r", name, line, (reply or "")[:80])
        return out

    async def get_forwarding(self, name: str) -> str:
        value = cli_value((await self.node_cli(name, ["get repeat"]))[0])
        if value not in ("on", "off"):
            raise RuntimeError(f"{name} did not report its forwarding setting (get repeat)")
        return value

    async def enable_forwarding_for_update(self, name: str) -> None:
        """Switch a relay's forwarding on and remember to switch it off again afterwards."""
        self.forwarding_restore[name] = {"repeat": "off", "since": time.time(), "next_try": time.time() + 600,
                                         "error": None, "attempts": 0}
        self._save_forwarding_restore()      # before the change, so a crash still restores it
        replies = await self.node_cli(name, ["set repeat on", "get repeat"])
        if cli_value(replies[1]) != "on":
            self.forwarding_restore[name]["next_try"] = 0
            self.wake.set()
            raise RuntimeError(f"could not turn forwarding on for {name} (read back {cli_value(replies[1])!r})")
        log.warning("%s: forwarding turned on for an update; it is set back to off afterwards", name)

    def forwarding_next_due(self) -> Optional[float]:
        due = [fr["next_try"] for n, fr in self.forwarding_restore.items() if n not in self.rollout.busy_nodes]
        return min(due) if due else None

    async def service_forwarding_restore(self) -> None:
        for name, fr in list(self.forwarding_restore.items()):
            if self.stopping or name in self.rollout.busy_nodes or fr["next_try"] > time.time():
                continue
            rpt = next((r for r in self.cfg.nodes if r.name == name), None)
            if rpt is None:
                log.error("%s: no longer configured; set its forwarding back to %s by hand", name, fr["repeat"])
                del self.forwarding_restore[name]
                self._save_forwarding_restore()
                continue
            fr["attempts"] += 1
            try:
                if not await self._ensure_companion() or self.mc is None:
                    raise RuntimeError("the collector's companion radio is not connected")
                self.polling = name
                replies = await repeater_cli(self.mc, rpt, self.cfg, [f"set repeat {fr['repeat']}", "get repeat"])
                got = cli_value(replies[1])
                if got != fr["repeat"]:
                    raise RuntimeError(f"read back {got!r}")
            except Exception as e:  # noqa: BLE001 - retried; shown in the web UI
                fr.update(error=str(e), next_try=time.time() + 300)
                log.error("%s: could not set forwarding back to %s (attempt %d): %s; retrying in 5 min",
                          name, fr["repeat"], fr["attempts"], e)
            else:
                log.warning("%s: forwarding set back to %s", name, fr["repeat"])
                del self.forwarding_restore[name]
                if self.rollout.state.get("relay") == name:
                    self.rollout.state["relay_forwarding"] = f"restored to {fr['repeat']}"
            finally:
                self.polling = None
            self._save_forwarding_restore()

    # ---- LoRa OTA rollouts (rollout.py; through the OTA radio, not our companion) ----
    async def start_rollout(self, name: str, temp_radio: str = "", allow_non_upgrade: bool = False,
                            temp_minutes: Optional[int] = None, relay_name: str = "",
                            update: Optional[dict] = None, method: str = "",
                            chain: Optional[list] = None, auto: str = "", _next_step: bool = False) -> None:
        """Raises ValueError/RuntimeError with a user-readable message.
        chain: the steps of a multi-step update ([{tag, version}], this one first); each
        later one starts on its own once the one before is installed and verified.
        auto: the schedule that started it ("" = by hand); a chain's later steps keep it."""
        rpt = next((r for r in self.cfg.nodes if r.name == name), None)
        if rpt is None or rpt.kind != "repeater":
            raise ValueError(f"no repeater named {name!r}")
        if self.polling == name:
            raise RuntimeError(f"{name} is being polled; try again in a moment")
        contact = find_contact(self.mc, rpt) if self.mc else None
        relay = None
        if relay_name:
            via = next((r for r in self.cfg.nodes if r.name == relay_name), None)
            if via is None or via.kind != "repeater" or via.name == name:
                raise ValueError(f"no other repeater named {relay_name!r} to relay through")
            if via.password != rpt.password:
                raise ValueError(f"{relay_name} has a different admin password than {name}; "
                                 "the updater can only relay through a repeater that shares it")
            if self.polling == relay_name:
                raise RuntimeError(f"{relay_name} is being polled; try again in a moment")
            relay = (relay_name, ((find_contact(self.mc, via) if self.mc else None) or {}).get("public_key", ""))
        radio = self.cfg.radios.ota
        if radio is None:
            raise ValueError("no radio sends OTA updates; give one that role under Radios")
        if self.rollout.running:
            raise RuntimeError(f"a rollout to {self.rollout.state['node']} is already running")
        if self.chain and not _next_step:
            raise RuntimeError(f"a multi-step update to {self.chain['node']} is between steps; "
                               "wait for it, or cancel it")
        check = await self.check_radio(radio.name)
        if check["ota"] != "ok":
            raise RuntimeError(f"{radio.name} can't send updates: {check['reason']}. Fix it under Radios")
        st = self.states[name]
        shared = self.cfg.radios.shared
        if shared:
            await self._lend_radio()
        try:
            self.rollout.start(name, (contact or {}).get("public_key", ""), rpt.password, update or st.update,
                               st.firmware, temp_radio, allow_non_upgrade, temp_minutes, relay, method)
        except Exception:
            if shared:
                self._release_radio()
            raise
        self.rollout.state["polling_paused"] = shared
        if auto:
            self.rollout.state["auto"] = auto
        if chain:
            # started: when step 1 started; the card's total time, and the chain's id in history.
            self.chain = {"node": name, "steps": chain, "step": 0, "results": [],
                          "started": self.rollout.state["started"],
                          "params": {"temp_radio": temp_radio, "temp_minutes": temp_minutes,
                                     "relay_name": relay_name, "method": method, "auto": auto}}
        if self.chain and self.chain["node"] == name:
            self._show_chain()
        self.wake.set()

    async def lora_chain(self, name: str, final_tag: str) -> tuple[dict, list]:
        """A multi-step update of `name` to `final_tag`, worked out from its running image:
        the first step's update (ready to send) and the steps [{tag, version}]. Raises
        ValueError saying why there is none."""
        st = self.states[name]
        path = await self.updates.lora_path(st.ota, final_tag)
        hops = path.get("hops") or []
        if not hops:
            raise ValueError(f"no LoRa-sized steps to {final_tag}: {path.get('message') or 'none found'}")
        update = await self.updates.check(st.ota, tag=hops[0]["tag"]) or {}
        if update.get("status") != "ready":
            raise ValueError(f"{hops[0]['tag']}: {update.get('message') or update.get('status')}")
        return update, [{"tag": h["tag"], "version": h["version"]} for h in hops]

    def _show_chain(self, **extra) -> None:
        c = self.chain
        self.rollout.state["chain"] = {"step": c["step"] + 1, "of": len(c["steps"]),
                                       "steps": [s["version"] or s["tag"] for s in c["steps"]],
                                       "results": list(c["results"]),   # {status, took} per finished step
                                       "to_tag": c["steps"][-1]["tag"], "started": c["started"], **extra}

    def cancel_chain(self) -> bool:
        """Drop the steps not started yet (between steps there is no run to cancel)."""
        if self.chain is None:
            return False
        if not self.rollout.running:
            self._show_chain(error="cancelled before the next step started")
            self._auto_chain_stopped(self.chain, f"cancelled before step {self.chain['step'] + 2}")
            self._end_chain()
        else:
            self.chain = None
        return True

    def _auto_chain_stopped(self, c: dict, result: str) -> None:
        """An automatic multi-step update stopped between two steps: one failed try, like a
        failed run (a run that fails is counted in _rollout_done)."""
        st = self.states.get(c["node"])
        if not c["params"].get("auto") or st is None:
            return
        au.record_result(st.auto, False, result)
        if st.auto["paused"]:
            log.error("%s: automatic updates paused after %d failures in a row; resume them in the web UI",
                      c["node"], st.auto["failures"])
        self._save_state()

    def _end_chain(self) -> None:
        c, self.chain = self.chain, None
        relay = c and c["params"]["relay_name"]
        if relay and relay in self.forwarding_restore:
            self.forwarding_restore[relay]["next_try"] = 0
            self.wake.set()

    async def _chain_next(self, c: dict) -> None:
        """Start the next step of a multi-step update once the node has been re-polled."""
        name, nxt = c["node"], c["steps"][c["step"] + 1]
        st = self.states[name]
        expected = self.rollout.state.get("to_hash")
        deadline = time.time() + 900
        await asyncio.sleep(20)
        # The re-poll that _rollout_done asked for reads `ota self` (ota_checked set again);
        # wait for it, and for any poll of the node or relay to finish.
        while self.chain is c and (not st.ota_checked or self.rollout.running
                                   or self.polling in (name, c["params"]["relay_name"])):
            if time.time() > deadline:
                break
            await asyncio.sleep(5)
        if self.chain is not c:
            return
        try:
            if expected and st.ota.get("base_hash") != expected:
                raise ValueError(f"{name} runs image {st.ota.get('base_hash')}, not {expected}")
            update = await self.updates.check(st.ota, tag=nxt["tag"]) or {}
            if update.get("status") != "ready":
                raise ValueError(f"{nxt['tag']}: {update.get('message') or update.get('status')}")
            c["step"] += 1
            try:
                # The user confirmed the whole chain; the steps are later releases, and the
                # runner checks the installed image's hash.
                await self.start_rollout(name, allow_non_upgrade=True, update=update, _next_step=True,
                                         **c["params"])
            except Exception:
                c["step"] -= 1
                raise
        except Exception as e:  # noqa: BLE001 - report it in the UI
            log.error("%s: step %d of the update to %s didn't start: %s", name, c["step"] + 2,
                      c["steps"][-1]["tag"], e)
            if self.chain is c:
                self._show_chain(error=f"step {c['step'] + 2} didn't start: {e}")
                self._auto_chain_stopped(c, f"stopped: step {c['step'] + 2} didn't start: {e}")
                self._end_chain()

    # ---- radios (radios.py): the OTA check, and lending a shared radio to the updater ----
    RADIO_CHECK_HOURS = 24

    def radio_check(self, r: "rd.Radio") -> Optional[dict]:
        """A radio's last OTA check, unless its settings changed since."""
        c = self.radio_checks.get(r.name)
        return c if c and c.get("sig") == r.signature() else None

    def ota_ready(self) -> dict:
        """Whether the OTA radio can send updates: ok True/False, or None (not checked yet)."""
        r = self.cfg.radios.ota
        if r is None:
            return {"ok": False, "radio": None, "reason": "no radio sends OTA updates", "shared": False}
        c = self.radio_check(r)
        return {"ok": None if c is None else c["ota"] == "ok", "radio": r.name,
                "reason": "not checked yet" if c is None else c["reason"], "shared": self.cfg.radios.shared}

    def request_radio_check(self, *names: str, identify: bool = False) -> None:
        for n in names or [r.name for r in self.cfg.radios.radios]:
            self._radio_queue[n] = self._radio_queue.get(n, False) or identify
        self._radio_event.set()

    async def _radio_pubkey(self, r: "rd.Radio", prev: dict, identify: bool) -> str:
        """The radio's public key from its companion connection: live for the polling radio,
        else remembered, or (identify) read by connecting briefly."""
        if r is self.cfg.radios.poller:
            return (self.mc.self_info or {}).get("public_key", "") if self.mc else prev.get("pubkey", "")
        if not identify and prev.get("pubkey"):
            return prev["pubkey"]
        mc = None
        try:
            mc = await asyncio.wait_for(connect_companion(r.conn), 30)
            return (mc.self_info or {}).get("public_key", "")
        except Exception as e:  # noqa: BLE001 - the console check still runs
            log.warning("radio %s: could not connect to read its identity: %s", r.name, e or type(e).__name__)
            return prev.get("pubkey", "")
        finally:
            if mc is not None:
                try:
                    await mc.disconnect()
                except Exception:  # noqa: BLE001
                    pass

    async def check_radio(self, name: str, identify: bool = False) -> dict:
        """Run the OTA check on a radio now (see radios.check_ota) and remember the result."""
        r = self.cfg.radios.get(name)
        if r is None:
            raise ValueError(f"no radio named {name!r}")
        async with self._radio_lock:
            prev = self.radio_check(r) or {}
            if r is self.cfg.radios.ota and self.rollout.running:
                # The updater has the radio's ports; keep what was known.
                return prev or {"ota": "unknown", "reason": "not checked yet: an update is running",
                                "checked": None, "firmware": "", "pubkey": "", "sig": r.signature()}
            pubkey = await self._radio_pubkey(r, prev, identify) if rd.static_reason(r) is None else ""
            res = await asyncio.to_thread(rd.check_ota, r, pubkey)
        if (res["ota"], res["reason"]) != (prev.get("ota"), prev.get("reason")):
            log.info("radio %s: %s", r.name, "can send OTA updates" if res["ota"] == "ok" else
                     f"OTA check {res['ota']}: {res['reason']}")
        self.radio_checks[r.name] = res
        self.radio_checks = {k: v for k, v in self.radio_checks.items() if self.cfg.radios.get(k)}
        if not self.dry_run:
            try:
                with open(self._radio_file, "w") as f:
                    json.dump(self.radio_checks, f)
            except OSError as e:
                log.error("could not save radio checks: %s", e)
        return res

    async def radio_check_loop(self) -> None:
        """Queued checks (a saved radio, the Check button, a reconnect), and the OTA radio daily."""
        await asyncio.sleep(15)          # let the polling radio connect first
        self.request_radio_check()
        while not self.stopping:
            try:
                await asyncio.wait_for(self._radio_event.wait(), 3600)
            except asyncio.TimeoutError:
                pass
            self._radio_event.clear()
            queue, self._radio_queue = self._radio_queue, {}
            ota = self.cfg.radios.ota
            if ota and time.time() - ((self.radio_check(ota) or {}).get("checked") or 0) > self.RADIO_CHECK_HOURS * 3600:
                queue.setdefault(ota.name, False)
            for name, identify in queue.items():
                if self.stopping:
                    break
                try:
                    await self.check_radio(name, identify)
                except ValueError:
                    pass                 # removed meanwhile
                except Exception as e:  # noqa: BLE001 - keep the loop alive
                    log.error("radio %s: OTA check failed: %s", name, e)

    async def _lend_radio(self) -> None:
        """Hand the polling radio to the updater: the main loop finishes what it is doing
        (one poll at most), disconnects and leaves the radio alone until the update ends."""
        fut = asyncio.get_running_loop().create_future()
        self._lend_req = fut
        self.wake.set()
        try:
            await asyncio.wait_for(fut, 300)
        except asyncio.TimeoutError:
            raise RuntimeError("the polling radio didn't become free for the update; try again") from None

    async def _service_lend(self) -> None:
        fut, self._lend_req = self._lend_req, None
        if fut is None or fut.done():
            return
        await self._disconnect()
        self.radio_lent = True
        self.companion.update(lent=True, error=None)
        log.info("polling paused: the radio is in use for a firmware update")
        fut.set_result(True)

    def _release_radio(self) -> None:
        if not self.radio_lent:
            return
        self.radio_lent = False
        self.companion["lent"] = False
        self._reconnect, self._next_connect = True, 0.0
        log.info("polling resumes: the update has finished with the radio")
        self.wake.set()

    def _rollout_done(self, name: str, ok: bool) -> None:
        """Re-poll right away either way: on success `ota self` confirms the new image,
        on failure it shows what the node is running now."""
        self._release_radio()
        c = self.chain if self.chain and self.chain["node"] == name else None
        if st := self.states.get(name):
            st.firmware_checked = 0.0
            st.ota_checked = 0.0
            if self.rollout.state.get("auto"):
                # A multi-step update is one automatic update: counted when it ends, so a
                # step done with more to come doesn't clear earlier failures.
                if c is not None and ok and c["step"] + 1 < len(c["steps"]):
                    st.auto.setdefault("last", {})["result"] = f"step {c['step'] + 1} of {len(c['steps'])} installed"
                else:
                    au.record_result(st.auto, ok, self.rollout.state.get("status", ""))
                if st.auto["paused"]:
                    log.error("%s: automatic updates paused after %d failures in a row; resume them in the web UI",
                              name, st.auto["failures"])
            elif ok:                 # a manual install also clears a pause
                st.auto.update(failures=0, paused=False)
            self._save_state()
            # A success means the runner read back --expected-installed-body-hash after the
            # reboot, so show the new image now instead of after the re-poll (tens of seconds
            # over a weak link, or longer if it fails).
            to_hash = self.rollout.state.get("to_hash")
            if ok and to_hash and st.ota.get("base_hash") and st.ota["base_hash"] != to_hash:
                st.ota["base_hash"] = to_hash
                asyncio.get_running_loop().create_task(self._refresh_update(name))
        if c is not None:
            rs = self.rollout.state
            c["results"].append({"status": rs.get("status"),
                                 "took": round((rs.get("finished") or 0) - (rs.get("started") or 0), 1)})
        more = c is not None and ok and c["step"] + 1 < len(c["steps"])
        relay = c["params"]["relay_name"] if more else None
        for n, fr in self.forwarding_restore.items():
            # The relay is back on the normal channel: restore now, unless it relays the next step.
            fr["next_try"] = time.time() + 1800 if n == relay else 0
        if more:
            self._show_chain(next=f"step {c['step'] + 2} starts once {name} has been re-polled")
            asyncio.get_running_loop().create_task(self._chain_next(c))
        elif c is not None:
            if not ok and c["step"] + 1 < len(c["steps"]):
                self._show_chain(error=f"stopped: step {c['step'] + 1} didn't complete")
            else:
                self._show_chain()                  # the last step's result
            self.chain = None
        self.request_poll(name)

    # ---- automatic updates on weekly schedules (autoupdate.py) ----
    def auto_status(self, name: str, now: Optional[float] = None) -> Optional[dict]:
        """Where a node stands in its schedule, for the web UI and the scheduler."""
        found = self.cfg.auto_update.schedule_of(name)
        st = self.states.get(name)
        if found is None or st is None:
            return None
        sched, relay = found
        clock = datetime.datetime.fromtimestamp(now or time.time())

        def published(tag: str) -> Optional[datetime.datetime]:
            ts = self.updates.published(tag)
            return datetime.datetime.fromtimestamp(ts) if ts else None

        def canary_tag(node: str) -> str:
            cs = self.states.get(node)
            return cs.update.get("current_tag", "") if cs else ""

        upd = self._auto_update_for(sched, st)
        steps, no_steps_why, steps_error = (self._lora_steps(name, upd.get("latest_tag", ""))
                                            if upd.get("status") == "needs_dfu" else (None, "", ""))
        state, reason, until = au.evaluate(sched, name, upd,
                                           ro.is_upgrade(st.firmware, upd.get("latest_version", "")),
                                           st.auto, clock, published, canary_tag, steps,
                                           no_steps_why, steps_error)
        if state == "start" and self.ota_ready()["ok"] is False:
            state, reason, until = "radio", f"the OTA radio isn't ready: {self.ota_ready()['reason']}", None
        if not self.cfg.auto_update.enabled and state not in ("paused", "idle"):
            state, reason, until = "off", "automatic updates are turned off", None
        nxt = sched.next_start(clock)
        return {"schedule": sched.name, "relay": relay, "state": state, "reason": reason,
                "steps": len(steps) if steps else None,
                "release": sched.release, "target_version": upd.get("latest_version"),
                "until": until.timestamp() if until else None,
                "next_window": nxt.timestamp() if nxt else None,
                "window_open": sched.window_at(clock) is not None,
                "failures": st.auto.get("failures", 0), "paused": bool(st.auto.get("paused")),
                "last": st.auto.get("last")}

    def _lora_steps(self, name: str, tag: str) -> tuple[Optional[list], str, str]:
        """(steps, why there are none, error) for `tag`, from the node's Updates… list.
        steps is [] when there are none, and None while that list is still being worked out
        (asked for here) or when working it out failed (error)."""
        answer = self.update_options.result(name, self.update_options_key(name))
        if answer is None:
            self.want_update_options([name])
            return None, "", ""
        if "error" in answer:
            return None, "", answer["error"] or "unknown error"
        row = next((r for r in answer.get("releases", []) if r.get("tag") == tag), None)
        if row is None:
            return [], f"{tag} is not in the Updates… list", ""
        path = row.get("lora_path") or {}
        return list(path.get("hops") or []), path.get("message", ""), ""

    @staticmethod
    def _auto_update_for(sched: "au.Schedule", st: RepeaterState) -> dict:
        """The update a schedule installs: to its pinned release, or the newest."""
        if not sched.release:
            return st.update
        if st.pinned.get("key", "").endswith(":" + sched.release):
            return st.pinned
        return {"status": "checking", "latest_tag": sched.release,
                             "message": f"building the delta to {sched.release}"}

    def auto_next_due(self) -> Optional[float]:
        """Wake for the earliest soak end or window start of a node with a ready update."""
        if not (self.cfg.auto_update.enabled and self.cfg.rollout.enabled):
            return None
        due = []
        for s in self.cfg.auto_update.schedules:
            for name, _ in s.nodes:
                a = self.auto_status(name)
                if a and a["state"] == "start":
                    due.append(time.time() + 30)        # e.g. waiting for the runner or a poll
                elif a and a["state"] in ("soaking", "waiting") and a["until"]:
                    due.append(a["until"])
        return min(due) if due else None

    def service_auto_updates(self) -> None:
        """Start at most one automatic update, in schedule order, when the runner is idle.
        Not between the steps of a multi-step update: the runner is idle then, but the next
        step holds it, and start_rollout would refuse (using up the node's window)."""
        if (not (self.cfg.auto_update.enabled and self.cfg.rollout.enabled) or self.rollout.running
                or self.chain is not None
                or (self._auto_task and not self._auto_task.done()) or self.stopping):
            return
        for sched in self.cfg.auto_update.schedules:
            for name, relay in sched.nodes:
                a = self.auto_status(name)
                if a and a["state"] == "start" and name != self.polling and relay != self.polling:
                    self._auto_task = asyncio.get_running_loop().create_task(self._auto_start(sched, name, relay))
                    return

    async def _auto_start(self, sched: "au.Schedule", name: str, relay: str) -> None:
        st = self.states[name]
        window = sched.window_at(datetime.datetime.now())
        if window is None:
            return
        upd = self._auto_update_for(sched, st)
        tag = upd.get("latest_tag", "")
        log.warning("%s: automatic update to %s (schedule %s%s%s)", name, tag, sched.name,
                    ", pinned" if sched.release else "", f", via {relay}" if relay else "")
        enabled_fwd, chain = False, None
        try:
            if upd.get("status") == "needs_dfu":
                # Too big for one LoRa delta: the LoRa-sized steps, worked out again from
                # the running image (auto_status found them in the Updates… list).
                upd, chain = await self.lora_chain(name, tag)
                log.warning("%s: %s is reached in %d steps: %s", name, tag, len(chain),
                            ", ".join(h["version"] or h["tag"] for h in chain))
            # Same as the Install dialog with "turn forwarding on" ticked: a relay with
            # forwarding off would drop the whole transfer.
            if relay and await self.get_forwarding(relay) == "off":
                enabled_fwd = True
                await self.enable_forwarding_for_update(relay)
            # The schedule's method, else the default; a relay needs the temporary-channel method.
            method = sched.method or self.cfg.rollout.method
            if relay and method == "tempradio2":
                log.warning("%s: relayed through %s, so the temporary-channel method is used", name, relay)
                method = "tempradio"
            await self.start_rollout(name, relay_name=relay, update=upd, method=method, chain=chain,
                                     auto=sched.name)
        except (ValueError, RuntimeError, asyncio.TimeoutError) as e:
            if enabled_fwd and relay in self.forwarding_restore:
                self.forwarding_restore[relay]["next_try"] = 0     # nothing started: put it back now
                self.wake.set()
            # Not counted as a failed update (nothing ran), but not retried in this window.
            st.auto["last"] = {"window": au.window_id(window[0]), "tag": tag, "started": time.time(),
                               "result": f"could not start: {e or 'timed out'}"}
            self._save_state()
            log.error("%s: automatic update could not start: %s", name, e or "timed out")
            return
        if enabled_fwd:
            self.rollout.state["relay_forwarding"] = "turned on for this update; set back to off afterwards"
        st.auto["last"] = {"window": au.window_id(window[0]), "tag": tag, "started": time.time(), "result": "running"}
        self._save_state()

    def resume_auto(self, name: str) -> None:
        st = self.states.get(name)
        if st is None:
            raise ValueError(f"no node named {name!r}")
        st.auto.update(failures=0, paused=False)
        self._save_state()
        self.wake.set()

    async def _refresh_update(self, name: str) -> None:
        r, st = next((r for r in self.cfg.nodes if r.name == name), None), self.states.get(name)
        if r is None or st is None or not self.cfg.updates.enabled:
            return
        p = await self._evaluate_update(r, st, False)
        if p:
            await self._write([p.time(int(time.time()), WritePrecision.S)])
        if p or await self._evaluate_pinned(r, st, False):
            self._save_state()
        self.want_update_options([name])              # its running image may have changed

    # ---- firmware updates (no airtime: release index + local delta builds) ----
    async def check_updates(self) -> None:
        """Refresh the release index when due, then re-evaluate every node whose running
        image or newest release changed. Only `ota` info gathered by admin polls is used."""
        if not self.cfg.updates.enabled:
            return
        force, self._update_check_requested = self._update_check_requested, False
        self.update_checking = force or self.updates.due()
        try:
            await self._check_updates(force)
        finally:
            self.update_checking = False

    async def _check_updates(self, force: bool) -> None:
        await self.updates.refresh(force=force)
        ts, pts, changed = int(time.time()), [], False
        for r in self.cfg.nodes:
            st = self.states.get(r.name)
            if st is not None and (p := await self._evaluate_update(r, st, force)):
                pts.append(p.time(ts, WritePrecision.S))
            if st is not None and await self._evaluate_pinned(r, st, force):
                changed = True
        if pts or changed:
            await self._write(pts)
            self._save_state()
        self.want_update_options()                    # startup, a new release, a new running image

    # ---- each node's Updates… list, worked out ahead of time ----
    def update_options_key(self, name: str) -> tuple:
        """What a node's Updates… list depends on: its running image and firmware, and the
        release list."""
        st = self.states.get(name) or RepeaterState()
        return (st.ota.get("base_hash", ""), st.firmware, id(self.updates),
                tuple(r["tag"] for r in self.updates.release_list))

    def update_options_overview(self) -> dict:
        """For the OTA updates page: what is being worked out, what waits, and how many nodes
        with a known image have a current Updates… list (done of `of`)."""
        known = [r.name for r in self.cfg.nodes
                 if self.states.get(r.name, RepeaterState()).ota.get("base_hash")]
        done = sum(self.update_options.result(n, self.update_options_key(n)) is not None for n in known)
        return {**self.update_options.overview(), "done": done, "of": len(known)}

    def want_update_options(self, names: Optional[list] = None, front: bool = False) -> None:
        """Work out the Updates… list of these nodes (default: every node with a known image)
        unless it is up to date."""
        if not self.cfg.updates.enabled or not self.work_out_update_options:
            return
        for r in self.cfg.nodes:
            if names is not None:
                if r.name not in names:
                    continue
            elif not self.states.get(r.name, RepeaterState()).ota.get("base_hash"):
                continue                              # nothing to compare yet; asked for, it's quick
            self.update_options.want(r.name, self.update_options_key(r.name), front=front)

    async def _work_out_update_options(self, name: str, progress) -> dict:
        """The releases a node could be updated to, newest first, each with whether it can go
        over LoRa (an in-place delta that fits) or needs Bluetooth DFU. Builds missing deltas.
        A release too big for one delta gets lora_path: LoRa-sized steps through the releases
        in between, if there are any."""
        st = self.states.get(name) or RepeaterState()
        rels = self.updates.candidates(st.ota.get("base_hash", ""))
        out = []
        for i, rel in enumerate(rels, 1):
            label = rel["version"] or rel["tag"]
            progress(f"checking {label} ({i} of {len(rels)})")
            u = await self.updates.check(st.ota, tag=rel["tag"]) or {}
            upgrade = ro.is_upgrade(st.firmware, u.get("latest_version", "") or rel["version"])
            if upgrade is False:
                continue
            row = {**rel, "status": u.get("status"), "message": u.get("message", ""),
                   "delta_bytes": u.get("delta_bytes"), "upgrade": upgrade}
            if u.get("status") == "needs_dfu":
                # Too big in one go: maybe it can be reached in LoRa-sized steps.
                row["lora_path"] = await self.updates.lora_path(
                    st.ota, rel["tag"],
                    progress=lambda step, i=i, label=label: progress(
                        f"looking for LoRa-sized steps to {label} ({i} of {len(rels)}): {step}"))
            out.append(row)
        return {"node": name, "running": st.firmware, "base_hash": st.ota.get("base_hash", ""),
                "releases": out, "worked_out": time.time()}

    async def _evaluate_pinned(self, r, st, force: bool) -> bool:
        """Delta to the release pinned by the node's schedule, if any. True when it changed."""
        found = self.cfg.auto_update.schedule_of(r.name)
        pin = found[0].release if found else ""
        if not pin or not st.ota.get("base_hash"):
            changed, st.pinned = bool(st.pinned), {}
            return changed
        result = await self.updates.check(st.ota, None if force else st.pinned, tag=pin)
        if result is None or result is st.pinned:
            return False
        if result.get("status") != st.pinned.get("status"):
            log.info("%s: pinned release %s: %s%s", r.name, pin, result["status"],
                     f": {result['message']}" if result.get("message") else "")
        st.pinned = result
        return True

    async def _evaluate_update(self, r, st, force: bool) -> Optional[Point]:
        """Re-check one node's update; returns its Influx point when the result changed."""
        if not st.ota.get("base_hash"):
            return None
        result = await self.updates.check(st.ota, None if force else st.update)
        if result is None or result is st.update:
            return None
        if result.get("status") != st.update.get("status") or result.get("latest_tag") != st.update.get("latest_tag"):
            log.log(logging.WARNING if result["status"] in ("needs_dfu", "error", "unknown_base") else logging.INFO,
                    "%s: update %s%s%s", r.name, result["status"],
                    f" {result['latest_version']} ({result['latest_tag']})" if result.get("latest_tag") else "",
                    f": {result['message']}" if result.get("message") else
                    (f", delta {result['delta_bytes']} B" if result.get("delta_bytes") else ""))
        st.update = result
        p = (Point("meshcore_repeater_update").tag("repeater", r.name)
             .field("status", result["status"]).field("base_hash", result["base_hash"])
             .field("ready", int(result["status"] == "ready"))
             .field("needs_dfu", int(result["status"] == "needs_dfu"))
             .field("up_to_date", int(result["status"] == "up_to_date")))
        if result.get("latest_tag"):
            p = p.field("latest_tag", result["latest_tag"]).field("latest_version", result["latest_version"])
        if result.get("delta_bytes"):
            p = p.field("delta_bytes", int(result["delta_bytes"]))
        return p

    def stop(self) -> None:
        self.stopping = True
        self.wake.set()

    # ---- self adverts (so other companions can add us) ----
    def request_advert(self, flood: bool) -> None:
        self.advert["pending"] = bool(flood)
        self.wake.set()

    def _load_advert_time(self) -> float:
        try:
            with open(self._advert_file) as f:
                return float(json.load(f).get("last_auto", 0))
        except (OSError, ValueError):
            return 0.0

    def advert_next_due(self) -> Optional[float]:
        if not self.cfg.advert_hours or self.mc is None:
            return None
        return self._advert_last_auto + self.cfg.advert_hours * 3600

    async def maybe_advert(self) -> None:
        """Send a requested advert, or an automatic one when due."""
        if self.mc is None:
            return
        flood = self.advert["pending"]
        auto = False
        if flood is None:
            nd = self.advert_next_due()
            if nd is None or nd > time.time():
                return
            flood, auto = self.cfg.advert_flood, True
        self.advert["pending"] = None
        try:
            ev = await self.mc.commands.send_advert(flood=flood)
            ok = ev is not None and ev.type != EventType.ERROR
            err = None if ok else str((ev.payload if ev else None) or "no response")
        except Exception as e:  # noqa: BLE001
            ok, err = False, str(e) or type(e).__name__
        self.advert.update(ts=time.time(), flood=flood, ok=ok, error=err, auto=auto)
        log.log(logging.INFO if ok else logging.ERROR, "%s %s advert %s%s",
                "automatic" if auto else "manual", "flood" if flood else "zero-hop",
                "sent" if ok else "FAILED", f": {err}" if err else "")
        # Restart the automatic timer after an automatic attempt (even a failed one, so it
        # can't retry in a tight loop) or after a successful manual advert of the same kind.
        if auto or (ok and flood == self.cfg.advert_flood):
            self._advert_last_auto = time.time()
            if not self.dry_run:
                try:
                    with open(self._advert_file, "w") as f:
                        json.dump({"last_auto": self._advert_last_auto}, f)
                except OSError as e:
                    log.error("could not save advert time: %s", e)

    # ---- radio ----
    async def _disconnect(self) -> None:
        if self.mc is not None:
            try:
                await self.mc.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self.mc = None
        self.companion.update(connected=False, since=None)

    async def _ensure_companion(self) -> bool:
        if self.radio_lent:
            return False
        if self._reconnect:
            self._reconnect = False
            await self._disconnect()
            self.companion.update(name=None, error=None, uri=None)
        if self.mc is not None and self.mc.is_connected:
            return True
        if self.mc is not None:
            log.warning("companion radio disconnected")
            await self._disconnect()
        if not self.cfg.companion_configured:
            self.companion.update(error="not configured")
            return False
        if time.time() < self._next_connect:
            return False
        try:
            self.mc = await connect_companion(self.cfg.connection)
            self.mc.auto_update_contacts = True
            await self.mc.ensure_contacts()
            self.companion.update(connected=True, name=self.mc.self_info.get("name"),
                                  error=None, since=time.time(), uri=None)
            if self.cfg.radios.poller:
                self.request_radio_check(self.cfg.radios.poller.name)
            try:   # our own contact card, so people can add us by QR/link
                ev = await self.mc.commands.export_contact()
                if ev is not None and ev.type == EventType.CONTACT_URI:
                    self.companion["uri"] = ev.payload.get("uri")
            except Exception as e:  # noqa: BLE001 - optional
                log.debug("export_contact failed: %s", e)
            return True
        except Exception as e:  # noqa: BLE001
            self.mc = None
            self._next_connect = time.time() + self.RECONNECT_DELAY
            self.companion.update(connected=False, error=str(e) or type(e).__name__)
            log.error("companion connection failed: %s (retrying in %ds)", e, self.RECONNECT_DELAY)
            return False

    def contacts(self) -> list[dict]:
        if self.mc is None or not self.mc.contacts:
            return []
        return [{"name": c.get("adv_name", ""), "pubkey": c.get("public_key", ""), "type": c.get("type"),
                 "path_len": c.get("out_path_len", -1), "last_advert": c.get("last_advert", 0)}
                for c in self.mc.contacts.values()]

    # ---- influx ----
    async def _write(self, pts: list[Point]) -> None:
        if not pts:
            return
        self._tag_groups(pts)
        if self.dry_run:
            for p in pts:
                print(p.to_line_protocol())
            return
        if not self.cfg.influx_configured:
            log.warning("InfluxDB not configured; dropping %d points", len(pts))
            self.influx_status.update(ok=False, error="not configured")
            return
        try:
            async with _influx_client(self.cfg.influx) as client:
                await client.write_api().write(bucket=self.cfg.influx["bucket"], record=pts)
            self.influx_status.update(ok=True, error=None, last_write=time.time(),
                                      points=self.influx_status["points"] + len(pts))
            log.info("wrote %d points to InfluxDB", len(pts))
        except Exception as e:  # noqa: BLE001 - keep running
            msg = str(e).strip().splitlines()[0][:300] if str(e).strip() else type(e).__name__
            self.influx_status.update(ok=False, error=msg)
            log.error("InfluxDB write failed: %s", msg)

    def _tag_groups(self, pts: list[Point]) -> None:
        """Tag each configured node's points with its Nodes-list group (none if ungrouped),
        here rather than in every point builder. The node is the point's repeater, companion
        or (locations) name tag; Point keeps its tags in _tags."""
        groups = {n.name: n.group for n in self.cfg.nodes if n.group}
        if not groups:
            return
        for p in pts:
            tags = p._tags
            node = tags.get("repeater") or tags.get("companion") or tags.get("name")
            if node in groups and "group" not in tags:
                p.tag("group", groups[node])

    def _save_state(self) -> None:
        if self.dry_run:
            return
        try:
            save_state(self.cfg.state_file, self.states)
        except OSError as e:
            log.error("could not save state: %s", e)

    # ---- scheduling ----
    def local_next_due(self) -> Optional[float]:
        if not self.cfg.local_interval or self.mc is None:
            return None
        return self._local_last + self.cfg.local_interval

    async def poll_local(self, force: bool = False) -> None:
        """Stats from the attached companion itself (no mesh airtime)."""
        nd = self.local_next_due()
        if nd is None or (not force and nd > time.time()):
            return
        self._local_last = time.time()
        ts = int(self._local_last)
        try:
            stats, lpp, unsupported = await collect_local(self.mc)
        except Exception as e:  # noqa: BLE001 - e.g. radio unplugged
            self.local.update(error=str(e) or type(e).__name__)
            log.error("local companion stats failed: %s", e)
            await self._disconnect()
            self._next_connect = time.time() + self.RECONNECT_DELAY
            return
        if set(unsupported) != set(self.local["unsupported"]) and unsupported:
            log.info("local companion: not supported by its firmware: %s", ", ".join(unsupported))
        self.local.update(ts=ts, stats=stats, unsupported=unsupported, error=None)
        info = self.mc.self_info or {}
        await self._write(local_points(info.get("name") or "companion", info.get("public_key", ""),
                                       stats, lpp, ts))

    def location_next_due(self) -> Optional[float]:
        if not self.cfg.location_interval or self.mc is None:
            return None
        return self._location_last + self.cfg.location_interval

    async def poll_locations(self, force: bool = False) -> None:
        nd = self.location_next_due()
        if nd is None or (not force and nd > time.time()):
            return
        self._location_last = time.time()
        pts = advert_location_points(self.mc, self.cfg.nodes, self._advert_seen, self._location_last)
        log.debug("writing %d node locations", len(pts))
        await self._write(pts)

    def due(self, now: float, force_all: bool = False) -> list[NodeCfg]:
        # The node being updated is on the temporary OTA channel: polling it only fails.
        return [r for r in self.cfg.nodes
                if r.enabled and r.name not in self.rollout.busy_nodes and (force_all or r.name in self.force
                                  or self.states[r.name].next_due(r) <= now)]

    async def poll_due(self, force_all: bool = False) -> bool:
        """Poll the local companion and every node that is due.
        Returns False if the radio was unavailable."""
        due = self.due(time.time(), force_all)
        now = time.time()
        local_due = (self.cfg.local_interval > 0 and
                     (force_all or self._local_last + self.cfg.local_interval <= now))
        loc_due = (self.cfg.location_interval > 0 and
                   (force_all or self._location_last + self.cfg.location_interval <= now))
        if not due and not local_due and not loc_due:
            return True
        if not await self._ensure_companion():
            return False
        await self.poll_local(force=force_all)
        if self.mc is not None:
            await self.poll_locations(force=force_all)
        if self.mc is None:
            return False
        for rpt in due:
            if self.stopping or self._reconnect or (self._lend_req and not self._lend_req.done()):
                break
            if rpt not in self.cfg.nodes:     # removed/edited while we were busy
                continue
            self.force.discard(rpt.name)
            state = self.states[rpt.name]
            self.polling = rpt.name
            try:
                pts = await poll_node(self.mc, rpt, self.cfg, state)
            except Exception as e:  # noqa: BLE001 - radio trouble: reconnect later
                log.error("%s: poll failed: %s", rpt.name, e)
                state.last_result = {"ts": int(time.time()), "success": False, "error": f"poll failed: {e}"}
                state.last_poll = time.time() - state.interval(rpt) + self.RECONNECT_DELAY
                await self._disconnect()
                self.companion["error"] = str(e)
                self._next_connect = time.time() + self.RECONNECT_DELAY
                return False
            finally:
                self.polling = None
            await self._write(pts)
            self._save_state()
        return True

    OTA_PROBE_SECONDS = 60
    UPDATE_CHECK_GAP = 5.0        # seconds between two release checks, at least
    CONFIG_READ_GIVE_UP = 3       # settings in a row with no reply before a settings read stops
    OTA_PROBE_PORT = 9          # unused on the radio: a refusal proves it is up

    async def ota_probe_loop(self) -> None:
        """Whether the OTA radio is reachable, for the web UI. Its companion ports
        (5000-5002) take one client at a time and the updater needs them, and the service
        may not send ping, so it connects to an unused port: refused means the radio
        answered; a timeout or no route means it is unreachable."""
        while not self.stopping:
            host = self.cfg.rollout.ota_radio if self.cfg.rollout.enabled else ""
            if not host:
                self.ota_radio = {"ok": None, "ts": None, "error": None}
            else:
                try:
                    _, w = await asyncio.wait_for(asyncio.open_connection(host, self.OTA_PROBE_PORT), 3)
                    w.close()
                    ok, error = True, None
                except ConnectionRefusedError:
                    ok, error = True, None
                except asyncio.TimeoutError:
                    ok, error = False, "no answer"
                except OSError as e:
                    ok, error = False, e.strerror or str(e)
                if ok != self.ota_radio["ok"]:
                    log.info("OTA radio %s %s", host, "is reachable" if ok else f"is not reachable ({error})")
                self.ota_radio = {"ok": ok, "ts": time.time(), "error": error}
            await asyncio.sleep(self.OTA_PROBE_SECONDS)

    async def update_check_loop(self) -> None:
        """Release checks, apart from the main loop: they read the release server and run
        motatool but never use the radio, so a long poll or settings read doesn't hold up
        "Check now". One check at a time; a request made during one starts another right
        after it; two checks are at least UPDATE_CHECK_GAP apart whatever asks. After each
        check the main loop is woken to act on the results (auto-updates).
        A config reload during a check swaps self.updates and requests another check, so
        anything the old one wrote is redone."""
        while not self.stopping:
            due = self.updates.next_due() if self.cfg.updates.enabled else None
            wait = None if due is None else due - time.time()
            if not self._update_check_requested and (wait is None or wait > 0):
                try:
                    await asyncio.wait_for(self._update_check_event.wait(), wait)
                except asyncio.TimeoutError:
                    pass
            self._update_check_event.clear()
            if self.stopping:
                break
            try:
                await self.check_updates()
            except Exception:  # noqa: BLE001 - keep checking; the next one may work
                log.exception("release check failed")
            self.wake.set()
            await asyncio.sleep(self.UPDATE_CHECK_GAP)

    async def run(self) -> None:
        tasks = [asyncio.create_task(self.ota_probe_loop()), asyncio.create_task(self.radio_check_loop()),
                 asyncio.create_task(self.update_check_loop())]
        try:
            await self._run()
        finally:
            for t in tasks:
                t.cancel()

    async def _run(self) -> None:
        while not self.stopping:
            self.wake.clear()
            self.reload_if_changed()
            await self._service_lend()
            await self._ensure_companion()
            await self.maybe_advert()
            await self.service_cli_jobs()
            await self.service_forwarding_restore()
            await self.poll_due()
            self.service_auto_updates()
            if self.stopping:
                break
            now = time.time()
            enabled = [r for r in self.cfg.nodes if r.enabled]
            wake_at = min((self.states[r.name].next_due(r) for r in enabled), default=now + 3600)
            for nd in (self.local_next_due(), self.location_next_due(), self.advert_next_due(),
                       self.forwarding_next_due(), self.auto_next_due()):
                if nd is not None:
                    wake_at = min(wake_at, nd)
            if self.radio_lent:
                wake_at = now + 3600     # the update's end wakes us
            elif self.mc is None and self.cfg.companion_configured:
                wake_at = max(wake_at, self._next_connect) if enabled else self._next_connect
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=max(1.0, wake_at - now))
            except asyncio.TimeoutError:
                pass
        await self._disconnect()


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="config.toml")
    ap.add_argument("--once", action="store_true",
                    help="poll nodes that are due, then exit (for cron/systemd timers); no web UI")
    ap.add_argument("--force", action="store_true", help="with --once: poll every node even if not due")
    ap.add_argument("--dry-run", action="store_true", help="print line protocol instead of writing")
    ap.add_argument("--set-password", action="store_true",
                    help="set the web UI password (prompts, or reads one line from stdin)")
    ap.add_argument("--no-web", action="store_true", help="don't start the web UI")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logbuf = LogBuffer()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logbuf.setLevel(logging.INFO)
    logging.getLogger().addHandler(logbuf)

    if args.set_password:
        pw = getpass.getpass("New web UI password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        if len(pw) < 8:
            print("password must be at least 8 characters", file=sys.stderr)
            return 1
        raw = read_raw(args.config)
        raw.setdefault("web", {})["password_hash"] = hash_password(pw)
        write_raw(args.config, raw)
        print("web UI password updated")
        return 0

    try:
        col = Collector(args.config, dry_run=args.dry_run)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        log.error("cannot load config %s: %s", args.config, e)
        return 1

    if args.once:
        col.work_out_update_options = False
        if not col.due(time.time(), args.force):
            log.info("nothing due yet (use --force to poll anyway)")
        ok = await col.poll_due(force_all=args.force)
        await col.check_updates()
        if ok and col.cfg.advert_hours and await col._ensure_companion():
            await col.maybe_advert()
        await col._disconnect()
        return 0 if ok else 1

    runner = None
    if not args.no_web and col.cfg.web.get("enabled", True):
        import web
        runner = await web.start(col, logbuf)

    task = asyncio.create_task(col.run())

    def on_signal():
        col.stop()
        # Give an in-flight poll a moment to finish, then cancel it.
        asyncio.get_running_loop().call_later(5, task.cancel)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)
    try:
        await task
    except asyncio.CancelledError:
        log.info("stopped while polling")
        await col._disconnect()
    finally:
        if runner is not None:
            await runner.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
