"""In-process pub/sub used for the SSE stream (/api/events). Thread-safe publish."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque


class Bus:
    def __init__(self, history: int = 200):
        self._subs: set[asyncio.Queue] = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.recent: deque[dict] = deque(maxlen=history)

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    def publish(self, type_: str, data) -> None:
        msg = {"type": type_, "data": data, "ts": time.time()}
        if type_ != "metric":
            self.recent.append(msg)
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            self._put(q, msg)

    def _put(self, q: asyncio.Queue, msg: dict) -> None:
        def put():
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop:
            loop.call_soon_threadsafe(put)
        else:
            put()


def sse_format(msg: dict) -> str:
    return f"data: {json.dumps(msg, default=str)}\n\n"


BUS = Bus()
