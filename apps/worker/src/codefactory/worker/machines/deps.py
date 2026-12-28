"""What the machine gateway is built from, and the small policies it applies to every connection (D-44)."""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from codefactory.core import Clock, Settings
from codefactory.modelproxy.grants import ModelGrants
from codefactory.repo.base import GitTokenProvider
from codefactory.runner import ArtifactStore, ProfileStore
from codefactory.store import TaskStore
from codefactory.store.vault import Vault

AUTH_TIMEOUT_S = 10.0
"""A connection that has not proved its key this long after the challenge is closed."""

CANCEL_WAIT_S = 90.0
"""After a cancel, how long the gateway waits for the machine's own result before giving up on it."""

SHUTDOWN_WAIT_S = 30.0
"""After the connection dropped, how long a task waits for its worker to stop (which puts it back in the queue)."""

MAX_PENDING_CALLS = 16
MAX_BAD_MESSAGES = 5
MESSAGE_RATE = (2000, 10.0)
"""At most this many messages per this many seconds from one machine (events come in batches)."""

UPLOADABLE = re.compile(
    r"^(delivery\.bundle|diff\.patch|previews/[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(png|jpg|jpeg)|checks/[0-9]{1,3}\.log)$"
)
"""The artifacts a machine may send: what Code Factory shows or pushes. Nothing else lands on the server."""

READABLE = frozenset({"diff.patch"})
"""The artifacts a machine may read back (an earlier attempt's work, to resume it)."""


@dataclass(frozen=True, slots=True)
class GatewayDeps:
    settings: Settings
    store: TaskStore
    profiles: ProfileStore
    artifacts: ArtifactStore
    uploads_dir: Path
    """Where chunked uploads collect until complete (on the same volume as the artifacts)."""
    broker: GitTokenProvider
    grants: ModelGrants
    vault: Vault | None
    clock: Clock
    public_url: str
    server_version: str


@dataclass(slots=True)
class AuthLimiter:
    """Failed connects per client address: too many in the window and the address is refused for a while. Keeps a
    stolen machine id from being used to guess at the gateway, and bounds the work a flood costs."""

    max_failures: int = 10
    window_s: float = 300.0
    _failures: dict[str, deque[float]] = field(default_factory=lambda: {})

    def blocked(self, address: str, *, now: float | None = None) -> bool:
        seen = self._recent(address, time.monotonic() if now is None else now)
        return len(seen) >= self.max_failures

    def failed(self, address: str, *, now: float | None = None) -> None:
        moment = time.monotonic() if now is None else now
        self._recent(address, moment).append(moment)
        if len(self._failures) > 10_000:  # never grows without bound
            oldest = min(self._failures, key=lambda a: self._failures[a][-1] if self._failures[a] else 0.0)
            del self._failures[oldest]

    def _recent(self, address: str, now: float) -> deque[float]:
        seen = self._failures.setdefault(address, deque())
        while seen and now - seen[0] > self.window_s:
            seen.popleft()
        return seen


@dataclass(slots=True)
class RateLimit:
    """A sliding window of message times for one connection."""

    limit: int
    window_s: float
    _times: deque[float] = field(default_factory=lambda: deque())

    def allow(self, *, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        while self._times and moment - self._times[0] > self.window_s:
            self._times.popleft()
        if len(self._times) >= self.limit:
            return False
        self._times.append(moment)
        return True
