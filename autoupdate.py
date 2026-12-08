"""
Automatic firmware updates on weekly schedules.

A schedule is a set of weekdays with a start window (e.g. Tue and Fri, 02:00-04:00, in the
collector's local time) and the repeaters assigned to it, each with an optional relay. When
a window is open and the runner is idle, the collector starts the first assigned node whose
update is ready and allowed:

    update "ready" and a real upgrade --> release older than soak_hours --> canary node
    already runs that release --> not paused, not yet tried in this window --> Rollout.start

An update too big for one LoRa delta ("needs_dfu") goes the same way when the releases in
between give LoRa-sized steps (Updates.lora_path): the steps run in turn as one automatic
update. The soak time and the canary apply to the release at the end; the steps before it
are older releases. Only the first step must start inside the window.

A schedule can pin a release: its nodes then go to that release instead of the newest
(a node already on a newer build is left alone; nothing is downgraded). The soak time and
the canary apply to the pinned release.

A run may start only inside the window; it can finish after it. A failed or cancelled
automatic run is retried in the next window; after FAILURES_TO_PAUSE in a row the node is
paused until it is resumed in the web UI or updated by hand. A multi-step update counts as
one run: a step that fails, or doesn't start, is one failure.
"""

import datetime as dt
import re
from dataclasses import dataclass
from typing import Callable, Optional

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
FAILURES_TO_PAUSE = 2
HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass
class Schedule:
    name: str
    days: tuple[str, ...]
    start: str                       # "HH:MM", local time
    end: str                         # "HH:MM"; earlier than start = the window ends the next day
    soak_hours: int = 24             # minimum release age before it is installed
    canary: str = ""                 # node that must run the release first ("" = none); it may
                                     # be assigned here too, ahead of the others
    nodes: tuple[tuple[str, str], ...] = ()   # (node, relay or "") in install order
    release: str = ""                # pinned release tag ("" = follow the newest release)
    method: str = ""                 # "tempradio"/"tempradio2" ("" = the [rollout] default)

    def _times(self) -> tuple[dt.time, dt.time]:
        return tuple(dt.time(*map(int, t.split(":"))) for t in (self.start, self.end))

    def window_at(self, now: dt.datetime) -> Optional[tuple[dt.datetime, dt.datetime]]:
        """The window instance that contains `now`, or None. A window belongs to the day it starts."""
        start_t, end_t = self._times()
        for back in (0, 1):
            day = now.date() - dt.timedelta(days=back)
            if DAYS[day.weekday()] not in self.days:
                continue
            start, end = dt.datetime.combine(day, start_t), dt.datetime.combine(day, end_t)
            if end <= start:
                end += dt.timedelta(days=1)
            if start <= now < end:
                return start, end
        return None

    def next_start(self, now: dt.datetime) -> Optional[dt.datetime]:
        """Start of the next window after `now` (None if the schedule has no days)."""
        start_t, _ = self._times()
        for ahead in range(8):
            day = now.date() + dt.timedelta(days=ahead)
            start = dt.datetime.combine(day, start_t)
            if DAYS[day.weekday()] in self.days and start > now:
                return start
        return None


@dataclass
class AutoUpdateCfg:
    enabled: bool = False
    schedules: tuple[Schedule, ...] = ()

    @classmethod
    def from_raw(cls, raw: dict, repeaters: set[str]) -> "AutoUpdateCfg":
        if unknown := set(raw) - {"enabled", "schedules"}:
            raise ValueError(f"[auto_update]: unknown setting(s) {', '.join(sorted(unknown))}")
        schedules, names, assigned = [], set(), {}
        for s in raw.get("schedules", []):
            name = str(s.get("name", "")).strip()
            where = f"[auto_update] schedule {name!r}"
            if not name:
                raise ValueError("[auto_update]: every schedule needs a name")
            if name.lower() in names:
                raise ValueError(f"[auto_update]: two schedules are named {name!r}")
            names.add(name.lower())
            if unknown := set(s) - {"name", "days", "start", "end", "soak_hours", "canary", "nodes", "release", "method"}:
                raise ValueError(f"{where}: unknown setting(s) {', '.join(sorted(unknown))}")
            days = tuple(d for d in DAYS if d in {str(x).lower()[:3] for x in s.get("days", [])})
            if not days:
                raise ValueError(f"{where}: pick at least one day")
            start, end = str(s.get("start", "")), str(s.get("end", ""))
            if not (HHMM.match(start) and HHMM.match(end)) or start == end:
                raise ValueError(f"{where}: start and end must be different HH:MM times")
            try:
                soak = int(s.get("soak_hours", 24))
            except (TypeError, ValueError):
                raise ValueError(f"{where}: soak_hours must be a whole number") from None
            if not 0 <= soak <= 24 * 60:
                raise ValueError(f"{where}: soak_hours must be 0-1440")
            canary = str(s.get("canary", "") or "")
            if canary and canary not in repeaters:
                raise ValueError(f"{where}: canary {canary!r} is not a configured repeater")
            nodes = []
            for n in s.get("nodes", []):
                node, relay = str(n.get("name", "")), str(n.get("relay", "") or "")
                if node not in repeaters:
                    raise ValueError(f"{where}: {node!r} is not a configured repeater")
                if node in assigned:
                    raise ValueError(f"{where}: {node} is already in schedule {assigned[node]!r}")
                if relay and (relay not in repeaters or relay == node):
                    raise ValueError(f"{where}: relay {relay!r} for {node} is not another configured repeater")
                assigned[node] = name
                nodes.append((node, relay))
            release = str(s.get("release", "") or "").strip()
            if release and not re.fullmatch(r"[\w.\-+]{1,100}", release):
                raise ValueError(f"{where}: release must be a release tag, e.g. build-1f209f84")
            method = str(s.get("method", "") or "")
            if method not in ("", "tempradio", "tempradio2"):
                raise ValueError(f'{where}: method must be "tempradio" or "tempradio2"')
            schedules.append(Schedule(name, days, start, end, soak, canary, tuple(nodes), release, method))
        return cls(enabled=bool(raw.get("enabled", False)), schedules=tuple(schedules))

    def schedule_of(self, node: str) -> Optional[tuple[Schedule, str]]:
        """(schedule, relay) a node is assigned to."""
        for s in self.schedules:
            for name, relay in s.nodes:
                if name == node:
                    return s, relay
        return None


def window_id(start: dt.datetime) -> str:
    return start.strftime("%Y-%m-%d %H:%M")


def evaluate(sched: Schedule, node: str, update: dict, upgrade: Optional[bool], auto: dict,
             now: dt.datetime, published: Callable[[str], Optional[dt.datetime]],
             canary_tag: Callable[[str], str], steps: Optional[list] = None,
             no_steps_why: str = "", steps_error: str = ""
             ) -> tuple[str, str, Optional[dt.datetime]]:
    """(state, reason, until) for one assigned node. state "start" means start it now.
    `until` is when a waiting state may change by itself (soak end, next window).
    steps: for an update too big for one LoRa delta, the LoRa-sized steps to it (None: not
    worked out yet; []: there are none). no_steps_why: why there are none.
    steps_error: working out the steps failed (steps is then None)."""
    if auto.get("paused"):
        return "paused", f"paused after {auto.get('failures', FAILURES_TO_PAUSE)} failed automatic updates in a row", None
    status, pin = update.get("status"), sched.release
    if status == "up_to_date":
        return "idle", f"on the pinned release {pin}" if pin else "up to date", None
    if pin and status == "no_release":
        return "blocked", update.get("message") or f"pinned release {pin} not found", None
    tag = update.get("latest_tag", "")
    if status == "needs_dfu" and steps_error:
        return "idle", f"{tag} is too big for one LoRa update, and it couldn't work out LoRa-sized steps: {steps_error}", None
    if status == "needs_dfu" and steps is None:
        return "idle", f"{tag} is too big for one LoRa update; working out LoRa-sized steps", None
    if status == "needs_dfu" and not steps:
        why = f" ({no_steps_why})" if no_steps_why else ""
        return "idle", f"{tag} is too big for one LoRa update, and there are no LoRa-sized steps{why}; update over Bluetooth", None
    if status not in ("ready", "needs_dfu"):
        return "idle", "no update package ready" + (f" ({status.replace('_', ' ')})" if status else ""), None
    if pin and upgrade is False:
        return "idle", f"runs a newer build than the pinned {pin}; left alone", None
    if upgrade is not True:
        return "blocked", ("the release is not newer than the running firmware" if upgrade is False else
                           "the version identifiers don't show this is an upgrade; install it by hand"), None
    when = published(tag)
    if when is None:
        return "blocked", f"the publish time of {tag} is unknown", None
    soak_end = when + dt.timedelta(hours=sched.soak_hours)
    if now < soak_end:
        return "soaking", f"{tag} is less than {sched.soak_hours} h old", soak_end
    if sched.canary and node != sched.canary and canary_tag(sched.canary) != tag:
        return "canary", f"waiting for {sched.canary} to run {tag} first", None
    window = sched.window_at(now)
    if window is None:
        return "waiting", "waiting for the next window", sched.next_start(now)
    if auto.get("last", {}).get("window") == window_id(window[0]):
        return "waiting", "already tried in this window; next window", sched.next_start(window[1])
    return "start", f"starting {tag}" + (f" in {len(steps)} steps" if status == "needs_dfu" else ""), None


def record_result(auto: dict, ok: bool, result: str) -> None:
    """Count consecutive automatic failures; pause after FAILURES_TO_PAUSE."""
    auto.setdefault("last", {})["result"] = result
    if ok:
        auto["failures"], auto["paused"] = 0, False
    else:
        auto["failures"] = auto.get("failures", 0) + 1
        auto["paused"] = auto["failures"] >= FAILURES_TO_PAUSE
