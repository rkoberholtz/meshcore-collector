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

import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

log = logging.getLogger("meshcore_influx.nodeconfig")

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
    roundtrip: bool = True       # false when the reply is a listing, so no `set` can restore it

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

_RADIO2, _RETRY, _BATT, _ACCESS = (
    "Radio 2", "Retries and clock", "Battery forwarding", "Access")
_POWER = "Operating hours"
_BEACON = "Beacons"
_RADIOX = "Radio extras"
_SYS = "Watchdogs and reboots"
_ROUTEX = "Routing extras"
_MQTT = "MQTT"
_RS232 = "RS232 bridge"
_WEBUI = "Web UI (ESP32)"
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
    Option("radio2.timing", "Second profile switching", _RADIO2, "readonly",
           "Measured switching cost between the two profiles, and the tunings that set it.",
           get_cmd="get radio2.timing"),
    # Radio features the fork added on top of stock MeshCore, on the single-profile node.
    Option("radio.timing", "Radio timing", _RADIOX, "readonly",
           "Profile and timing diagnostics for the primary radio.", get_cmd="get radio.timing"),
    Option("radio.preamble", "LoRa preamble length", _RADIOX, "readonly",
           "How many preamble symbols the primary profile sends; set it as the fifth field of "
           "`set radio`, or `auto` to let the firmware choose.", get_cmd="get radio.preamble"),
    Option("radio.fem.rxgain", "FEM receive gain", _RADIOX, "bool",
           "On boards with a front-end module, use its low-noise amplifier on receive.",
           set_cmd="set radio.fem.rxgain {value}"),
    Option("radio.fem.txgain", "FEM transmit gain", _RADIOX, "bool",
           "On boards with a front-end module, use its power amplifier on transmit.",
           set_cmd="set radio.fem.txgain {value}"),
    Option("radio.rxps", "RX duty-cycle saving", _RADIOX, "text",
           "`off`, `on`, or rx_us,sleep_us,level: sleep between receive windows. Radios without "
           "the feature take it in software, at some cost in heard packets.",
           set_cmd="set radio.rxps {value}", max_len=40),
    Option("radio.rxps.config", "RX duty-cycle config", _RADIOX, "readonly",
           "The full duty-cycle configuration as the firmware has it.", get_cmd="get radio.rxps.config"),
    Option("radio.rxps.status", "RX duty-cycle counters", _RADIOX, "readonly",
           "Window timings and how often the radio was asleep.", get_cmd="get radio.rxps.status"),
    Option("radio.rxps.rfrx_disabled", "Duty cycle turned off RX", _RADIOX, "bool",
           "Whether duty-cycle saving has been switched off because of missed packets.",
           set_cmd="set radio.rxps.rfrx_disabled {value}"),
    Option("rxps.wd", "Duty-cycle watchdog", _RADIOX, "readonly",
           "The watchdog that turns duty-cycle saving back off when packets are missed.",
           get_cmd="get rxps.wd"),
    Option("preset", "Named radio presets", _RADIOX, "readonly",
           "The saved radio presets and the active slot (`get preset <slot>` lists one). Add, "
           "load and delete them with extra settings: `add preset <name> <slot> <radio>`, "
           "`load preset <slot>`, `del preset <slot>`.", get_cmd="get preset"),
    Option("flood.retry.count", "Flood retry attempts", _RETRY, "int",
           "Retries after the original flood send; 0 turns flood retry off.", lo=0, hi=15,
           set_cmd="set flood.retry.count {value}"),
    Option("flood.retry.path", "Flood retry path gate", _RETRY, "text",
           "`off`, or the longest path (0-63 hashes) still eligible for a retry: short paths are "
           "cheap to resend, long ones clog the mesh.",
           set_cmd="set flood.retry.path {value}", max_len=4),
    Option("flood.retry.group.path", "Group-data path gate", _RETRY, "text",
           "The same limit for flood group-data packets: `off`, or 0-63.", set_cmd="set flood.retry.group.path {value}",
           max_len=4),
    Option("flood.retry.advert", "Retry adverts", _RETRY, "bool",
           "Resend floods that carry a node advert (off by default: adverts are already periodic).",
           set_cmd="set flood.retry.advert {value}"),
    Option("flood.retry.prefixes", "Always-retry prefixes", _RETRY, "text",
           "Up to 8 path hash prefixes, comma-separated, that are retried whatever the gates say.",
           set_cmd="set flood.retry.prefixes {value}", max_len=60),
    Option("flood.retry.bridge", "Retry across the bridge", _RETRY, "bool",
           "Let retries cross the bridge to the other mesh.", set_cmd="set flood.retry.bridge {value}"),
    Option("flood.retry.bucket", "Retry buckets", _RETRY, "text",
           "`<bucket 1-6> <prefixes>`: per-bucket prefix lists, up to 17 each "
           "(`1 a1b2c3,a4b5c6`; `1 none` clears one). The readback is a listing, so it is kept "
           "out of the export's restore commands.", set_cmd="set flood.retry.bucket {value}",
           max_len=90, roundtrip=False),
    Option("direct.retry.count", "Direct retry attempts", _RETRY, "int",
           "Retries after the original direct send; text messages keep their own, longer budget.",
           lo=1, hi=15, set_cmd="set direct.retry.count {value}"),
    Option("direct.retry", "Direct retry", _RETRY, "bool",
           "Resend direct-routed packets when the downstream echo isn't heard (on by default).",
           set_cmd="set direct.retry {value}"),
    Option("direct.retry.heard", "Retry only unheard", _RETRY, "bool",
           "Use the recent repeater table as the gate: prefixes heard recently below the SNR "
           "margin are skipped. Repeater-only.", set_cmd="set direct.retry.heard {value}"),
    Option("direct.retry.base", "First direct retry (ms)", _RETRY, "int",
           "How long to wait before the first direct retry, 10-5000 ms.",
           lo=10, hi=5000, set_cmd="set direct.retry.base {value}"),
    Option("direct.retry.step", "Extra wait per retry (ms)", _RETRY, "int",
           "Added to each subsequent retry's wait, 0-5000 ms.",
           lo=0, hi=5000, set_cmd="set direct.retry.step {value}"),
    Option("direct.retry.margin", "Retry SNR margin (dB)", _RETRY, "float",
           "How far above the receive floor a neighbour must be before a retry is considered "
           "unnecessary, 0-40 dB.", lo=0, hi=40, set_cmd="set direct.retry.margin {value}"),
    Option("direct.retry.cr", "Retry coding rate ladder", _RETRY, "text",
           "`on`, `off`, or four SNRs (cr4_min,cr5_min,cr7_min,cr8_max) that pick the coding rate "
           "used for each retry, e.g. `10,7.5,2.5,2.5`.", set_cmd="set direct.retry.cr {value}",
           max_len=30),
    Option("retry.preset", "Retry preset", _RETRY, "text",
           "`infra`, `rooftop` or `mobile`: a bundle of direct and flood retry settings for the "
           "whole node. Change any of the individual retry values and it reports `custom`.",
           set_cmd="set retry.preset {value}", max_len=30),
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
    Option("clock.sync.status", "Clock correction status", _RETRY, "readonly",
           "What the estimator has measured: offset, drift and how many samples it keeps.",
           get_cmd="get clock.sync.status"),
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
    Option("battery.profile", "Battery chemistry", _BATT, "enum",
           "liion (3000-4200 mV), lifepo4 (2700-3550 mV, 2900 mV boot lock, 2700 mV cutoff) or "
           "custom. This changes no charger: a 4.2 V Li-ion charger will still ruin a LiFePO4 cell.",
           choices=("liion", "lifepo4", "custom"), set_cmd="set battery.profile {value}"),
    Option("battery.empty", "Battery empty (mV)", _BATT, "int",
           "The voltage the node treats as 0 % when it works out a percentage. Setting it picks "
           "the custom profile.", lo=2000, hi=20000,
           set_cmd="set battery.empty {value}"),
    Option("battery.full", "Battery full (mV)", _BATT, "int",
           "The voltage the node treats as 100 %; at least 100 mV above empty.",
           lo=2000, hi=20000, set_cmd="set battery.full {value}"),
    Option("pwrmgt.cutoff", "Low-voltage cutoff (mV)", _BATT, "text",
           "`off`, or 2500-4200: stop forwarding below this voltage (three strikes before it does).",
           set_cmd="set pwrmgt.cutoff {value}", max_len=6),
    Option("pwrmgt.bootlock", "Boot lock (mV)", _BATT, "text",
           "`off`, or 2500-4200: refuse to boot below this voltage, so a flat pack isn't drained "
           "starting the radio.", set_cmd="set pwrmgt.bootlock {value}", max_len=6),
    Option("pwrmgt.bootmv", "Boot voltage", _BATT, "readonly",
           "The voltage the node measured at boot.", get_cmd="get pwrmgt.bootmv"),
    Option("pwrmgt.source", "Power source", _BATT, "readonly",
           "USB, battery or solar, as the node sees it.", get_cmd="get pwrmgt.source"),
    Option("pwrmgt.support", "Power management support", _BATT, "readonly",
           "Which power-management features this build and board have.",
           get_cmd="get pwrmgt.support"),
    Option("battery.alert", "Battery alerts", _BATT, "text",
           "`off`, `on`, or `on <region>`: announce low and critical battery to the alert channel.",
           set_cmd="set battery.alert {value}", max_len=20),
    Option("battery.alert.region", "Battery alert region", _BATT, "readonly",
           "The region the battery announcements are scoped to, or <unset>.",
           get_cmd="get battery.alert.region"),
    Option("battery.alert.low", "Low battery alert (%)", _BATT, "int",
           "Percentage that counts as low, 1-100.", lo=1, hi=100,
           set_cmd="set battery.alert.low {value}"),
    Option("battery.alert.critical", "Critical battery alert (%)", _BATT, "int",
           "Percentage that counts as critical, 0-99.", lo=0, hi=99,
           set_cmd="set battery.alert.critical {value}"),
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
    Option("acl", "Access list", _ACCESS, "readonly",
           "Keys allowed to log in and what each may do (`get acl <page>` pages through a long "
           "list). Change it with the `setperm` extra command.", get_cmd="get acl"),
    Option("power.schedule", "Operating schedule", _POWER, "text",
           "`off` disables both operating filters; `get power.schedule` shows the combined "
           "policy and the next decision.", set_cmd="set power.schedule {value}", max_len=8),
    Option("power.hours", "Operating hours (UTC)", _POWER, "text",
           "`off`, or a window like `08:00-18:00` (`22:00-06:00` works, `24:00` is accepted). The "
           "node sleeps outside it.", set_cmd="set power.hours {value}", max_len=20),
    Option("power.hours.offset", "Hours offset (min)", _POWER, "int",
           "Minutes east of UTC for the hour window, -720 to 840; fixed, so it ignores daylight "
           "saving.", lo=-720, hi=840, set_cmd="set power.hours.offset {value}"),
    Option("power.daylight", "Daylight only", _POWER, "bool",
           "Sleep outside daylight, worked out from the node's latitude, longitude and the UTC "
           "clock.", set_cmd="set power.daylight {value}"),
    Option("power.emergency", "Emergency low battery", _POWER, "enum",
           "auto = sleep below 5 % and wake at 7 %, on = force the 15-minutes-an-hour cycle, "
           "off = never.", choices=("auto", "on", "off"), set_cmd="set power.emergency {value}"),
    Option("power.awake", "Stay awake (minutes)", _POWER, "int",
           "Keep the node awake for this many minutes, overriding every schedule; 0 cancels, "
           "10080 is the maximum and a reboot clears it. Held in RAM.",
           lo=0, hi=10080, set_cmd="set power.awake {value}"),
    Option("beacon.interval", "Text beacon cycle", _BEACON, "enum",
           "Hours between transmit-only text beacon cycles, with each slot staggered inside it.",
           choices=("12", "24", "36", "48"), set_cmd="set beacon.interval {value}"),
    Option("rx.watchdog", "RX inactivity watchdog", _SYS, "bool",
           "Restart if nothing is received for a day: a node that stopped hearing is usually "
           "stuck. Repeater-only.", set_cmd="set rx.watchdog {value}"),
    Option("system.watchdog", "System watchdog (nRF52)", _SYS, "bool",
           "Restart if the firmware stops petting the hardware watchdog.",
           set_cmd="set system.watchdog {value}"),
    Option("reboot.interval", "Scheduled reboot (hours)", _SYS, "int",
           "Restart every N hours; 0 leaves it off.", lo=0, hi=255,
           set_cmd="set reboot.interval {value}"),
    Option("flood.channel.data", "Forward group data", _ROUTEX, "bool",
           "Relay flood packets that carry channel data.",
           set_cmd="set flood.channel.data {value}"),
    Option("flood.channel.data.hops", "Group data hop limit", _ROUTEX, "text",
           "`all`, or 1-7 hops: stop relaying group data that has already travelled that far.",
           set_cmd="set flood.channel.data.hops {value}", max_len=3),
    Option("flood.moderation", "Moderation rules", _ROUTEX, "text",
           "`<channel> <sender> <action>`: drop or hold flood channel text (e.g. `#general * drop`). "
           "`get flood.moderation` lists the rules in force, so it is kept out of the export's "
           "restore commands.", set_cmd="set flood.moderation {value}", max_len=90,
           roundtrip=False),
    Option("mqtt.enabled", "MQTT uplink", _MQTT, "bool",
           "Publish what this node hears to the MQTT brokers in its config.",
           set_cmd="set mqtt.enabled {value}"),
    Option("mqtt.rx", "Uplink received packets", _MQTT, "bool",
           "Send received packets to MQTT.", set_cmd="set mqtt.rx {value}"),
    Option("mqtt.tx", "Uplink transmitted packets", _MQTT, "enum",
           "on = everything this node sends, advert = its own adverts only, off = nothing.",
           choices=("on", "off", "advert"), set_cmd="set mqtt.tx {value}"),
    Option("mqtt.advert.verify", "Verify adverts before uplink", _MQTT, "bool",
           "Check the Ed25519 signature of each advert and skip the ones that fail.",
           set_cmd="set mqtt.advert.verify {value}"),
    Option("mqtt.ntp", "NTP server", _MQTT, "text",
           "Where the node gets the time for its MQTT timestamps; `none` to use the default.",
           set_cmd="set mqtt.ntp {value}", max_len=60),
    Option("mqtt.status", "MQTT status", _MQTT, "readonly",
           "Whether the uplink is running, and the last error if it isn't.", get_cmd="get mqtt.status"),
    Option("rs232.enabled", "RS232 bridge enabled", _RS232, "bool",
           "Turn the serial bridge on or off, keeping its settings.",
           set_cmd="set rs232.enabled {value}"),
    Option("rs232.heartbeat", "RS232 heartbeat", _RS232, "bool",
           "Send a heartbeat down the serial link so the other side knows the mesh is alive.",
           set_cmd="set rs232.heartbeat {value}"),
    Option("rs232.autosleep", "RS232 auto standby", _RS232, "enum",
           "on = sleep when the serial peer is idle, off = stay awake, force = sleep now.",
           choices=("on", "off", "force"), set_cmd="set rs232.autosleep {value}"),
    Option("rs232.idle", "RS232 idle time (s)", _RS232, "int",
           "Idle seconds before auto standby, 60-3600.", lo=60, hi=3600,
           set_cmd="set rs232.idle {value}"),
    Option("rs232.transport", "RS232 transport", _RS232, "readonly",
           "The local transport state: ready, off or faulted.", get_cmd="get rs232.transport"),
    Option("rs232.status", "RS232 status", _RS232, "readonly",
           "Link state, heartbeat count and why it last slept or woke.", get_cmd="get rs232.status"),
    Option("bridge.uart", "Bridge UART", _RS232, "text",
           "Which hardware UART the bridge uses on boards that let you choose (RAK4631: 1 or 2).",
           set_cmd="set bridge.uart {value}", max_len=2),
    Option("bridge.format", "Bridge wire format", _RS232, "enum",
           "wrapped = the original framing; raw = the bare mesh packet.", choices=("wrapped", "raw"),
           set_cmd="set bridge.format {value}"),
    Option("bridge.running", "Bridge running", _RS232, "readonly",
           "Whether the bridge is up right now, as opposed to just enabled.",
           get_cmd="get bridge.running"),
    Option("webui", "Browser configuration portal", _WEBUI, "bool",
           "Serve a web configuration page from the node itself (ESP32 builds); `start webconfig` "
           "opens it now, and the WiFi settings are under extra settings (`wifi.ssid`, "
           "`wifi.pwd`).", set_cmd="set webui {value}"),
)

VARIANTS = (
    Variant("", "Stock MeshCore", "The settings in the upstream MeshCore repeater firmware."),
    Variant("keymind", "Keymind Cascade (1.18+)",
            "Cascade adds a second radio profile, direct and flood retry tuning, clock correction "
            "from the mesh, battery and power management, operating hours, guest access, MQTT and "
            "the RS232 bridge.", KEYMIND),
)
VARIANTS_BY_ID = {v.id: v for v in VARIANTS}
EXTRA_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def variant(firmware: str = "") -> Variant:
    v = VARIANTS_BY_ID.get(firmware or "")
    if v is None:
        known = ", ".join(repr(x.id) for x in VARIANTS if x.id)
        raise ValueError(f"unknown firmware {firmware!r} (use {known}, or blank for stock MeshCore)")
    return v


def extra_keys(keys, drop_secrets: bool = False) -> tuple:
    """The user's own extra settings: CLI names, checked and de-duplicated, in order.
    A secret (SECRET_WORDS) is refused, as in the console: an extra setting is read with
    `get` and shown in plain text. drop_secrets: leave one out with a warning instead (a
    config file that already lists one must still load)."""
    out = []
    for key in keys or ():
        k = str(key).strip()
        if not k:
            continue
        if not EXTRA_KEY.match(k):
            raise ValueError(f"extra setting {k!r}: use letters, digits, dots, dashes or underscores")
        if k.lower() in SECRET_WORDS:
            if not drop_secrets:
                raise ValueError(f"{k} is a secret this server keeps to itself; it can't be an extra setting")
            log.warning("extra setting %s left out: it is a secret this server doesn't read", k)
            continue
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
    for key in extra_keys(extra, drop_secrets=True):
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


# ---------------------------------------------------------------- ad-hoc commands

# The console runs whatever is typed, with one exception: these are the values this server keeps
# out of the browser (the admin password is what it logs in with, prv.key is the node's identity,
# the guest password and bridge secret are shared credentials). Refusing them both ways keeps
# "secrets never reach the browser" true even for a hand-typed `get`.
SECRET_WORDS = ("password", "guest.password", "prv.key", "bridge.secret", "wifi.pwd")
MAX_CMD = 160


def check_command(cmd: str) -> str:
    """One CLI line, as typed, or ValueError. A newline would be a second command."""
    raw = str(cmd or "")
    if "\n" in raw or "\r" in raw:
        raise ValueError("one command at a time")
    line = " ".join(raw.split())
    if not line:
        raise ValueError("give a command, e.g. `get tx`")
    if len(line) > MAX_CMD:
        raise ValueError(f"that command is longer than {MAX_CMD} characters")
    words = line.split()
    for word in words:
        if word.strip(",").lower() in SECRET_WORDS:
            raise ValueError(f"{word} is a secret this server keeps to itself; "
                             "change it in the collector's config instead")
    if not re.match(r"^[A-Za-z][A-Za-z0-9._-]*(\s|$)", line):
        raise ValueError("that doesn't look like a CLI command")
    return line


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
