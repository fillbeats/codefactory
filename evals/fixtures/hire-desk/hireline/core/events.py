"""A synchronous, in-process event bus."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import Any


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable[[dict[str, Any]], None]]] = defaultdict(list)

    def subscribe(self, name: str, handler: Callable[[dict[str, Any]], None]) -> None:
        self._handlers[name].append(handler)

    def publish(self, name: str, **payload: Any) -> None:
        for handler in list(self._handlers[name]):
            handler(payload)
