"""A tiny document store: named collections of JSON-compatible documents."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

COLLECTIONS = ("depots", "skus", "customers", "bookings", "invoices", "holds", "outbox")


class Store:
    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {name: {} for name in COLLECTIONS}
        self._counters: dict[str, int] = {}

    def get(self, collection: str, key: str) -> dict[str, Any] | None:
        document = self._data[collection].get(key)
        return None if document is None else json.loads(json.dumps(document))

    def put(self, collection: str, key: str, document: dict[str, Any]) -> None:
        self._data[collection][key] = json.loads(json.dumps(document))
        self.flush()

    def all(self, collection: str) -> list[dict[str, Any]]:
        return [json.loads(json.dumps(doc)) for doc in self._data[collection].values()]

    def next_id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}-{self._counters[prefix]}"

    def flush(self) -> None:
        """Nothing to do in memory."""


class FileStore(Store):
    """A Store written through to one JSON file."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = Path(path)
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            for name in COLLECTIONS:
                self._data[name] = saved["data"].get(name, {})
            self._counters = saved.get("counters", {})

    def flush(self) -> None:
        temporary = self.path.with_suffix(".tmp")
        payload = {"data": self._data, "counters": self._counters}
        temporary.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self.path)
