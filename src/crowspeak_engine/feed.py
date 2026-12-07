"""A learner's event feed: the only way engine events reach a client."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from .events import Event


class Feed:
    """The events one learner may see, in order, from the moment of subscribing (nothing
    is replayed; a client redraws earlier messages from conversation history). Iterate
    it with `async for`; iteration ends when the feed is closed."""

    def __init__(self, learner_id: str, on_close: Callable[[Feed], None]) -> None:
        self.learner_id = learner_id
        self.closed = False
        self._on_close = on_close
        self._queue: asyncio.Queue[Event | None] = asyncio.Queue()  # None marks the end

    def put(self, event: Event) -> None:
        """Used by the session to deliver an event."""
        if not self.closed:
            self._queue.put_nowait(event)

    def drain(self) -> list[Event]:
        """Every event already delivered and not yet read, without waiting."""
        events: list[Event] = []
        while not self._queue.empty():
            event = self._queue.get_nowait()
            if event is None:
                self._queue.put_nowait(None)
                break
            events.append(event)
        return events

    def close(self) -> None:
        """Stop receiving. Events already delivered can still be read."""
        if self.closed:
            return
        self.closed = True
        self._queue.put_nowait(None)
        self._on_close(self)

    def __aiter__(self) -> Feed:
        return self

    async def __anext__(self) -> Event:
        event = await self._queue.get()
        if event is None:
            self._queue.put_nowait(None)  # stay ended for any later read
            raise StopAsyncIteration
        return event
