"""
A repeater's own settings, read and written over the mesh through its CLI.

The catalogue below mirrors the firmware's `get <key>` / `set <key> <value>` settings
(https://github.com/meshcore-dev/MeshCore/blob/main/docs/cli_commands.md). Each entry knows
how to read it, how to write it, what the value means and how to check one the user typed.

Nothing here talks to a radio: the collector runs these commands through its companion
(meshcore_influx.Collector.node_cli) and files the reply of each one, so the web UI can show
the settings as they were when they were last read.

A setting this firmware doesn't have answers `??: <key>` (older firmware) or `Error:
unsupported` (no such hardware); it is kept, marked unsupported, and hidden in the UI. A
setting the board lacks (a bridge, GPS, an ADC multiplier) answers the same way.

The admin password is deliberately not here (it is what this collector logs in with), nor
is `prv.key` (serial only, and it is the node's identity).
"""

import re
from dataclasses import dataclass
from typing import Any, Optional

MASK = "__unchanged__"       # a secret as the web UI gets it (web.SECRET)
MAX_REPLY = 200              # what we keep of a reply, for the UI and the export
MAX_TEXT = 120

# Replies that mean "this node has no such setting" rather than a value or a refusal.
UNSUPPORTED = ("unsupported", "not supported", "can't find", "no extra sf", "unknown config")
# A refusal starts with one of these.
BAD_PREFIXES = ("error", "(err", "err:", "err -", "err-", "invalid", "unknown", "null",
                "no reply", "can't", "cannot")


@dataclass(frozen=True)
class Option:
    key: str                     # the CLI name; also the API path and the export key
    label: str
    group: str
    kind: str = "text"           # one of KINDS
    help: str = ""
    get_cmd: str = ""            # default: "get <key>"
    set_cmd: str = ""            # default: "set <key> {value}"; "" = read-only here
    choices: tuple = ()
    lo: Optional[float] = None
    hi: Optional[float] = None
    zero_ok: bool = False        # 0 means "off" even when lo is above it
    prefix: str = ""             # a fixed lead-in in the reply, dropped from the value
    max_len: int = MAX_TEXT
    forbid: str = ""             # characters the setting refuses

    def cmd_get(self) -> str:
        return self.get_cmd or f"get {self.key}"

    def cmd_set(self, value: Any) -> str:
        return (self.set_cmd or f"set {self.key} {{value}}").format(value=cli_value(self, value))


_IDENT = "Identity"
_SYS, _RADIO, _ROUTE, _ADV, _BRIDGE, _GPS, _REGION = (
    "System", "Radio", "Routing", "Advertising", "Bridge", "GPS", "Regions")

# Every setting, in the order the UI shows them. The order of a group's entries is the
# order of its rows.
OPTIONS = (
    # ---- identity, which is mostly read-only ----
    Option("name", "Name", _IDENT, "text", "Advertised name; 23 bytes when the node sends a location.",
           max_len=31, forbid="[]\\:,?*", set_cmd="set name {value}"),
    Option("role", "Role", _IDENT, "readonly", "What this firmware runs as (repeater, room server, …)."),
    Option("ver", "Firmware", _IDENT, "readonly", "Version and build date, e.g. v1.14.1 (Build: …).",
           get_cmd="ver"),
    Option("board", "Hardware", _IDENT, "readonly", "The board's manufacturer and model.", get_cmd="board"),
    Option("public.key", "Public key", _IDENT, "readonly", "This node's identity on the mesh."),
    Option("lat", "Latitude", _IDENT, "float", "Decimal degrees; 0 when the node has no location.",
           lo=-90, hi=90, set_cmd="set lat {value}"),
    Option("lon", "Longitude", _IDENT, "float", "Decimal degrees; 0 when the node has no location.",
           lo=-180, hi=180, set_cmd="set lon {value}"),
    Option("owner.info", "Owner info", _IDENT, "text",
           "Shown to anyone who asks. Use | for a line break.", max_len=100,
           set_cmd="set owner.info {value}"),
    Option("guest.password", "Guest password", _IDENT, "secret",
           "What this collector and other guests log in with; changing it means the node's "
           "entry here needs the new password too.", max_len=15,
           set_cmd="set guest.password {value}"),

    # ---- system ----
    Option("adc.multiplier", "Battery ADC multiplier", _SYS, "float",
           "Fine-tunes the reported battery voltage; 0 = the board's own value.",
           lo=0, hi=10, set_cmd="set adc.multiplier {value}"),
    Option("powersaving", "Power saving", _SYS, "bool",
           "Sleep between transmissions. Only some boards support it.", get_cmd="powersaving",
           set_cmd="powersaving {value}"),

    # ---- radio ----
    Option("radio", "Radio settings", _RADIO, "radio",
           "Frequency, bandwidth, spreading factor and coding rate. Takes effect after a reboot.",
           set_cmd="set radio {value}"),
    Option("freq", "Frequency (MHz)", _RADIO, "readonly",
           "Change it with the radio settings; writing the frequency alone is serial-only."),
    Option("tx", "Transmit power (dBm)", _RADIO, "int",
           "The LoRa chip's power; a board with an amplifier adds to it. Stay inside your "
           "country's limits.", lo=1, hi=22, set_cmd="set tx {value}"),
    Option("radio.rxgain", "Boosted receive gain", _RADIO, "bool",
           "SX12xx/LR1110 boosted gain mode (firmware 1.14.1+).", set_cmd="set radio.rxgain {value}"),

    # ---- routing ----
    Option("repeat", "Forwarding (repeat)", _ROUTE, "bool",
           "Off stops relaying other nodes' packets; logins still work. A relay with this off "
           "drops everything routed through it.", set_cmd="set repeat {value}"),
    Option("path.hash.mode", "Path hash size", _ROUTE, "int",
           "0 = 1 byte, 1 = 2 bytes, 2 = 3 bytes per hop (firmware 1.14+). Larger needs every "
           "repeater in the mesh to run 1.14 or newer.", lo=0, hi=2,
           set_cmd="set path.hash.mode {value}"),
    Option("loop.detect", "Loop detection", _ROUTE, "enum",
           "How many times a repeater's own hash in a path means a loop (firmware 1.14+).",
           choices=("off", "minimal", "moderate", "strict"), set_cmd="set loop.detect {value}"),
    Option("txdelay", "Flood retransmit delay", _ROUTE, "float",
           "Scales the random wait before forwarding a flood packet; 0 disables it.",
           lo=0, hi=2, set_cmd="set txdelay {value}"),
    Option("direct.txdelay", "Direct retransmit delay", _ROUTE, "float",
           "The same random wait for routed (non-flood) traffic.", lo=0, hi=2,
           set_cmd="set direct.txdelay {value}"),
    Option("rxdelay", "Receive delay", _ROUTE, "float",
           "Holds weak flood packets back so strong paths forward first (experimental).",
           lo=0, hi=20, set_cmd="set rxdelay {value}"),
    Option("dutycycle", "Duty cycle (%)", _ROUTE, "float",
           "Airtime limit; 50 = the default, 100 = no limit (firmware 1.15+).",
           lo=1, hi=100, set_cmd="set dutycycle {value}"),
    Option("af", "Airtime factor", _ROUTE, "float",
           "The older duty-cycle setting (before firmware 1.15): 1 ≈ 50%, 9 ≈ 10%.",
           lo=0, hi=9, set_cmd="set af {value}"),
    Option("int.thresh", "Interference threshold", _ROUTE, "int",
           "Local noise threshold for deferring transmissions.",
           lo=-128, hi=255, set_cmd="set int.thresh {value}"),
    Option("cad", "Channel activity detection", _ROUTE, "bool",
           "Scan for a busy channel in hardware before transmitting.",
           set_cmd="set cad {value}"),
    Option("agc.reset.interval", "AGC reset interval (s)", _ROUTE, "int",
           "Resets the radio's automatic gain control every N seconds; 0 = off.",
           lo=0, hi=1020, set_cmd="set agc.reset.interval {value}"),
    Option("multi.acks", "Multi-acks", _ROUTE, "int", "0 = off, 1 = on.",
           lo=0, hi=1, set_cmd="set multi.acks {value}"),
    Option("flood.max", "Maximum flood hops", _ROUTE, "int", "Hop limit for flood packets.",
           lo=0, hi=64, set_cmd="set flood.max {value}"),
    Option("flood.max.unscoped", "Maximum unscoped hops", _ROUTE, "int",
           "Hop limit for flood packets with no region. 255 means it follows the flood limit.",
           lo=0, hi=255, set_cmd="set flood.max.unscoped {value}"),
    Option("flood.max.advert", "Maximum advert hops", _ROUTE, "int",
           "Hop limit for flooded adverts.", lo=0, hi=64, set_cmd="set flood.max.advert {value}"),

    # ---- advertising ----
    Option("advert.interval", "Zero-hop advert interval (min)", _ADV, "int",
           "Local advert every N minutes, rounded to an even number; 0 = off.",
           lo=2, hi=240, zero_ok=True, set_cmd="set advert.interval {value}"),
    Option("flood.advert.interval", "Flood advert interval (h)", _ADV, "int",
           "Mesh-wide advert every N hours; 0 = off.", lo=3, hi=168, zero_ok=True,
           set_cmd="set flood.advert.interval {value}"),

    # ---- bridge ----
    Option("bridge.type", "Bridge type", _BRIDGE, "readonly", "rs232, espnow or none."),
    Option("bridge.enabled", "Bridge enabled", _BRIDGE, "bool", "Bridge this node to another medium.",
           set_cmd="set bridge.enabled {value}"),
    Option("bridge.delay", "Bridge delay (ms)", _BRIDGE, "int", "Delay added to bridged packets.",
           lo=0, hi=10000, set_cmd="set bridge.delay {value}"),
    Option("bridge.source", "Bridge source", _BRIDGE, "enum",
           "Bridge what the node receives (logRx) or what it sends (logTx).",
           choices=("logRx", "logTx"), set_cmd="set bridge.source {value}"),
    Option("bridge.baud", "Bridge baud rate", _BRIDGE, "enum", "RS-232 bridge speed.",
           choices=("9600", "19200", "38400", "57600", "115200"), set_cmd="set bridge.baud {value}"),
    Option("bridge.channel", "Bridge channel", _BRIDGE, "int", "ESP-NOW channel, 1-14.",
           lo=1, hi=14, set_cmd="set bridge.channel {value}"),
    Option("bridge.secret", "Bridge secret", _BRIDGE, "secret", "ESP-NOW bridge secret.",
           max_len=15, set_cmd="set bridge.secret {value}"),

    # ---- GPS ----
    Option("gps", "GPS", _GPS, "bool", "GPS hardware on or off; only when it is compiled in.",
           get_cmd="gps", set_cmd="gps {value}"),
    Option("gps.advert", "GPS advert location", _GPS, "enum",
           "none = no location in adverts, share = the GPS fix, prefs = the node's latitude and "
           "longitude.", choices=("none", "share", "prefs"), get_cmd="gps advert",
           set_cmd="gps advert {value}"),

    # ---- regions (firmware 1.10+) ----
    Option("region.home", "Home region", _REGION, "text",
           "The region this node belongs to; * is the wildcard.", get_cmd="region home",
           set_cmd="region home {value}", prefix="home is", max_len=40),
    Option("region.default", "Default scope region", _REGION, "text",
           "The scope this node sends without being told; <null> clears it.",
           get_cmd="region default", set_cmd="region default {value}", prefix="default scope is",
           max_len=40),
)
BY_KEY = {o.key: o for o in OPTIONS}


def get(key: str) -> Option:
    opt = BY_KEY.get(key)
    if opt is None:
        raise ValueError(f"unknown setting {key!r}")
    return opt


# ---------------------------------------------------------------- reading

def _clean_reply(reply: Optional[str]) -> str:
    """'> off' -> 'off'; the raw text kept to at most MAX_REPLY characters."""
    text = (reply or "").strip()
    if text.startswith(">"):
        text = text[1:].strip()
    return text[:MAX_REPLY]


def _refusal(text: str) -> str:
    """Why a reply is not a value ("" when it is one)."""
    low = text.lower()
    if any(word in low for word in UNSUPPORTED):
        return text
    if low.startswith(BAD_PREFIXES):
        return text
    return ""


def parse(opt: Option, reply: Optional[str]) -> dict:
    """One option's reply -> {"v": value, "raw": text, "err": why, "unsupported": bool}."""
    entry = {"v": None, "raw": "", "err": "", "unsupported": False}
    if reply is None:
        return {**entry, "err": "no reply"}
    text = _clean_reply(reply)
    entry["raw"] = text
    low = text.lower()
    if text.startswith("??:") or "unsupported" in low or "not supported" in low or \
            "can't find" in low or "no extra sf" in low:
        return {**entry, "unsupported": True}
    if bad := _refusal(text):
        return {**entry, "err": bad}
    if opt.prefix and low.startswith(opt.prefix):
        text = text[len(opt.prefix):].strip()
    if opt.kind == "bool":
        if low.startswith("on") or text == "1":
            return {**entry, "v": True}
        if low.startswith("off") or text == "0":
            return {**entry, "v": False}
        return {**entry, "err": f"unexpected reply: {text or 'empty'}"}
    if opt.kind == "int":
        m = re.search(r"-?\d+", text)
        return {**entry, "v": int(m.group(0))} if m else {**entry, "err": "no number in the reply"}
    if opt.kind == "float":
        m = re.search(r"-?\d+(?:\.\d+)?", text)
        return {**entry, "v": float(m.group(0))} if m else {**entry, "err": "no number in the reply"}
    if opt.kind == "enum":
        for c in opt.choices:
            if text.lower() == c.lower():
                return {**entry, "v": c}
        return {**entry, "err": f"unexpected reply: {text or 'empty'}"}
    if opt.kind == "radio":
        nums = re.findall(r"-?\d+(?:\.\d+)?", text)
        if len(nums) < 4:
            return {**entry, "err": "expected frequency,bandwidth,sf,cr"}
        return {**entry, "v": {"freq": float(nums[0]), "bw": float(nums[1]),
                               "sf": int(float(nums[2])), "cr": int(float(nums[3]))}}
    return {**entry, "v": text}          # text, secret, readonly


def view(opt: Option, entry: Optional[dict]) -> dict:
    """One option for the web UI: what it is, and what the node said last time."""
    e = entry or {}
    v = e.get("v")
    if opt.kind == "secret" and v:
        v = MASK
    return {"key": opt.key, "label": opt.label, "group": opt.group, "kind": opt.kind,
            "help": opt.help, "choices": list(opt.choices), "lo": opt.lo, "hi": opt.hi,
            "max_len": opt.max_len, "writable": bool(opt.set_cmd), "masked": v == MASK,
            "value": v, "raw": e.get("raw", ""), "error": e.get("err", ""),
            "unsupported": bool(e.get("unsupported"))}


# ---------------------------------------------------------------- writing

def _number(opt: Option, value: Any, as_int: bool) -> Any:
    try:
        n = int(value) if as_int else float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{opt.label}: {value!r} is not a number") from None
    if opt.lo is not None and n < opt.lo and not (opt.zero_ok and n == 0):
        raise ValueError(f"{opt.label}: must be {opt.lo:g} or more{_range_hint(opt)}")
    if opt.hi is not None and n > opt.hi:
        raise ValueError(f"{opt.label}: must be {opt.hi:g} or less{_range_hint(opt)}")
    return n


def _range_hint(opt: Option) -> str:
    if opt.lo is None or opt.hi is None:
        return ""
    rng = f"{opt.lo:g}-{opt.hi:g}"
    return f" (0 = off, or {rng})" if opt.zero_ok else f" ({rng})"


def clean(opt: Option, value: Any) -> Any:
    """A value from the UI, checked and typed. Raises ValueError with a message for the UI."""
    if not opt.set_cmd:
        raise ValueError(f"{opt.label} can only be read here")
    if opt.kind == "bool":
        if isinstance(value, bool):
            return value
        t = str(value).strip().lower()
        if t in ("on", "true", "1", "yes"):
            return True
        if t in ("off", "false", "0", "no"):
            return False
        raise ValueError(f"{opt.label}: choose on or off")
    if opt.kind == "int":
        return _number(opt, value, True)
    if opt.kind == "float":
        return _number(opt, value, False)
    if opt.kind == "enum":
        for c in opt.choices:
            if str(value).strip().lower() == c.lower():
                return c
        raise ValueError(f"{opt.label}: choose {', '.join(opt.choices)}")
    if opt.kind == "radio":
        if isinstance(value, dict):
            parts = [value.get(k) for k in ("freq", "bw", "sf", "cr")]
        else:
            parts = str(value).split(",")
        if len(parts) != 4 or any(p in (None, "") for p in parts):
            raise ValueError(f"{opt.label}: give frequency,bandwidth,sf,cr")
        freq = _number(Option(opt.key, f"{opt.label} frequency", opt.group, "float", lo=150, hi=2500), parts[0], False)
        bw = _number(Option(opt.key, f"{opt.label} bandwidth", opt.group, "float", lo=7, hi=500), parts[1], False)
        sf = _number(Option(opt.key, f"{opt.label} spreading factor", opt.group, "int", lo=5, hi=12), parts[2], True)
        cr = _number(Option(opt.key, f"{opt.label} coding rate", opt.group, "int", lo=5, hi=8), parts[3], True)
        return {"freq": freq, "bw": bw, "sf": sf, "cr": cr}
    s = str(value).strip()
    if "\r" in s or "\n" in s:
        raise ValueError(f"{opt.label}: must be one line")
    if opt.forbid and any(c in opt.forbid for c in s):
        raise ValueError(f"{opt.label}: can't contain any of {' '.join(opt.forbid)}")
    if len(s) > opt.max_len:
        raise ValueError(f"{opt.label}: at most {opt.max_len} characters")
    return s


def cli_value(opt: Option, value: Any) -> str:
    """The value as the repeater's CLI wants it."""
    if opt.kind == "bool":
        return "on" if value else "off"
    if opt.kind == "radio":
        return f"{value['freq']:g},{value['bw']:g},{int(value['sf'])},{int(value['cr'])}"
    if opt.kind == "float":
        return f"{float(value):g}"
    return str(value)


def problem(reply: Optional[str]) -> str:
    """The node's complaint in a reply to a set command ("" when it looks fine)."""
    if reply is None:
        return "no reply"
    text = _clean_reply(reply)
    if not text:
        return "empty reply"
    if text.startswith("??:"):
        return text
    return _refusal(text)


def same(opt: Option, wanted: Any, entry: dict) -> bool:
    """Does what the node reports back match what we asked for?"""
    got = entry.get("v")
    if entry.get("err") or got is None:
        return False
    if opt.kind in ("int", "float"):
        try:
            return abs(float(got) - float(wanted)) < 1e-9
        except (TypeError, ValueError):
            return False
    if opt.kind == "radio":
        return all(abs(float(got[k]) - float(wanted[k])) < 1e-6 for k in ("freq", "bw", "sf", "cr"))
    return got == wanted
