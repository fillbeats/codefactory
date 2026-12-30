"""How much one run may report. What a run reports comes from its sandbox, or from a user's own machine: both can send
without end, and every event is a database row and a line on the server's disk. The largest real runs have about 250
records, 65 KB for one record and 3 MB in all, so these limits never touch honest work."""

from __future__ import annotations

import json
from typing import Any

MAX_EVENTS_PER_RUN = 20_000
MAX_EVENT_DATA_BYTES = 32 * 1024
MAX_RAW_BYTES_PER_RUN = 100 * 1024 * 1024
_CUT_STRING_CHARS = 4_000


def fit_event_data(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` as it is stored: whole when it is small enough, else with its long texts cut, else only a mark."""
    if json_size(data) <= MAX_EVENT_DATA_BYTES:
        return data
    cut = {
        k: v[:_CUT_STRING_CHARS] + "…" if isinstance(v, str) and len(v) > _CUT_STRING_CHARS else v
        for k, v in data.items()
    }
    cut["truncated"] = True
    return cut if json_size(cut) <= MAX_EVENT_DATA_BYTES else {"truncated": True}


def json_size(value: object) -> int:
    """The size of ``value`` as JSON; more than any limit when it cannot be written as JSON at all."""
    try:
        return len(json.dumps(value, default=str))
    except (ValueError, TypeError, RecursionError):
        return MAX_RAW_BYTES_PER_RUN + 1
