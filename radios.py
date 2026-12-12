"""
The collector's radios and their roles, and whether a radio can send LoRa OTA updates.

Every radio is a MeshCore companion the collector reaches over USB, TCP or Bluetooth.
Exactly one has the "poll" role (it polls the nodes); at most one has the "ota" role
(it sends firmware updates). One radio may hold both: polling then pauses while an
update runs (meshcore_influx.py lends it to the updater).

    [[radios]]
    name = "Heltec V3"
    type = "tcp"            # serial | tcp | ble, with the [connection] fields of that type
    host = "192.168.1.60"
    port = 5000
    ota_host = ""           # USB radios: the IP address for updates (5001) and the console (5002)
    roles = ["poll", "ota"]

Configs from before [[radios]] keep [connection] (the polling radio) and the OTA radio in
[rollout] (ota_radio, connection, usb_port); `parse` builds the list from those.

Sending updates needs a Full Companion with the Hazelwood OTA firmware: control over USB
or TCP port 5000, the update stream on 5001 and its console on 5002. `check_ota` decides
from the settings alone where it can (Bluetooth, a TCP port other than 5000, USB without
an IP address), so it never opens other ports on a host that isn't one, and otherwise
reads the console: its banner names a Full Companion with the radio's public key, `ver`
answers, and a bare `tempradio` (a status query) shows temporary-radio support.
Port 5001 is never probed: a stray connection there could be taken for the seeder.
"""

import re
import socket
import time
from dataclasses import dataclass
from typing import Optional

ROLES = ("poll", "ota")
TYPES = ("serial", "tcp", "ble")
CONN_KEYS = ("type", "port", "baudrate", "host", "address", "pin")
KEYS = ("name", *CONN_KEYS, "ota_host", "roles")
# [rollout] keys that described the OTA radio before [[radios]]
LEGACY_ROLLOUT_KEYS = ("ota_radio", "connection", "usb_port")
CONTROL_PORT, CONSOLE_PORT = 5000, 5002
MAX_NAME = 40


@dataclass(frozen=True)
class Radio:
    name: str
    conn: dict                      # the [connection]-style fields: type, port, baudrate, host, address, pin
    ota_host: str = ""              # USB radios only
    roles: tuple = ()

    @property
    def type(self) -> str:
        return self.conn.get("type", "serial")

    @property
    def tcp_port(self) -> int:
        return int(self.conn.get("port") or CONTROL_PORT)

    @property
    def network_host(self) -> str:
        """Where its update stream and console are: the TCP host, or a USB radio's IP address."""
        return self.conn.get("host", "") if self.type == "tcp" else self.ota_host if self.type == "serial" else ""

    @property
    def configured(self) -> bool:
        return bool({"serial": self.conn.get("port"), "tcp": self.conn.get("host"),
                     "ble": self.conn.get("address")}.get(self.type))

    def summary(self) -> str:
        c = self.conn
        if self.type == "tcp":
            return f"TCP {c.get('host', '')}:{self.tcp_port}"
        if self.type == "ble":
            return f"Bluetooth {c.get('address', '')}"
        return f"USB {c.get('port', '')}" + (f" + IP {self.ota_host}" if self.ota_host else "")

    def signature(self) -> str:
        """Changes when anything the OTA check depends on changes."""
        return f"{self.summary()}|{self.network_host}"


def _radio(raw: dict, where: str) -> Radio:
    if unknown := set(raw) - set(KEYS):
        raise ValueError(f"{where}: unknown setting(s) {', '.join(sorted(unknown))}")
    name = str(raw.get("name", "")).strip()
    if not name or len(name) > MAX_NAME:
        raise ValueError(f"{where}: name must be 1-{MAX_NAME} characters")
    conn = {k: raw[k] for k in CONN_KEYS if k in raw and raw[k] not in ("", None)}
    conn.setdefault("type", "serial")
    if conn["type"] not in TYPES:
        raise ValueError(f"{where} ({name}): type must be serial, tcp or ble (got {conn['type']!r})")
    if conn["type"] == "tcp" and "port" in conn:
        try:
            if not 0 < int(conn["port"]) < 65536:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError(f"{where} ({name}): TCP port must be 1-65535") from None
    roles = tuple(dict.fromkeys(str(r) for r in raw.get("roles", [])))
    if bad := [r for r in roles if r not in ROLES]:
        raise ValueError(f"{where} ({name}): unknown role(s) {', '.join(bad)} (poll, ota)")
    ota_host = str(raw.get("ota_host", "") or "").strip()
    return Radio(name, conn, ota_host if conn["type"] == "serial" else "", roles)


def legacy(raw: dict) -> list[dict]:
    """[[radios]] entries for a config from before [[radios]]: [connection] polls, the
    [rollout] OTA radio sends updates; one radio with both roles if they are the same device."""
    out = []
    conn = {k: v for k, v in raw.get("connection", {}).items() if k in CONN_KEYS}
    if conn:
        out.append({"name": "Polling radio", **conn, "roles": ["poll"]})
    ro = raw.get("rollout", {})
    host = str(ro.get("ota_radio", "") or "")
    if not host:
        return out
    usb = ro.get("connection") == "usb"
    ota = ({"type": "serial", "port": ro.get("usb_port", ""), "ota_host": host} if usb
           else {"type": "tcp", "host": host, "port": CONTROL_PORT})
    same = conn and (
        (usb and conn.get("type", "serial") == "serial" and conn.get("port") == ota["port"]) or
        (not usb and conn.get("type") == "tcp" and conn.get("host") == host
         and int(conn.get("port") or CONTROL_PORT) == CONTROL_PORT))
    if same:
        out[0]["roles"].append("ota")
        if usb:
            out[0]["ota_host"] = host
    else:
        out.append({"name": "OTA radio", **ota, "roles": ["ota"]})
    return out


@dataclass(frozen=True)
class Radios:
    radios: tuple = ()

    @classmethod
    def parse(cls, raw: dict) -> "Radios":
        entries = raw["radios"] if "radios" in raw else legacy(raw)
        radios = tuple(_radio(r, f"[[radios]] #{i + 1}") for i, r in enumerate(entries))
        names = [r.name.lower() for r in radios]
        if len(names) != len(set(names)):
            raise ValueError("[[radios]]: names must be unique")
        for role, what in (("poll", "polls the nodes"), ("ota", "sends OTA updates")):
            holders = [r.name for r in radios if role in r.roles]
            if len(holders) > 1:
                raise ValueError(f"[[radios]]: only one radio {what} ({', '.join(holders)})")
        return cls(radios)

    def get(self, name: str) -> Optional[Radio]:
        return next((r for r in self.radios if r.name.lower() == name.lower()), None)

    def with_role(self, role: str) -> Optional[Radio]:
        return next((r for r in self.radios if role in r.roles), None)

    @property
    def poller(self) -> Optional[Radio]:
        return self.with_role("poll")

    @property
    def ota(self) -> Optional[Radio]:
        return self.with_role("ota")

    @property
    def shared(self) -> bool:
        """One radio polls and sends updates."""
        return self.ota is not None and self.ota is self.poller

    def rollout_fields(self) -> dict:
        """The OTA radio as [rollout] ota_radio/connection/usb_port (what rollout.py runs with)."""
        r = self.ota
        if r is None or r.type == "ble" or not r.network_host:
            return {"ota_radio": ""}
        if r.type == "serial":
            return {"ota_radio": r.ota_host, "connection": "usb", "usb_port": r.conn.get("port", "")}
        return {"ota_radio": r.conn["host"], "connection": "tcp"}


# ---------------------------------------------------------------- the OTA check

def static_reason(r: Radio) -> Optional[str]:
    """Why a radio can't send updates, decided from its settings alone (None: ask it)."""
    if r.type == "ble":
        return "Bluetooth radios can't send updates; connect it over USB or the network"
    if r.type == "tcp" and r.tcp_port != CONTROL_PORT:
        return (f"port {r.tcp_port} isn't a Full Companion's control port ({CONTROL_PORT}); "
                "virtual or shared companions can't send updates")
    if r.type == "serial" and not r.ota_host:
        return "needs its IP address: updates (5001) and its console (5002) go over the network"
    if not r.configured:
        return "its connection isn't set up"
    return None


def split_host(value: str, port: int) -> tuple[str, int]:
    """(host, port) from "host", "host:port", an IPv6 address, or "[IPv6]:port"."""
    value = value.strip()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        if rest and not rest.startswith(":"):
            raise ValueError(f"{value!r}: expected [address]:port")
        p = rest[1:] if rest else None
    elif value.count(":") == 1:
        host, p = value.split(":")
    else:                                   # a name, IPv4, or a bare IPv6 address
        host, p = value, None
    if p is None:
        return host, port
    if not p.isdigit() or not 0 < int(p) < 65536:
        raise ValueError(f"{value!r}: the port must be a number from 1 to 65535")
    return host, int(p)


def _until_prompt(c: socket.socket, what: str) -> bytes:
    buf = b""
    while b"\r\n> " not in buf:
        chunk = c.recv(512)
        if not chunk:
            raise ConnectionError(f"the console closed before its prompt ({what})")
        buf += chunk
    return buf


def _reply(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")
    m = re.search(r"(?:^|\r?\n)[ \t]*(?:->[ \t]*)?(.*?)\r?\n>[ \t]*$", text, re.S)
    return (m.group(1) if m else text).strip()


def console(addr: str, command: str, timeout: float = 30) -> str:
    """One command on a Full Companion's terminal (TCP 5002): wait for the prompt, send,
    read up to the next prompt."""
    host, port = split_host(addr, CONSOLE_PORT)
    with socket.create_connection((host, port), timeout=timeout) as c:
        _until_prompt(c, "banner")
        c.sendall(command.encode() + b"\r\n")
        out = b""
        while b"\r\n> " not in out:
            chunk = c.recv(512)
            if not chunk:
                break
            out += chunk
    return _reply(out)


def console_probe(host: str, timeout: float = 10) -> dict:
    """The console banner's identity and the answers to `ver` and bare `tempradio`
    (read-only), in one session. Raises OSError when it can't be reached."""
    with socket.create_connection((host, CONSOLE_PORT), timeout=timeout) as c:
        banner = _until_prompt(c, "banner").decode("utf-8", "replace")
        answers = {}
        for cmd in ("ver", "tempradio"):
            c.sendall(cmd.encode() + b"\r\n")
            answers[cmd] = _reply(_until_prompt(c, cmd))
    key = re.search(r"^\s*([0-9A-Fa-f]{64})\s*$", banner, re.M)
    return {"full_companion": "Full Companion Terminal" in banner,
            "pubkey": key.group(1).lower() if key else "", **answers}


def check_ota(r: Radio, pubkey: str = "") -> dict:
    """Blocking (run it in a thread). pubkey: the radio's key from its companion
    connection, when known, to prove the console belongs to the same radio.
    -> {"ota": "ok" | "no" | "unknown", "reason", "firmware", "pubkey", "checked", "sig"}"""
    out = {"ota": "no", "reason": "", "firmware": "", "pubkey": pubkey, "checked": time.time(),
           "sig": r.signature()}
    if reason := static_reason(r):
        return {**out, "reason": reason}
    host = r.network_host
    try:
        p = console_probe(host)
    except ConnectionRefusedError:
        return {**out, "reason": f"nothing answers on {host}:{CONSOLE_PORT}; sending updates needs a "
                                 "Full Companion with LoRa OTA firmware"}
    except (OSError, ConnectionError) as e:
        return {**out, "ota": "unknown", "reason": f"couldn't reach its console at {host}:{CONSOLE_PORT}: "
                                                   f"{getattr(e, 'strerror', None) or e or type(e).__name__}"}
    out["firmware"] = p.get("ver", "")
    if not p["full_companion"] or not p["pubkey"]:
        return {**out, "reason": f"{host}:{CONSOLE_PORT} isn't a Full Companion's console"}
    if pubkey and p["pubkey"] != pubkey.lower():
        return {**out, "reason": f"the console at {host} belongs to a different radio "
                                 f"({p['pubkey'][:8].upper()}, not {pubkey[:8].upper()})"}
    out["pubkey"] = p["pubkey"]
    if not re.search(r"v\d+\.\d+", p.get("ver", "")):
        return {**out, "reason": f"its console didn't answer `ver` ({p.get('ver') or 'no reply'})"}
    if not re.search(r"TempRadio (inactive|active|pending)", p.get("tempradio", ""), re.I):
        return {**out, "reason": "its firmware has no temporary-radio support (tempradio)"}
    return {**out, "ota": "ok", "reason": ""}
