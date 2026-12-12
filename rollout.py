"""
LoRa OTA rollouts from the web UI.

Runs upstream MeshCore's tools/lora_ota/lora_ota.py for one node at a time, with the
delta that updates.py built, through a separate OTA radio (a Full Companion on the network
that is both controller and seeder). The collector's own companion is not involved:
the runner retunes its controller to the temporary OTA channel for the whole run.

    web UI "Install" --> Rollout.start --> lora_ota.py --yes (stdout -> run.log + UI)
                                              |
                          exit 0 --> re-poll the node (ota self confirms the new image)

Two methods. "tempradio" (lora_ota.py) moves the node itself to a temporary OTA channel for
the window. "tempradio2" (tempradio2_ota.py, next to this file) keeps the node on its normal
channel and adds the OTA channel as a temporary second profile; it prints the same tagged
lines, so the parsing below serves both. Relays need lora_ota.py.

The runner compares only vX.Y.Z.W, and Hazelwood builds share the upstream tag, so
`--allow-non-upgrade` is passed when the -hz.U.L identifier says the release is newer
(or the user confirms). The delta only applies to the exact running image and
`--expected-installed-body-hash` checks the result, so it cannot install anything else.
"""

import asyncio
import collections
import json
import logging
import math
import os
import re
import signal
import time
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger("meshcore_influx.rollout")

METHODS = ("tempradio", "tempradio2")

TEMP_RADIO = re.compile(r"^\d+(\.\d+)?,\d+(\.\d+)?,([5-9]|1[0-2]),[5-8]$")
PROGRESS = re.compile(r"\[download\] passive source progress (\d+)/(\d+)")
PHASE_TAG = re.compile(r"^\[([a-z-]+)\]")
# hazelwood_repeater v1.18.0.2-hz.105.1 (core v1.18.0) / v1.18.0.2-hz.105.1 hazelwood (core ...)
# hz is the firmware build's site label; other builds use their own (1-8 lowercase letters).
VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)\.(\d+)(?:-[a-z]{1,8}\.(\d+)(?:\.(\d+))?)?")
INSTALLED = "Installed; waiting for the node to reboot and verify"
# Names for the 64-hex keys in the runner output (the UI shows names): the runner's own
# contact lines, and the OTA radio's identity line.
CONTACT = re.compile(r"^\[contact\] ([0-9a-f]{64}) -> (.+?) \[[0-9a-f]{64}\]$")
SOURCE_ID = re.compile(r"^\[source\] verified shared Full Companion .*identity ([0-9a-f]{64})")
# Timed phases, so the UI can show how far along they are. The rehearsal: each node is
# armed for a fixed window ("tempradioat 1 in 1m29s; for 3 mins"), and the runner then
# waits for every window to expire ("waiting 96.0s for every independent lease ...").
ARMED = re.compile(r"tempradioat \d+ in (?:(\d+)m)?(\d+)s; for (\d+) mins")
LEASE_WAIT = re.compile(r"^\[preflight\] waiting ([\d.]+)s for every independent lease")
REBOOT_PROBE = re.compile(r"^\[reboot\] probing `ota self` at (\d+)s \(window (\d+)s\)")
# A radio restore the node never answered: the runner sleeps until any queued copy of it
# can no longer be sent (remote_cli_mutation_drain_seconds in lora_ota.py), and holds a
# cancel until then, so a late restore can't knock the next update off its channel.
# The runner's own minimum; the cap keeps the node's RX watchdog suppression (< 12 h) in force.
WINDOW_MINUTES = (20, 720)
RESTORE_UNANSWERED = re.compile(r"^\[preflight\] (\S+) recovery reply unavailable")
# Nodes that didn't answer on the OTA channel (rehearsal or later), for the wait panel.
NO_REPLY = re.compile(r"reachability proof on ([0-9a-f]{64}) failed")
# Runner tag -> phase shown in the UI. Phases only move forward: preflight-style tags
# (source, controller, rxps) also appear while restoring, after the transfer. Planning
# starts at "[run] verify" (the package check, after login); see _parse.
PHASE_ORDER = ["Starting", "Checking package", "Preparing OTA radio", "Logging in to node", "Planning",
               "Rehearsal on the OTA channel", "Starting seeder", "Transferring", "Transferred", "Installing",
               INSTALLED]
PHASES = {
    "work": "Starting", "host": "Starting", "package": "Checking package", "run": "Checking package",
    "source": "Preparing OTA radio", "controller": "Preparing OTA radio", "clock": "Preparing OTA radio",
    "contact": "Preparing OTA radio", "auth": "Logging in to node", "rxps": "Preparing OTA radio",
    "preflight": "Rehearsal on the OTA channel", "hops": "Rehearsal on the OTA channel",
    "seeder": "Starting seeder", "download": "Transferring", "staged": "Transferred", "install": "Installing",
}


def drain_seconds(temp_radio: str) -> float:
    """lora_ota.py's wait after an unanswered radio restore on this OTA channel: 7200 s
    plus 1500 airtimes of a 184-byte CR8 packet, and its 15 s margin."""
    try:
        bw, sf = float(temp_radio.split(",")[1]), int(temp_radio.split(",")[2])
    except (IndexError, ValueError):
        return 7215.0
    symbol = 2 ** sf / (bw * 1000)
    ldro = 1 if symbol >= 0.016 else 0
    payload = 8 + max(math.ceil((8 * 184 - 4 * sf + 44) / (4 * (sf - 2 * ldro))) * 8, 0)
    return 7200 + 1500 * (32 + 4.25 + payload) * symbol + 15


def version_key(text: str) -> Optional[tuple]:
    """Sortable key for a firmware version, or None if there is none in the text.
    -<label>.U.L (e.g. -hz.U.L) counts upstream (U) and local (L) commits past the tag; builds from before
    that scheme say -hz.N, which sorts below every -hz.U.L of the same tag."""
    m = VERSION.search(text or "")
    if not m:
        return None
    tag = tuple(int(x) for x in m.group(1, 2, 3, 4))
    if m.group(5) is None:
        return tag + (0, 0, 0)
    if m.group(6) is None:
        return tag + (-1, 0, int(m.group(5)))     # legacy -hz.N: order unknown within the tag
    return tag + (0, int(m.group(5)), int(m.group(6)))


def is_upgrade(running: str, release: str) -> Optional[bool]:
    """True/False when the identifiers decide it; None when they can't (both legacy -hz.N
    of the same tag, or a version is missing)."""
    a, b = version_key(running), version_key(release)
    if a is None or b is None:
        return None
    if a[:4] != b[:4]:
        return b[:4] > a[:4]
    if a[4] == b[4] == -1:
        return None
    return b > a


def run_slug(node: str) -> str:
    """A node name as it appears in run file names."""
    return re.sub(r"[^A-Za-z0-9]+", "-", node).strip("-")


@dataclass
class RolloutCfg:
    enabled: bool = False
    runner: str = "/opt/meshcore-ota/MeshCore/tools/lora_ota/lora_ota.py"
    python: str = "/opt/meshcore-ota/.venv/bin/python"
    meshcli: str = "/opt/meshcore-ota/.venv/bin/meshcli"
    motatool: str = ""                  # default: [updates] motatool
    work_dir: str = "/var/lib/meshcore-ota/runs"
    # The OTA radio, filled in from [[radios]] (radios.py); older configs set them here.
    ota_radio: str = ""                 # host of the Full Companion: 5000 control, 5001 seeder, 5002 CLI
    connection: str = "tcp"             # control link: "tcp" (port 5000) or "usb" (usb_port)
    usb_port: str = ""                  # the OTA radio's serial device when connection = "usb"
    temp_radio: str = "909.5,500,5,5"   # frequency,bw,sf,cr of the temporary OTA channel
    temp_radio_minutes: int = 155
    method: str = "tempradio"           # default update method (see the module docstring)
    temp_radio2: str = "909.5,500,7,5"  # OTA channel for the second-profile method
    runner2: str = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tempradio2_ota.py")

    KEYS = ("enabled", "runner", "python", "meshcli", "motatool", "work_dir", "ota_radio",
            "connection", "usb_port", "temp_radio", "temp_radio_minutes", "method", "temp_radio2", "runner2")

    @classmethod
    def from_raw(cls, raw: dict, motatool: str) -> "RolloutCfg":
        if unknown := set(raw) - set(cls.KEYS):
            raise ValueError(f"[rollout]: unknown setting(s) {', '.join(sorted(unknown))}")
        cfg = cls(**{k: raw[k] for k in cls.KEYS if k in raw})
        cfg.enabled = bool(cfg.enabled)
        cfg.motatool = str(cfg.motatool or motatool)
        cfg.temp_radio_minutes = int(cfg.temp_radio_minutes)
        if cfg.connection not in ("tcp", "usb"):
            raise ValueError('[rollout]: connection must be "tcp" or "usb"')
        if cfg.connection == "usb" and not cfg.usb_port.startswith("/dev/"):
            raise ValueError("[rollout]: usb_port must be the OTA radio's /dev/... serial device")
        if not TEMP_RADIO.match(cfg.temp_radio):
            raise ValueError("[rollout]: temp_radio must be frequency,bw,sf,cr (e.g. 909.5,500,5,5)")
        if cfg.method not in METHODS:
            raise ValueError('[rollout]: method must be "tempradio" or "tempradio2"')
        if not TEMP_RADIO.match(cfg.temp_radio2):
            raise ValueError("[rollout]: temp_radio2 must be frequency,bw,sf,cr (e.g. 909.5,500,7,5)")
        if not WINDOW_MINUTES[0] <= cfg.temp_radio_minutes <= WINDOW_MINUTES[1]:
            raise ValueError("[rollout]: temp_radio_minutes must be %d-%d" % WINDOW_MINUTES)
        return cfg


class Rollout:
    """One rollout at a time. `state` is a plain dict for the web UI; `lines` is the runner
    output, numbered so the UI can fetch only what it hasn't seen."""

    MAX_LINES = 2000

    def __init__(self, cfg: RolloutCfg, on_done: Callable[[str, bool], None]):
        self.cfg = cfg
        self.on_done = on_done
        self.state: dict = {"status": "idle"}
        self.lines: collections.deque = collections.deque(maxlen=self.MAX_LINES)
        self._seq = 0
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._task: Optional[asyncio.Task] = None

    @property
    def running(self) -> bool:
        return self.state.get("status") in ("starting", "running", "cancelling")

    @property
    def node(self) -> Optional[str]:
        return self.state.get("node") if self.running else None

    @property
    def busy_nodes(self) -> set:
        """Nodes on the OTA channel while a rollout runs: the target and its relay."""
        return {n for n in (self.state.get("node"), self.state.get("relay")) if n} if self.running else set()

    def lines_since(self, seq: int) -> list:
        return [ln for ln in self.lines if ln[0] > seq]

    def _add(self, text: str) -> None:
        self._seq += 1
        self.lines.append((self._seq, time.time(), text))

    def start(self, node: str, pubkey: str, password: str, update: dict, running_fw: str,
              temp_radio: str = "", allow_non_upgrade: bool = False,
              temp_minutes: Optional[int] = None, relay: Optional[tuple] = None,
              method: str = "") -> None:
        """relay: (name, full public key) of a repeater that forwards the transfer. It
        must share the target's admin password, which the runner takes from the
        environment; a different one would have to go on its command line.
        method: "tempradio" or "tempradio2" ("" = the configured default)."""
        if not self.cfg.enabled:
            raise ValueError("rollouts are not enabled ([rollout] in the config)")
        if not self.cfg.ota_radio:
            raise ValueError("no radio sends OTA updates; give one that role under Radios")
        if self.running:
            raise RuntimeError(f"a rollout to {self.state['node']} is already running")
        if update.get("status") != "ready" or not update.get("mota") or not os.path.exists(update["mota"]):
            raise ValueError("no update package is ready for this node")
        if not re.fullmatch(r"[0-9a-f]{64}", pubkey or ""):
            raise ValueError("the node's full public key is not known yet (poll it first)")
        if not password:
            raise ValueError("the node has no admin password configured")
        method = method or self.cfg.method
        if method not in METHODS:
            raise ValueError(f"unknown update method {method!r}")
        if method == "tempradio2" and relay:
            raise ValueError("the second-profile method (tempradio2) can't use a relay; "
                             "relayed updates use the temporary-channel method")
        temp_radio = temp_radio.strip() or (self.cfg.temp_radio2 if method == "tempradio2" else self.cfg.temp_radio)
        if not TEMP_RADIO.match(temp_radio):
            raise ValueError("temp radio must be frequency,bw,sf,cr (e.g. 909.5,500,5,5)")
        minutes = self.cfg.temp_radio_minutes if temp_minutes is None else temp_minutes
        if not WINDOW_MINUTES[0] <= minutes <= WINDOW_MINUTES[1]:
            raise ValueError("the OTA window must be %d-%d minutes" % WINDOW_MINUTES)
        upgrade = is_upgrade(running_fw, update.get("latest_version", ""))
        if upgrade is False:
            raise ValueError(f"{update.get('latest_version')} is not newer than {running_fw}")
        if upgrade is None and not allow_non_upgrade:
            raise ValueError("can't tell from the version identifiers whether this is an upgrade; "
                             "confirm to install anyway")
        if relay and not re.fullmatch(r"[0-9a-f]{64}", relay[1] or ""):
            raise ValueError(f"the relay {relay[0]}'s full public key is not known yet (poll it first)")
        mota = os.path.abspath(update["mota"])
        target_hash = mota.rsplit("_to_", 1)[-1].removesuffix(".mota")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        work = os.path.join(self.cfg.work_dir, f"{stamp}-{run_slug(node)}")
        host = self.cfg.ota_radio
        # Over USB only the Binary control link moves; the firmware seeds (5001) and serves
        # its terminal (5002) over the network only. --source-shares-controller covers both layouts.
        control = (["--controller-serial", self.cfg.usb_port] if self.cfg.connection == "usb"
                   else ["--controller-tcp", f"{host}:5000"])
        if method == "tempradio2":
            args = [
                self.cfg.python, self.cfg.runner2, *control, "--source-tcp", f"{host}:5001",
                "--source-cli-tcp", f"{host}:5002", "--motatool", self.cfg.motatool,
                "--work-dir", work, "--temp-radio", f"{temp_radio},{minutes}",
                "--expected-installed-body-hash", target_hash, mota, pubkey,
            ]
        else:
          args = [
            self.cfg.python, self.cfg.runner, *control, "--source-tcp", f"{host}:5001",
            "--source-cli-tcp", f"{host}:5002", "--source-shares-controller",
            "--meshcli", self.cfg.meshcli, "--motatool", self.cfg.motatool,
            "--work-dir", work,
            *(["--relay", relay[1]] if relay else []),
            "--temp-radio", f"{temp_radio},{minutes}",
            "--expected-installed-body-hash", target_hash,
            "--allow-non-upgrade", "--yes",
            mota, pubkey,
        ]
        self.lines.clear()
        names = {pubkey: node, **({relay[1]: relay[0]} if relay else {})}
        self.state = {
            "status": "starting", "node": node, "started": time.time(), "finished": None,
            "phase": "Starting", "progress": None, "error": None, "exit_code": None,
            "from_hash": update.get("base_hash"), "to_hash": target_hash,
            "from_version": running_fw, "to_version": update.get("latest_version"),
            "to_tag": update.get("latest_tag"), "delta_bytes": update.get("delta_bytes"),
            "temp_radio": f"{temp_radio},{minutes}", "work_dir": work, "method": method,
            "upgrade": upgrade, "last_output": None, "waiting_until": None,
            "relay": relay[0] if relay else None,
            "names": names,
            # The wait after an unanswered radio restore: since when, and who didn't answer.
            "waiting_since": None, "waiting_on": [], "no_reply": [], "rehearsal_passed": False,
            # Timed phase in progress: {"phase", "start", "end"} (end None until known).
            "timer": None,
            "ota_link": f"USB {self.cfg.usb_port} + IP {host}" if self.cfg.connection == "usb" else f"IP {host}",
        }
        log.warning("rollout: %s %s -> %s (%s) on %s via %s", node, update.get("base_hash"), target_hash,
                    update.get("latest_tag"), temp_radio, method)
        self._task = asyncio.create_task(self._run(args, password, work))

    # ---- history: one <stamp>-<node>.json (final state) and .log per run in work_dir ----
    RUN_ID = re.compile(r"^\d{8}-\d{6}-[A-Za-z0-9-]+$")
    HISTORY_KEYS = ("node", "status", "started", "finished", "error", "stopped_in", "from_version",
                    "to_version", "to_tag", "from_hash", "to_hash", "delta_bytes", "relay", "auto",
                    "temp_radio", "rehearsal_passed", "names", "method", "chain")

    def history(self, nodes: tuple = (), limit: int = 500) -> list[dict]:
        """Every run, newest first, manual and automatic. A run without its .json was cut
        short by a collector restart (the summary is written when the runner exits)."""
        try:
            names = os.listdir(self.cfg.work_dir)
        except OSError:
            return []
        runs = {}
        for name in names:
            base, ext = os.path.splitext(name)
            if ext in (".json", ".log") and self.RUN_ID.match(base):
                runs.setdefault(base, set()).add(ext)
        current = os.path.basename(self.state.get("work_dir") or "")
        out = []
        for run_id in sorted(runs, reverse=True)[:limit]:
            if run_id == current and self.running:
                entry = dict(self.state)
            elif ".json" in runs[run_id]:
                try:
                    with open(os.path.join(self.cfg.work_dir, run_id + ".json")) as f:
                        entry = json.load(f)
                except (OSError, ValueError):
                    entry = {"status": "unknown", "error": "summary unreadable"}
            else:
                slug = run_id[16:]
                node = next((n for n in nodes if run_slug(n) == slug), slug.replace("-", " "))
                entry = {"node": node, "status": "interrupted",
                         "error": "the collector restarted during this run; see its log",
                         "started": time.mktime(time.strptime(run_id[:15], "%Y%m%d-%H%M%S"))}
            out.append({"id": run_id, "has_log": ".log" in runs[run_id],
                        **{k: entry.get(k) for k in self.HISTORY_KEYS}})
        return out

    def run_log(self, run_id: str) -> str:
        if not self.RUN_ID.match(run_id):
            raise ValueError("bad run id")
        with open(os.path.join(self.cfg.work_dir, run_id + ".log"), errors="replace") as f:
            return f.read()

    def cancel(self) -> None:
        """SIGINT, like Ctrl-C: the runner returns every radio to normal before it exits."""
        if not self.running or self._proc is None or self._proc.returncode is not None:
            raise RuntimeError("no rollout is running")
        self.state["status"] = "cancelling"
        self.state["stopped_in"] = self.state["phase"]       # for the progress milestones
        self.state["phase"] = "Cancelling: restoring radios"
        self._add("[collector] cancel requested; the runner restores the radios before it exits")
        if wait := self.state.get("waiting_until"):
            self._add("[collector] the runner is waiting for an unanswered radio restore to clear; it exits at "
                      "about " + time.strftime("%H:%M", time.localtime(wait)))
        self._proc.send_signal(signal.SIGINT)

    async def _run(self, args: list, password: str, work: str) -> None:
        """Run the updater and follow its output until it exits.

        The runner owns the OTA radio (and the node's channel) until its process exits, so
        the rollout stays running until then, whatever goes wrong here. If the collector
        can't follow the output (a bug parsing it), the update is stopped the way Cancel
        stops it: SIGINT, then the output is still read until the runner has restored the
        radios and exited. The runner's exit status decides the result. A log file that
        can't be written is reported and the update carries on."""
        env = {**os.environ, "MESHCORE_ADMIN_PASSWORD": password, "PYTHONUNBUFFERED": "1"}
        os.makedirs(self.cfg.work_dir, exist_ok=True)
        log_path = work + ".log"     # next to the work dir: the runner creates the dir itself
        ok = False
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, env=env, start_new_session=True)
            if self.state["status"] == "starting":
                self.state["status"] = "running"
            logf, internal = None, None
            try:
                logf = open(log_path, "w")
                logf.write("$ " + " ".join(args) + "\n")
            except OSError as e:
                logf = self._log_failed(logf, e)
            assert self._proc.stdout is not None
            async for raw in self._proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                if not line:
                    continue
                if logf is not None:
                    try:
                        logf.write(line + "\n")
                        logf.flush()
                    except OSError as e:
                        logf = self._log_failed(logf, e)
                try:
                    self._add(line)
                    self._parse(line)
                except Exception as e:  # noqa: BLE001 - stop the update safely, keep draining
                    if internal is None:
                        internal = f"the collector couldn't follow the update ({e}); it was stopped"
                        self._stop_after_error(internal)
            if logf is not None:
                logf.close()
            code = await self._proc.wait()
            ok = code == 0
            self.state.update(exit_code=code)
            if ok:
                self.state.update(status="succeeded", phase="Installed and verified")
            elif internal:
                self.state.update(status="failed", phase="Failed", error=internal)
            elif self.state["status"] == "cancelling":
                self.state.update(status="cancelled", phase="Cancelled")
            else:
                self.state.setdefault("stopped_in", self.state["phase"])
                self.state.update(status="failed", phase="Failed",
                                  error=self.state.get("error") or f"runner exited with code {code}")
        except Exception as e:  # noqa: BLE001 - report it in the UI
            self.state.setdefault("stopped_in", self.state["phase"])
            self.state.update(status="failed", phase="Failed", error=f"could not run the updater: {e}")
            self._add(f"[collector] {self.state['error']}")
        finally:
            self.state["finished"] = time.time()
            self._proc = None
            try:
                with open(work + ".json", "w") as f:
                    json.dump(self.state, f, indent=2)
            except OSError:
                pass
            level = logging.WARNING if ok else logging.ERROR
            log.log(level, "rollout: %s %s%s", self.state["node"], self.state["status"],
                    f": {self.state['error']}" if self.state.get("error") else "")
            self.on_done(self.state["node"], ok)

    def _log_failed(self, logf, err: OSError) -> None:
        """Stop writing the run log; the update itself carries on."""
        self._add(f"[collector] could not write the run log, so it stops here: {err}")
        if logf is not None:
            try:
                logf.close()
            except OSError:
                pass
        return None

    def _stop_after_error(self, why: str) -> None:
        """As Cancel does: SIGINT, and the runner restores the radios before it exits."""
        self.state.setdefault("stopped_in", self.state.get("phase"))
        self.state.update(status="cancelling", phase="Cancelling: restoring radios", error=why)
        self._add(f"[collector] {why}")
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass

    def _parse(self, line: str) -> None:
        now, quiet_since = time.time(), self.state["last_output"]
        self.state["last_output"] = now
        names = self.state.setdefault("names", {})
        if m := RESTORE_UNANSWERED.match(line):
            self.state["waiting_until"] = now + drain_seconds(self.state["temp_radio"])
            self.state["waiting_since"] = self.state.get("waiting_since") or now
            if (who := names.get(m.group(1), m.group(1))) not in self.state.setdefault("waiting_on", []):
                self.state["waiting_on"].append(who)
        elif self.state.get("waiting_until") and quiet_since and now - quiet_since > 60:
            # The wait is silent: output after a gap ends it.
            self.state.update(waiting_until=None, waiting_since=None, waiting_on=[])
        if (m := NO_REPLY.search(line)) and (who := names.get(m.group(1), m.group(1))) not in self.state.setdefault("no_reply", []):
            self.state["no_reply"].append(who)
        if line.startswith("[preflight] PASS"):
            self.state["rehearsal_passed"] = True
        if m := PROGRESS.search(line):
            self.state["progress"] = {"seen": int(m.group(1)), "total": int(m.group(2))}
        if m := CONTACT.match(line):
            names[m.group(1)] = m.group(2)
        elif m := SOURCE_ID.match(line):
            names.setdefault(m.group(1), "OTA radio")
        self._time_phase(line, now)
        if line.startswith("ERROR: "):
            self.state["error"] = line[7:]
        if self.state["status"] == "cancelling":
            return
        if (m := PHASE_TAG.match(line)) and (phase := PHASES.get(m.group(1))):
            current = self.state["phase"]
            if current not in PHASE_ORDER or PHASE_ORDER.index(phase) > PHASE_ORDER.index(current):
                self.state["phase"] = phase
        if line.startswith("[run] verify ") and PHASE_ORDER.index(self.state["phase"]) < PHASE_ORDER.index("Planning"):
            self.state["phase"] = "Planning"     # after login: the package check against the node
        if line.startswith("[install]") and "accepted the image" in line:
            self.state["phase"] = INSTALLED

    def _time_phase(self, line: str, now: float) -> None:
        t = self.state.get("timer")
        if line.startswith("[preflight] starting"):
            self.state["timer"] = {"phase": "Rehearsal", "start": now, "end": None}
        elif t and t["phase"] == "Rehearsal" and (m := ARMED.search(line)):
            lead = int(m.group(1) or 0) * 60 + int(m.group(2))
            t["end"] = max(t["end"] or 0, now + lead + int(m.group(3)) * 60)
        elif t and t["phase"] == "Rehearsal" and (m := LEASE_WAIT.match(line)):
            t["end"] = now + float(m.group(1))
        elif m := REBOOT_PROBE.match(line):
            if not t or t["phase"] != "Verify":
                start = now - int(m.group(1))
                self.state["timer"] = {"phase": "Verify", "start": start, "end": start + int(m.group(2))}
