#!/usr/bin/env python3
"""Demo web UI for README screenshots: serves static/index.html with the API answers in
docs/demo/api.json (anonymised: made-up names, keys and addresses) instead of a running
collector. No radio, InfluxDB or login. Writes are accepted and ignored.

  .venv/bin/python docs/demo/server.py [--port 8099] [--rollout [--chain running|between]]

--rollout replays a past update's log through rollout.py, stopping part way through the
transfer, so the UI shows an update in progress. Timestamps are shifted so the data
looks current, and polish() tidies it for pictures: every node healthy but one disabled
companion, only the latest few updates in the history, and the newest release already on
the canary (Test Bench) and being installed automatically on Ridge North. docs/demo/shoot.py takes the screenshots.
"""
import argparse
import copy
import json
import time
from pathlib import Path

from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent.parent
import sys  # noqa: E402
sys.path.insert(0, str(ROOT))
import rollout  # noqa: E402

DATA = json.loads((Path(__file__).with_name("api.json")).read_text())
EPOCH = (1.5e9, 2.2e9)          # numbers in this range are Unix times


def shift(value, delta):
    """Move every Unix timestamp in the data by delta seconds."""
    if isinstance(value, dict):
        return {k: shift(v, delta) for k, v in value.items()}
    if isinstance(value, list):
        return [shift(v, delta) for v in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool) and EPOCH[0] < value < EPOCH[1]:
        return value + delta
    return value


def polish(data: dict) -> None:
    """Presentation only: healthy nodes and a short update history."""
    st = data["/api/status"]
    now = st["now"]
    for i, n in enumerate(st["nodes"]):
        r = n.get("result") or {}
        if n["name"] == "Solar Mast":
            continue                                   # keep one disabled node
        n["enabled"] = True
        r.update(success=True, error=None, ts=now - 300 - 97 * i)
        if "ok" in r:
            r.update(logged_in=True, ok={k: True for k in r.get("wanted", {})})
        if not r.get("battery_mv"):
            r["battery_mv"] = 3950 + 37 * i
        n["result"], n["last_success"], n["battery_mv"] = r, r["ts"], r["battery_mv"]
    hist = data["/api/rollout/history"]["runs"]
    data["/api/rollout/history"]["runs"] = hist[:5]
    # The newest release: on the canary already, going to Ridge North now.
    nodes = {n["name"]: n for n in st["nodes"]}
    canary, target = nodes["Test Bench"], nodes["Ridge North"]
    new_version, new_hash = target["update"]["latest_version"], "10A06C14663508C8"   # build-0ae853a1 full-ota
    old = canary["update"]["current_version"]
    canary.update(json.loads(json.dumps(canary).replace(old, new_version).replace("(core v1.18.0)", "(core v1.19.0)")))
    canary["ota"]["base_hash"] = canary["update"]["base_hash"] = new_hash
    canary["update"].update(current_tag=canary["update"]["latest_tag"], status="up_to_date", message="")
    canary["auto"].update(state="idle", reason="up to date")
    target["update"].update(status="ready", delta_bytes=171661, message="")
    target["auto"].update(state="start", reason="installing the newest release")
    canary["running_tag"] = canary["update"]["latest_tag"]


def rollout_in_progress(run: dict, log_text: str, node: dict, stop_at: float = 0.6) -> tuple[dict, list]:
    """The live state and output of `run`'s log, replayed through rollout.py up to stop_at
    of the transfer, as an automatic update of `node` to its newest release."""
    up = node["update"]
    r = rollout.Rollout(None, lambda *a: None)
    r.state = {
        "status": "running", "node": run["node"], "started": time.time() - 25 * 60, "finished": None,
        "phase": "Starting", "progress": None, "error": None, "exit_code": None,
        "from_hash": up["base_hash"], "to_hash": "10A06C14663508C8",
        "from_version": node["ota"]["firmware"], "to_version": up["latest_version"],
        "to_tag": up["latest_tag"], "delta_bytes": up.get("delta_bytes"), "auto": True,
        "temp_radio": run.get("temp_radio") or "909.5,500,7,5,155",
        "work_dir": f"/var/lib/meshcore-collector/runs/{time.strftime('%Y%m%d-%H%M%S')}-{run['node'].replace(' ', '-')}", "method": run.get("method"),
        "upgrade": True, "last_output": None, "waiting_until": None, "relay": run.get("relay"),
        "names": dict(run.get("names") or {}), "waiting_since": None, "waiting_on": [], "no_reply": [],
        "rehearsal_passed": False, "timer": None, "ota_link": "IP 192.168.1.61",
    }
    for line in log_text.splitlines():
        m = rollout.PROGRESS.search(line)
        if m and int(m.group(1)) > stop_at * int(m.group(2)):
            break
        r._add(line)
        r._parse(line)
    return r.state, [{"seq": n, "ts": ts, "text": t} for n, ts, t in r.lines]


CHAIN = ["v1.19.0.1-hz.111.1", "v1.20.0.1-hz.140.1", "v1.21.0.1-hz.162.1"]


def as_chain(state: dict, history: list, between: bool) -> None:
    """Make the update in progress step 2 of a 3-step update, or (between) the pause after
    step 1, for checking how the card shows a multi-step update."""
    if between:
        state.update(status="succeeded", finished=time.time() - 60, phase="Installed; waiting for the node to reboot and verify",
                     to_version=CHAIN[0], progress=None)
        took = state["finished"] - state["started"]
        state["chain"] = {"step": 1, "of": 3, "steps": CHAIN, "results": [{"status": "succeeded", "took": took}],
                          "to_tag": "build-5d1c0e7a", "next": f"step 2 starts once {state['node']} has been re-polled"}
    else:
        state.update(from_version=f"hazelwood_repeater {CHAIN[0]} (core v1.19.0)", to_version=CHAIN[1])
        state["chain"] = {"step": 2, "of": 3, "steps": CHAIN, "results": [{"status": "succeeded", "took": 3120.0}],
                          "to_tag": "build-5d1c0e7a"}
    history[0]["chain"] = {"step": 1, "of": 3, "steps": CHAIN}


def make_app(show_rollout: bool, chain: str = "") -> web.Application:
    data = shift(copy.deepcopy(DATA), time.time() - DATA["/api/status"]["now"])
    polish(data)
    lines: list = []
    if show_rollout:
        run = next(r for r in data["/api/rollout/history"]["runs"]
                   if f"/api/rollout/history/{r['id']}/log" in data and r["status"] == "succeeded")
        node = next(n for n in data["/api/status"]["nodes"] if n["name"] == run["node"])
        state, lines = rollout_in_progress(run, data[f"/api/rollout/history/{run['id']}/log"], node)
        if chain:
            as_chain(state, data["/api/rollout/history"]["runs"], chain == "between")
        data["/api/status"]["rollout"].update(state)
        data["/api/rollout"] = {"state": state, "lines": lines}

    async def index(request):
        return web.FileResponse(ROOT / "static" / "index.html")

    async def get(request):
        path = request.path
        if path == "/api/status":
            data[path]["now"] = time.time()
        if path in data:
            body = data[path]
            return web.Response(text=body) if isinstance(body, str) else web.json_response(body)
        if path == "/api/about":                   # the real one, as the collector serves it
            import web as collector_web
            return web.json_response(collector_web.about_info())
        if path == "/api/logs":
            return web.json_response({"lines": []})
        return web.json_response({})

    asked: dict = {}

    # The background work behind the Updates… lists, as the OTA updates page shows it.
    data["/api/status"]["updates"]["options"] = {
        "working": {"name": "Ridge North", "since": time.time() - 40,
                    "text": "looking for LoRa-sized steps to v1.21.0.1-hz.162.1 (1 of 2): "
                            "delta v1.19.0.1-hz.111.1 → v1.20.0.1-hz.140.1"},
        "queued": ["Test Bench", "Valley Relay"], "done": 1, "of": 4}

    async def node_updates(request):
        """Like the collector: "still working it out" a few times, then the list."""
        name = request.match_info["name"]
        asked[name] = asked.get(name, 0) + 1
        if asked[name] <= 3:
            return web.json_response({"node": name, "pending": True, "state": "working", "since": time.time() - 8,
                                      "text": "looking for LoRa-sized steps to v1.21.0.1-hz.162.1 (1 of 2): "
                                              "delta v1.19.0.1-hz.111.1 → v1.20.0.1-hz.140.1"})
        rel = lambda tag, v, **kw: {"tag": tag, "version": v, "published": "2026-12-06T12:00:00Z", "upgrade": True, **kw}
        return web.json_response({"node": name, "releases": [
            rel("build-5d1c0e7a", CHAIN[2], status="needs_dfu", message="delta too big for in-place OTA",
                lora_path={"hops": [{"tag": "build-0ae853a1", "version": CHAIN[1], "delta_bytes": 171661},
                                    {"tag": "build-5d1c0e7a", "version": CHAIN[2], "delta_bytes": 128000}]}),
            rel("build-0ae853a1", CHAIN[1], status="ready", delta_bytes=171661)]})

    async def accept(request):
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_static("/static", ROOT / "static")
    app.router.add_get("/api/nodes/{name}/updates", node_updates)
    app.router.add_get("/api/{tail:.*}", get)
    for method in ("POST", "PUT", "DELETE"):
        app.router.add_route(method, "/api/{tail:.*}", accept)
    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--rollout", action="store_true", help="show an update in progress")
    ap.add_argument("--chain", choices=["running", "between"], help="make it a multi-step update")
    a = ap.parse_args()
    web.run_app(make_app(a.rollout, a.chain or ""), host="127.0.0.1", port=a.port)
