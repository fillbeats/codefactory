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
from codefactory.runner import LocalArtifactStore, ProfileStore
from codefactory.store import TaskStore
from codefactory.store.vault import Vault

AUTH_TIMEOUT_S = 5.0
"""A connection that has not proved its key this long after the challenge is closed."""

HANDSHAKE_TIMEOUT_S = 15.0
"""The whole handshake, the database lookup included: a hanging database never keeps handshake slots taken."""

ALIVE_WAIT_S = 3.0
"""A machine connecting again replaces its earlier connection only when that one does not answer within this."""

BUSY_RETRY_S = 30.0
"""A machine that said it was still busy gets the task offered again after this."""

CANCEL_WAIT_S = 90.0
"""After a cancel, how long the gateway waits for the machine's own result before giving up on it."""

CALLS_WAIT_S = 5.0
"""After the connection ended, how long the requests being answered may take to finish."""

SHUTDOWN_WAIT_S = 30.0
"""After the connection dropped, how long a task waits for its worker to stop (which puts it back in the queue)."""

MAX_PENDING_CALLS = 16
"""Requests one connection may have answered at once; more wait, up to ``MAX_QUEUED_CALLS``, then are refused."""
MAX_QUEUED_CALLS = 64
RUNNER_EVENTS = 1_000
"""Events the runner on a machine adds to its agent's (status, checks, result), on top of what an agent may report."""
MAX_UPLOAD_BYTES_PER_TASK = 160 * 1024 * 1024
MAX_UPLOADS_AT_ONCE = 4
MAX_CLIENT_CONNECTIONS = 4
"""Command connections (codefactory tasks, logs…) one machine may hold open at once, besides its runner."""
TOKEN_REUSE_MARGIN_S = 300.0
"""A task's GitHub token is handed out again until this close to its expiry (one token per run, not per call)."""
START_TIMEOUT_S = 120.0
"""A machine given a task reports its first step (or its result) within this, or its connection is ended."""
RUN_GRACE_S = 900.0
"""A machine's run may take the task's time limit plus this (sandbox, clone, checks, upload) before it is given up."""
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
    artifacts: LocalArtifactStore
    uploads_dir: Path
    """Where chunked uploads collect until complete (on the same volume as the artifacts)."""
    broker: GitTokenProvider
    grants: ModelGrants
    vault: Vault | None
    clock: Clock
    public_url: str
    server_version: str


@dataclass(slots=True)
class HandshakeGate:
    """Admission of connections that have not proved a key yet.

    Never a lockout: machines behind one proxy or one office network share an address, and blocking the address
    would let anyone who fails on purpose lock all of them out. Instead, unauthenticated sockets are capped (per
    address and in all), and an address that failed often is slowed down: one handshake at a time, each after a
    delay. A machine with its key still gets in from there."""

    max_pending: int = 256
    max_pending_per_address: int = 16
    max_failures: int = 20
    window_s: float = 300.0
    penalty_delay_s: float = 1.0
    _pending: dict[str, int] = field(default_factory=lambda: {})
    _total: int = 0
    _failures: dict[str, deque[float]] = field(default_factory=lambda: {})

    def admit(self, address: str, *, now: float | None = None) -> bool:
        """Take a handshake slot for ``address``, or False when there is none (refuse the connection)."""
        limit = 1 if self.penalized(address, now=now) else self.max_pending_per_address
        if self._total >= self.max_pending or self._pending.get(address, 0) >= limit:
            return False
        self._pending[address] = self._pending.get(address, 0) + 1
        self._total += 1
        return True

    def release(self, address: str) -> None:
        count = self._pending.get(address, 0)
        if count <= 0:
            return
        self._total -= 1
        if count == 1:
            del self._pending[address]
        else:
            self._pending[address] = count - 1

    def delay(self, address: str, *, now: float | None = None) -> float:
        return self.penalty_delay_s if self.penalized(address, now=now) else 0.0

    def penalized(self, address: str, *, now: float | None = None) -> bool:
        seen = self._failures.get(address)
        if seen is None:
            return False
        self._trim(address, seen, time.monotonic() if now is None else now)
        return len(seen) >= self.max_failures

    def failed(self, address: str, *, now: float | None = None) -> None:
        moment = time.monotonic() if now is None else now
        seen = self._failures.setdefault(address, deque(maxlen=self.max_failures))
        seen.append(moment)
        self._trim(address, seen, moment)
        if len(self._failures) > 10_000:  # never grows without bound: forget the address that failed longest ago
            oldest = min(self._failures, key=lambda a: self._failures[a][-1] if self._failures[a] else 0.0)
            del self._failures[oldest]

    def _trim(self, address: str, seen: deque[float], now: float) -> None:
        while seen and now - seen[0] > self.window_s:
            seen.popleft()
        if not seen:
            self._failures.pop(address, None)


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
