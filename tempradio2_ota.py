#!/usr/bin/env python3
"""
LoRa OTA through a second radio profile (`tempradio2`), for the collector's rollouts.

lora_ota.py moves the target node entirely to a temporary OTA channel (`tempradio`), so it
is off the mesh for the whole window. Here the node keeps its normal channel and adds the
OTA channel as a temporary second profile; only the OTA radio (a Full Companion) moves.
The node keeps repeating mesh traffic between OTA packets, and if anything goes wrong it
is still reachable on its normal channel.

    node: set tx.reply auto, radio2.cross auto, tempradio2 <ota channel>,rxtx,<min>,256
    OTA radio: tempradio <ota channel>,<min>,256  +  motatool serve (port 5001)
    node: ota ls (link check) -> ota pull <mid> flash -> ota status ... ready -> ota install
    OTA radio: normalradio; node reboots on the new image; `ota self` must show its hash

Every temporary setting is a lease that ends by itself; on exit (also Ctrl-C/SIGINT) the
runner still restores the OTA radio, turns the node's second profile off and puts back
tx.reply and radio2.cross. On the OTA channel only the node listens, so the OTA radio talks
to it directly there: a path the OTA radio has learned for it (e.g. through another repeater)
is switched to direct while the OTA radio is on that channel, and put back afterwards.

Output lines carry the tags rollout.py parses ([auth], [preflight], [download] passive
source progress N/M, [install] ... accepted the image, [reboot] probing ..., ERROR: ...).
The admin password comes from MESHCORE_ADMIN_PASSWORD.
"""

import argparse
import asyncio
import os
import re
import shutil
import signal
import subprocess
import sys
import time

from meshcore import EventType, MeshCore

import radios
from radios import split_host

PREAMBLE = 256            # symbols: the node catches OTA packets while it also listens on its normal channel
LINK_CHECK_SECONDS = 120
STATUS_EVERY = 45
STALL_SECONDS = 600
REBOOT_WINDOW = 300
# The OTA radio closes its seeder link (TCP 5001) now and then mid-transfer (motatool serve
# then prints "bye" and exits 0). Serve again, as lora_ota.py's seeder does; the node keeps
# its partial download and asks for the remaining blocks. Only closes with no download
# progress in between count toward the limit, so a long transfer survives occasional ones.
MAX_RECONNECTS = 3
RECONNECT_DELAY = 5
# A cleanup login right after an install can be refused while the OTA radio's companion is
# still busy; wait this long between tries.
CLEANUP_RETRY_WAIT = 20


class Fail(Exception):
    pass


# Companion firmware error codes (examples/companion_radio/MyMesh.cpp, ERR_CODE_*).
COMPANION_ERRORS = {
    1: "unsupported command", 2: "the node isn't in its contacts", 3: "a table is full",
    4: "bad state: still busy with another request or login, or holding the node for an OTA transfer",
    5: "file I/O error", 6: "illegal argument",
}


class ReconnectBudget:
    """Seeder-link closes allowed in a row without download progress in between."""

    def __init__(self, limit: int = MAX_RECONNECTS):
        self.limit, self.used, self.total = limit, 0, 0

    def spend(self) -> bool:
        """Count a close; False once more than `limit` came without progress."""
        if self.used >= self.limit:
            return False
        self.used += 1
        self.total += 1
        return True

    def progress(self) -> None:
        self.used = 0


def say(text: str) -> None:
    print(text, flush=True)


def console(addr: str, command: str, timeout: float = 30) -> str:
    """One command on the OTA radio's terminal (TCP 5002); see radios.console."""
    try:
        return radios.console(addr, command, timeout)
    except ConnectionError as e:
        raise Fail(f"OTA radio terminal: {e}") from None


def inspect(motatool: str, mota: str) -> dict:
    out = subprocess.run([motatool, "inspect", mota], capture_output=True, text=True, timeout=60)
    out = out.stdout + out.stderr
    fields = dict(re.findall(r"^(\w+)\s*:\s*(\S+)", out, re.M))
    if "merkle_root" not in fields or "base_hash" not in fields:
        raise Fail(f"motatool could not read {mota}: {out.strip()[-200:]}")
    return {"mid": fields["merkle_root"][:8].upper(), "base": fields["base_hash"].upper(),
            "blocks": re.search(r"block_count=(\d+)", out).group(1) if "block_count=" in out else "?"}


class Node:
    """CLI to the target through the controller, as the trial did: send, then read the
    controller's queue until the node's reply (txt_type 1) arrives."""

    def __init__(self, mc: MeshCore, contact: dict, password: str, radio: str = "the OTA radio",
                 pause: float = 5):
        self.mc, self.c, self.password = mc, contact, password
        self.prefix = contact["public_key"][:12]
        self.name = contact.get("adv_name") or self.prefix
        self.radio, self.pause = radio, pause       # radio: "the OTA radio <name> (<host>)", for messages
        self.why = ""                               # why the last login() failed
        self.error: dict = {}                       # the companion's last error reply to a login

    async def _login_once(self) -> str:
        """ok; refused (the node said no: wrong password); silent (sent, no answer); unsent
        (the OTA radio's companion did not send it)."""
        seen: set[str] = set()
        errors: list = []
        subs = [self.mc.subscribe(EventType.MSG_SENT, lambda e: seen.add("sent")),
                self.mc.subscribe(EventType.LOGIN_FAILED, lambda e: seen.add("refused")),
                self.mc.subscribe(EventType.ERROR, lambda e: errors.append(e.payload or {}))]
        try:
            ev = await self.mc.commands.send_login_sync(self.c, self.password, timeout=40, min_timeout=20)
        finally:
            for sub in subs:
                self.mc.unsubscribe(sub)
        if getattr(ev, "type", None) == EventType.LOGIN_SUCCESS:
            return "ok"
        if errors and "sent" not in seen:
            self.error = errors[-1]
            return "rejected"
        return "refused" if "refused" in seen else "silent" if "sent" in seen else "unsent"

    async def login(self, tries: int = 3) -> bool:
        outcomes = []
        for i in range(tries):
            outcomes.append(await self._login_once())
            if outcomes[-1] in ("ok", "refused"):
                break
            if i + 1 < tries:
                await asyncio.sleep(self.pause)
        if outcomes[-1] == "ok":
            self.why = ""
            return True
        n = f"{len(outcomes)} tr{'y' if len(outcomes) == 1 else 'ies'}"
        if "refused" in outcomes:
            self.why = f"{self.name} refused the login: the admin password saved for {self.name} is wrong"
        elif "rejected" in outcomes:
            code = self.error.get("error_code")
            self.why = (f"{self.radio} refused to send the login (error {code}"
                        f"{': ' + COMPANION_ERRORS[code] if code in COMPANION_ERRORS else ''}, {n})")
        elif "silent" in outcomes:
            self.why = (f"no reply from {self.name} to the login sent by {self.radio} ({n}): "
                        f"{self.name} may be out of reach of the OTA radio, or the OTA radio is not transmitting")
        else:
            self.why = (f"{self.radio} did not send the login ({n}): its companion refused it or did not "
                        f"answer; check the OTA radio, not {self.name}")
        return False

    async def cli(self, cmd: str, timeout: float = 30, tries: int = 2) -> str | None:
        for _ in range(tries):
            t0 = time.monotonic()
            res = await self.mc.commands.send_cmd(self.c, cmd, timestamp=int(time.time()))
            if res is None or res.type == EventType.ERROR:
                await asyncio.sleep(2)
                continue
            while time.monotonic() - t0 < timeout:
                while True:
                    ev = await self.mc.commands.get_msg()
                    if ev is None or ev.type in (EventType.NO_MORE_MSGS, EventType.ERROR):
                        break
                    p = ev.payload
                    if (ev.type == EventType.CONTACT_MSG_RECV and p.get("pubkey_prefix") == self.prefix
                            and p.get("txt_type") == 1):
                        return p.get("text", "")
                await asyncio.sleep(0.5)
        return None

    async def restore(self, key: str, value: str, tries: int = 4) -> bool:
        """Set a saved setting and read it back; a set right after a radio change can be lost."""
        for _ in range(tries):
            r = await self.cli(f"set {key} {value}")
            now = await self.cli(f"get {key}")
            say(f"[cleanup] set {key} {value}: {r!r}; now {now!r}")
            if now and re.match(rf">\s*{re.escape(value)}\b", now):
                return True
            await asyncio.sleep(5)
        return False

    async def must(self, cmd: str, ok=lambda r: not re.match(r"\s*(err|error|\(err)", r, re.I),
                   tag: str = "auth", timeout: float = 30) -> str:
        r = await self.cli(cmd, timeout=timeout)
        say(f"[{tag}] {cmd}: {r!r}")
        if r is None or not ok(r):
            raise Fail(f"{cmd!r} on {self.name}: {r!r}" if r is not None
                       else f"no reply to {cmd!r} from {self.name}, sent through {self.radio}")
        return r


SEEDER_START_TIMEOUT = 180   # seconds for motatool serve to attach to the OTA radio


async def start_seeder(motatool: str, serve_dir: str, host: str, port: int, serve_log: str,
                       poll: float = 1.0) -> asyncio.subprocess.Process:
    """Start motatool serve (appending to serve.log) and wait until it is attached. If it
    doesn't attach, it is stopped before Fail is raised: the caller never gets the process,
    so nothing else could stop it, and it would keep the seeder link to the OTA radio."""
    offset = os.path.getsize(serve_log) if os.path.exists(serve_log) else 0
    with open(serve_log, "a") as out:
        proc = await asyncio.create_subprocess_exec(
            motatool, "serve", "--dir", serve_dir, "--tcp", f"{host}:{port}", "-v",
            stdout=out, stderr=asyncio.subprocess.STDOUT)
    t0 = time.monotonic()
    try:
        while "serving on" not in (text := open(serve_log).read()[offset:]):
            if proc.returncode is not None or time.monotonic() - t0 > SEEDER_START_TIMEOUT:
                raise Fail(f"motatool serve did not start: {text.strip()[-300:]}")
            await asyncio.sleep(poll)
    except BaseException:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        raise
    return proc


async def run(a: argparse.Namespace) -> int:
    # Cancel (SIGINT from the collector, or SIGTERM) stops the transfer once; any further
    # signal is ignored so the cleanup below always runs to the end.
    loop, me, stopping = asyncio.get_running_loop(), asyncio.current_task(), []

    def stop() -> None:
        if not stopping:
            stopping.append(True)
            say("[cleanup] cancel requested: restoring the radios")
            me.cancel()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    password = os.environ.get("MESHCORE_ADMIN_PASSWORD", "")
    if not password:
        raise Fail("MESHCORE_ADMIN_PASSWORD is not set")
    parts = a.temp_radio.split(",")
    if len(parts) != 5:
        raise Fail("--temp-radio must be frequency,bw,sf,cr,minutes")
    channel, minutes = ",".join(parts[:4]), int(parts[4])
    deadline = time.monotonic() + minutes * 60 - 120          # leave the lease time to clean up

    pkg = inspect(a.motatool, a.mota)
    say(f"[package] {os.path.basename(a.mota)}: mid={pkg['mid']} base={pkg['base']} blocks={pkg['blocks']}")
    os.makedirs(a.work_dir, exist_ok=True)
    serve_dir = os.path.join(a.work_dir, "serve")
    os.makedirs(serve_dir, exist_ok=True)
    shutil.copy(a.mota, serve_dir)

    host = split_host(a.source_cli_tcp, 5002)[0]
    R = f"the OTA radio ({host})"
    say(f"[source] {console(a.source_cli_tcp, 'ver')}")
    status = console(a.source_cli_tcp, "ota status")
    say(f"[source] ota status: {status}")
    if "tempradio active" in console(a.source_cli_tcp, "get tempradio").lower():
        raise Fail(f"{R} already has a temporary radio window open")

    if a.controller_serial:
        # The library's default line states, as lora_ota.py gets through `meshcli -s`.
        mc = await MeshCore.create_serial(a.controller_serial, 115200)
    else:
        host, port = split_host(a.controller_tcp, 5000)
        mc = await MeshCore.create_tcp(host, port)
    if mc is None:
        raise Fail(f"could not connect to the controller of {R}")
    if name := (mc.self_info or {}).get("name"):
        R = f"the OTA radio {name} ({host})"
    await mc.ensure_contacts()
    contact = mc.get_contact_by_key_prefix(a.pubkey[:12])
    if not contact or contact.get("public_key", "").lower() != a.pubkey.lower():
        raise Fail(f"{a.pubkey[:12]} (the node to update) is not in the contacts of {R}")
    say(f"[contact] {a.pubkey} -> {contact.get('adv_name', '?')} [{a.pubkey}]")
    # The path the OTA radio learned for the node (normal channel), kept for the steps there
    # and put back after the OTA channel. -1 = flood.
    learned = (contact.get("out_path_len", -1), contact.get("out_path", ""), contact.get("out_path_hash_mode", 0) or 0)
    if learned[0] > 0:
        say(f"[contact] the OTA radio reaches it through {learned[0]} hop(s) ({learned[1]}); "
            "it talks to it directly while on the OTA channel")
    node = Node(mc, contact, password, radio=R)
    T = node.name

    async def path(direct: bool) -> None:
        if direct:
            r = await mc.commands.change_contact_path(contact, "", path_hash_mode=learned[2])
        elif learned[0] < 0:
            r = await mc.commands.reset_path(contact["public_key"])
        else:
            r = await mc.commands.change_contact_path(contact, learned[1], path_hash_mode=learned[2])
        if r is None or r.type == EventType.ERROR:
            raise Fail(f"{R} did not accept the {'direct' if direct else 'learned'} path to {T}")
        which = "direct" if direct else "learned (" + (learned[1] or "flood") + ")"
        say(f"[source] path to the node: {which}")

    seeder = None
    moved_radio = node_temp = pulled = installed = direct = False
    changed: dict[str, str] = {}
    try:
        if not await node.login():
            raise Fail(f"could not log in to {T}: {node.why}")
        say("[auth] logged in")
        selfinfo = await node.must("ota self")
        if (m := re.search(r"base_hash=([0-9A-Fa-f]{16})", selfinfo)) and m.group(1).upper() != pkg["base"]:
            raise Fail(f"{T} runs image {m.group(1).upper()}, but the delta is for {pkg['base']}")
        st = await node.must("ota status")
        if "no download" not in st.lower():
            raise Fail(f"{T} already has an OTA download in progress: {st}")
        t2 = await node.must("get tempradio2")
        if not t2.strip().startswith(">") or "unknown" in t2.lower():
            raise Fail(f"the firmware on {T} has no second radio profile (tempradio2): {t2!r}")
        if "off" not in t2.lower():
            raise Fail(f"{T} already has a second radio profile active: {t2!r}")
        saved = {}
        for key in ("tx.reply", "radio2.cross"):
            r = await node.must(f"get {key}")
            saved[key] = re.match(r">\s*([^;\s]+)", r).group(1)

        say(f"[preflight] starting: second profile {channel} for {minutes} min")
        for key in ("tx.reply", "radio2.cross"):
            if saved[key] != "auto":
                await node.must(f"set {key} auto", tag="preflight")
                changed[key] = saved[key]
        await node.must(f"set tempradio2 {channel},rxtx,{minutes},{PREAMBLE}", tag="preflight",
                        ok=lambda r: r.lower().startswith("ok"))
        node_temp = True
        if learned[0] > 0:
            await path(direct=True)
            direct = True
        r = console(a.source_cli_tcp, f"tempradio {channel},{minutes},{PREAMBLE}")
        say(f"[source] tempradio: {r}")
        if "ok - temp params" not in r.lower():
            raise Fail(f"{R} refused tempradio: {r}")
        moved_radio = True
        await asyncio.sleep(3)
        r = console(a.source_cli_tcp, "get tempradio")
        say(f"[source] {r}")
        if f"preamble={PREAMBLE}" not in r:
            raise Fail(f"the temporary radio of {R} is not as requested: {r}")

        serve_log = os.path.join(a.work_dir, "serve.log")
        seeder_host, seeder_port = split_host(a.source_tcp, 5001)

        async def serve() -> asyncio.subprocess.Process:
            return await start_seeder(a.motatool, serve_dir, seeder_host, seeder_port, serve_log)

        budget = ReconnectBudget()

        async def seeder_check() -> bool:
            """Serve again if the OTA radio closed the seeder link; True if it was restarted."""
            nonlocal seeder
            if seeder.returncode is None:
                return False
            if not budget.spend():
                raise Fail(f"{R} closed the seeder link {budget.limit + 1} times in a row with no download "
                           f"progress in between (motatool serve exit code {seeder.returncode})")
            say(f"[seeder] the source closed the seeder link; reconnecting ({budget.used}/{budget.limit} "
                f"without progress, {budget.total} in all)")
            await asyncio.sleep(RECONNECT_DELAY)
            seeder = await serve()
            say("[seeder] reconnected")
            return True

        # The seeder starts before the link check here (lora_ota.py: after its rehearsal), so its
        # lines are [preflight] ones and the UI stays on that milestone until the transfer.
        say("[preflight] starting motatool serve")
        seeder = await serve()
        say(f"[preflight] serving {pkg['mid']} on the OTA channel")

        t0 = time.monotonic()
        while True:
            await seeder_check()
            r = await node.cli("ota ls")
            say(f"[preflight] ota ls: {r!r}")
            if r and pkg["mid"] in r.upper():
                break
            if time.monotonic() - t0 > LINK_CHECK_SECONDS:
                raise Fail(f"link check failed: {T} did not see the update that {R} serves on the OTA channel")
            await asyncio.sleep(10)
        say("[preflight] PASS: the node sees the update on its second profile")

        await node.must(f"ota pull {pkg['mid']} flash", tag="download",
                        ok=lambda r: r.lower().startswith(("ok pulling", "ok resuming")))
        pulled = True
        last, last_change, started = None, time.monotonic(), time.monotonic()
        while True:
            for _ in range(STATUS_EVERY):
                await asyncio.sleep(1)
                if await seeder_check():
                    last_change = time.monotonic()      # the stall timer restarts with the link
            r = await node.cli("ota status", timeout=40)
            if r and (m := re.search(r"(?:downloading|ready to install) (\d+)/(\d+)", r)):
                done = (int(m.group(1)), int(m.group(2)))
                say(f"[download] passive source progress {done[0]}/{done[1]}")
                if done != last:
                    if last is not None and done[0] > last[0]:
                        budget.progress()
                    last, last_change = done, time.monotonic()
                if "ready to install" in r.lower():
                    break
            elif r and re.search(r"\b(fail|error|abort)", r, re.I):
                raise Fail(f"the download failed: {r}")
            else:
                say(f"[download] ota status: {r!r}")
            if time.monotonic() - last_change > STALL_SECONDS:
                raise Fail(f"no download progress for {STALL_SECONDS // 60} min")
            if time.monotonic() > deadline:
                raise Fail("the OTA window ran out before the download finished")
        say(f"[staged] downloaded in {(time.monotonic() - started) / 60:.1f} min; ready to install")
        seeder.terminate()

        if a.no_install:
            say("[staged] --no-install: dropping the staged download")
            return 0
        await node.must("ota install", tag="install", timeout=40, ok=lambda r: r.lower().startswith("ok |"))
        installed = True
        say("[install] the node accepted the image and is rebooting")
        say(f"[source] normalradio: {console(a.source_cli_tcp, 'normalradio')}")
        moved_radio = False
        if direct:
            await path(direct=False)
            direct = False
        reboot = time.monotonic()
        await asyncio.sleep(30)
        while (waited := int(time.monotonic() - reboot)) <= REBOOT_WINDOW:
            say(f"[reboot] probing `ota self` at {waited}s (window {REBOOT_WINDOW}s)")
            if await node.login(tries=1):
                r = await node.cli("ota self")
                if r and (m := re.search(r"base_hash=([0-9A-Fa-f]{16})", r)):
                    if m.group(1).upper() == a.expected_installed_body_hash.upper():
                        say(f"[verified] the node runs {m.group(1).upper()}")
                        return 0
                    raise Fail(f"{T} came back with image {m.group(1).upper()}, "
                               f"not {a.expected_installed_body_hash.upper()}")
            await asyncio.sleep(15)
        raise Fail(f"{T} did not answer {R} on its normal channel after the install"
                   + (f" ({node.why})" if node.why else ""))
    finally:
        if seeder and seeder.returncode is None:
            seeder.terminate()
            try:
                await asyncio.wait_for(seeder.wait(), 10)
            except asyncio.TimeoutError:
                seeder.kill()
        if moved_radio:
            try:
                say(f"[source] normalradio: {console(a.source_cli_tcp, 'normalradio')}")
                await asyncio.sleep(5)
            except (OSError, Fail) as e:
                say(f"warning: could not restore the normal channel of {R} ({e}); its window ends by itself")
        if direct:
            try:
                await path(direct=False)
            except Exception as e:  # noqa: BLE001
                say(f"warning: could not put back the learned path of {R} to {T} ({e})")
        await cleanup_node(node, pulled=pulled, installed=installed, node_temp=node_temp, changed=changed)
        await mc.disconnect()


async def cleanup_node(node: "Node", *, pulled: bool, installed: bool, node_temp: bool,
                       changed: dict, tries: int = 3, wait: float = CLEANUP_RETRY_WAIT) -> None:
    """Put the node back as it was: drop an unfinished download, end the second profile and
    restore the settings changed for the transfer (`changed`: key -> original value). A
    verified install rebooted the node, which ends the first two by itself. Never raises;
    if it can't log in, it says what was left changed."""
    T = node.name
    left = [f"{k} is still auto (was {v})" for k, v in changed.items()]
    if pulled and not installed:
        left.append("its partial download stays until `ota cancel`")
    if node_temp and not installed:
        left.append("its second profile stays on until its lease ends")
    if not left:
        return
    try:
        for i in range(tries):
            if await node.login():
                break
            if i + 1 < tries:
                say(f"[cleanup] could not log in to {T} ({node.why}); trying again in {wait:.0f}s")
                await asyncio.sleep(wait)
        else:
            raise Fail(f"could not log in to {T} ({node.why})")
        if pulled and not installed:
            say(f"[cleanup] ota cancel: {await node.cli('ota cancel')!r}")
        if node_temp and not installed:
            say(f"[cleanup] set tempradio2 off: {await node.cli('set tempradio2 off')!r}")
            await asyncio.sleep(5)        # the node switches back to one profile after that reply
        for key, value in changed.items():
            if not await node.restore(key, value):
                say(f"warning: could not put {key} back to {value} on {T}; set it by hand")
    except Exception as e:  # noqa: BLE001 - best effort; report what is left
        say(f"warning: cleanup on {T} failed ({e}): {'; '.join(left)}"
            + ("; set them back by hand" if changed else ""))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ctl = ap.add_mutually_exclusive_group(required=True)
    ctl.add_argument("--controller-tcp", help="OTA radio controller host[:5000]")
    ctl.add_argument("--controller-serial", help="OTA radio controller serial device")
    ap.add_argument("--source-tcp", required=True, help="OTA radio seeder host[:5001]")
    ap.add_argument("--source-cli-tcp", required=True, help="OTA radio terminal host[:5002]")
    ap.add_argument("--motatool", default="motatool")
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--temp-radio", required=True, help="frequency,bw,sf,cr,minutes of the OTA channel")
    ap.add_argument("--expected-installed-body-hash", required=True)
    ap.add_argument("--no-install", action="store_true", help="download and stage, then drop it (for testing)")
    ap.add_argument("mota")
    ap.add_argument("pubkey")
    a = ap.parse_args()
    try:
        return asyncio.run(run(a))
    except Fail as e:
        say(f"ERROR: {e}")
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        say("Interrupted: radios restored")
        return 130


if __name__ == "__main__":
    sys.exit(main())
