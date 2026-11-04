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

Firmware variants: some builds (Keymind's Cascade, for one) add settings of their own. A node
names its firmware in the collector's config (`firmware = "keymind"`) and the variant's extras
join the catalogue for it; `extra_settings` names anything else the build has, which is then
read and written as plain text. The node answers `??: <key>` for a setting it doesn't have, so
a candidate list can afford to be generous: what isn't there is marked unsupported and hidden.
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

# ---------------------------------------------------------------- firmware variants
# A firmware fork adds settings of its own on top of the stock catalogue. The node says which
# ones it really has (`??: <key>` for the rest), so a candidate list that is a little generous
# is safe: what isn't there is marked unsupported and hidden in the UI.

_RADIO2, _RETRY, _BATT, _ACCESS, _ALERTS = (
    "Radio 2", "Retries and clock", "Battery forwarding", "Access", "Alerts")
EXTRA_GROUP = "Extra commands"


@dataclass(frozen=True)
class Variant:
    id: str
    label: str
    help: str = ""
    options: tuple = ()


# Keymind's "Cascade" builds: a second LoRa profile, retry budgets, mesh clock correction,
# battery-aware forwarding, guest access and channel alerts. Names and ranges from the
# firmware's own CLI docs; anything a build lacks answers "??: <key>" and stays hidden.
KEYMIND = (
    Option("radio2", "Second radio profile", _RADIO2, "text",
           "A preset name, or freq,bw,sf,cr,rx|rxtx; off disables it. The node moves between "
           "its two profiles, so relayed packets stay on the profile they arrived on.",
           set_cmd="set radio2 {value}", max_len=60),
    Option("radio2.cross", "Relay across both profiles", _RADIO2, "bool",
           "Also copy packets to the other profile instead of keeping each on its own.",
           set_cmd="set radio2.cross {value}"),
    Option("tx.reply", "Profile for replies", _RADIO2, "enum",
           "Which profile the node uses when it answers.", choices=("radio", "radio2", "auto", "off"),
           set_cmd="set tx.reply {value}"),
    Option("radio2.status", "Second profile counters", _RADIO2, "readonly",
           "Packets per profile, switches and measured switch time.", get_cmd="get radio2.status"),
    Option("flood.retry.count", "Flood retry attempts", _RETRY, "int",
           "Retries after the original flood send; 0 turns flood retry off.", lo=0, hi=15,
           set_cmd="set flood.retry.count {value}"),
    Option("direct.retry.count", "Direct retry attempts", _RETRY, "int",
           "Retries after the original direct send; text messages keep their own, longer budget.",
           lo=1, hi=15, set_cmd="set direct.retry.count {value}"),
    Option("retry.preset", "Retry preset", _RETRY, "text",
           "A named bundle of retry settings for the whole node.", set_cmd="set retry.preset {value}",
           max_len=30),
    Option("clock.sync.mesh", "Time from the mesh", _RETRY, "bool",
           "Estimate the clock from neighbours' adverts after a restart.",
           set_cmd="set clock.sync.mesh {value}"),
    Option("clock.sync.mesh.edge", "Time from the mesh at the edge", _RETRY, "bool",
           "The same correction for nodes at the edge of the mesh.", set_cmd="set clock.sync.mesh.edge {value}"),
    Option("clock.sync.internet", "Time from the internet", _RETRY, "bool",
           "Use NTP where the board has a network connection.", set_cmd="set clock.sync.internet {value}"),
    Option("clock.sync.drift", "Clock correction window (s)", _RETRY, "int",
           "How far the clock may be corrected in one go.", lo=30, hi=86400,
           set_cmd="set clock.sync.drift {value}"),
    Option("clock.sync.samples", "Clock samples", _RETRY, "int",
           "How many observations the estimate uses.", lo=3, hi=16,
           set_cmd="set clock.sync.samples {value}"),
    Option("recent.repeater", "Recent repeater prefixes", _RETRY, "readonly",
           "Prefixes heard recently, and their weights (page them with recent.repeaters).",
           get_cmd="get recent.repeater"),
    Option("repeat.battery", "Pause repeat on low battery", _BATT, "text",
           "off, on, or a percentage: stop relaying direct traffic below it.",
           set_cmd="set repeat.battery {value}", max_len=8),
    Option("flood.battery", "Pause flood on low battery", _BATT, "text",
           "off, on, or a percentage: stop relaying floods below it.",
           set_cmd="set flood.battery {value}", max_len=8),
    Option("battery.forward", "Battery and forwarding", _BATT, "readonly",
           "Battery voltage and what that allows: battery=55% mv=3660 repeat=allowed flood=allowed.",
           get_cmd="get battery.forward"),
    Option("battery.empty", "Battery empty (mV)", _BATT, "int",
           "The voltage the node treats as 0 % when it works out a percentage.", lo=2000, hi=5000,
           set_cmd="set battery.empty {value}"),
    Option("battery.full", "Battery full (mV)", _BATT, "int",
           "The voltage the node treats as 100 %.", lo=2000, hi=5000,
           set_cmd="set battery.full {value}"),
    Option("battery.cutoff", "Low-voltage cutoff", _BATT, "text",
           "off, or a voltage in mV below which forwarding stops (three strikes before it does).",
           set_cmd="set battery.cutoff {value}", max_len=8),
    Option("guest", "Guest logins", _ACCESS, "bool",
           "Allow guests on the guest password (off means only the admin password works).",
           set_cmd="set guest {value}"),
    Option("guests", "Guest sessions", _ACCESS, "readonly",
           "Keys logged in as guests right now.", get_cmd="get guests"),
    Option("logins", "Recent logins", _ACCESS, "readonly",
           "The last keys that tried to log in, newest first.", get_cmd="get logins"),
    Option("telemetry.access", "Telemetry access", _ACCESS, "enum",
           "all = anyone who asks, acl = only keys on the node's list.",
           choices=("all", "acl"), set_cmd="set telemetry.access {value}"),
    Option("alerts", "Channel alerts", _ALERTS, "bool",
           "Send low battery, shutdown and restart notices to a channel.",
           set_cmd="set alerts {value}"),
    Option("alert.channel", "Alert channel", _ALERTS, "text",
           "The channel name alerts go to, e.g. #alerts.", set_cmd="set alert.channel {value}",
           max_len=30),
)

VARIANTS = (
    Variant("", "Stock MeshCore", "The settings in the upstream MeshCore repeater firmware."),
    Variant("keymind", "Keymind Cascade (1.18+)",
            "Cascade adds a second radio profile, retry budgets, clock correction from the mesh, "
            "battery-aware forwarding, guest access and channel alerts.", KEYMIND),
)
VARIANTS_BY_ID = {v.id: v for v in VARIANTS}
EXTRA_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def variant(firmware: str = "") -> Variant:
    v = VARIANTS_BY_ID.get(firmware or "")
    if v is None:
        known = ", ".join(repr(x.id) for x in VARIANTS if x.id)
        raise ValueError(f"unknown firmware {firmware!r} (use {known}, or blank for stock MeshCore)")
    return v


def extra_keys(keys) -> tuple:
    """The user's own extra settings: CLI names, checked and de-duplicated, in order."""
    out = []
    for key in keys or ():
        k = str(key).strip()
        if not k:
            continue
        if not EXTRA_KEY.match(k):
            raise ValueError(f"extra setting {k!r}: use letters, digits, dots, dashes or underscores")
        if k not in out:
            out.append(k)
    return tuple(out)


def options_for(firmware: str = "", extra=()) -> tuple:
    """The stock catalogue, the variant's extras, then any settings the user named."""
    out = list(OPTIONS)
    seen = set(BY_KEY)
    for o in variant(firmware).options:
        if o.key not in seen:
            out.append(o)
            seen.add(o.key)
    for key in extra_keys(extra):
        if key not in seen:
            out.append(Option(key, key, EXTRA_GROUP, "text",
                              f"One of this node's extra settings: read with `get {key}`, written "
                              f"as `set {key} <value>`. Its reply is shown as it comes back.",
                              get_cmd=f"get {key}", set_cmd=f"set {key} {{value}}", max_len=60))
            seen.add(key)
    return tuple(out)


def lookup(key: str, firmware: str = "", extra=()) -> Option:
    for o in options_for(firmware, extra):
        if o.key == key:
            return o
    raise ValueError(f"unknown setting {key!r}")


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
