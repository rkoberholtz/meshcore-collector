"""Each node's Updates… list: the releases it could move to, and how each can get there
(one LoRa delta, LoRa-sized steps, or Bluetooth DFU). Working that out builds deltas, which
takes a while the first time, so the collector does it in the background at startup, when
a new release appears and when a node's running image changes. The dialog then opens on a
ready answer, or shows what is being worked out. One node at a time: delta builds are CPU
work, and the dialog's node can jump the queue."""
import asyncio
import time
from typing import Awaitable, Callable, Hashable, Optional

# compute(name, progress) -> the dialog's answer; progress(text) says what it is doing.
Compute = Callable[[str, Callable[[str], None]], Awaitable[dict]]


class UpdateOptions:
    def __init__(self, compute: Compute):
        self._compute = compute
        self._results: dict[str, tuple[Hashable, dict]] = {}   # name -> (key, answer)
        self._working: Optional[dict] = None                   # {name, key, text, since}
        self._queue: list[tuple[str, Hashable]] = []
        self._task: Optional[asyncio.Task] = None

    def result(self, name: str, key: Hashable) -> Optional[dict]:
        """The answer for `name` worked out for `key` (its running image and the release
        list), or None. A failure is an answer too: {"error": message}."""
        r = self._results.get(name)
        return r[1] if r and r[0] == key else None

    def want(self, name: str, key: Hashable, front: bool = False) -> None:
        """Work out `name` for `key` unless that is done or under way. front: next in line
        (someone is waiting for it)."""
        if self.result(name, key) is not None:
            return
        w = self._working
        if w and w["name"] == name and w["key"] == key:
            return
        self._queue = [(n, k) for n, k in self._queue if n != name]
        self._queue.insert(0, (name, key)) if front else self._queue.append((name, key))
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    def status(self, name: str) -> dict:
        """working (with what it is doing), queued (behind whom), or idle."""
        w = self._working
        if w and w["name"] == name:
            return {"state": "working", "text": w["text"], "since": w["since"]}
        for i, (n, _) in enumerate(self._queue):
            if n == name:
                ahead = ([w["name"]] if w else []) + [m for m, _ in self._queue[:i]]
                return {"state": "queued", "ahead": ahead}
        return {"state": "idle"}

    def overview(self) -> dict:
        """For the OTA updates page: the node being worked out (name, text, since) and those
        waiting, in order."""
        w = self._working
        return {"working": {k: w[k] for k in ("name", "text", "since")} if w else None,
                "queued": [n for n, _ in self._queue]}

    async def _run(self) -> None:
        while self._queue:
            name, key = self._queue.pop(0)
            w = self._working = {"name": name, "key": key, "text": "starting", "since": time.time()}
            try:
                answer = await self._compute(name, lambda text: w.update(text=text))
            except Exception as e:  # noqa: BLE001 - the dialog shows it
                answer = {"error": str(e) or type(e).__name__}
            finally:
                self._working = None
            self._results[name] = (key, answer)
