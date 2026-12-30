"""What the machine gateway is built from, and the small policies it applies to every connection (D-44)."""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from codefactory.core import Clock, Settings
from codefactory.modelproxy.grants import ModelGrants
from codefactory.repo.base import GitTokenProvider
from codefactory.runner import LocalArtifactStore, ProfileStore
from codefactory.store import TaskStore
from codefactory.store.user_tokens import UserTokens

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

BYE_WAIT_S = 5.0
"""How long a machine may take to hear why its connection ends. It has ended already: nothing it says counts."""

SEND_WAIT_S = 60.0
"""A machine that does not take one message (2 MB at most) in this time does not read: its connection ends."""

SHUTDOWN_WAIT_S = 30.0
"""After the connection dropped, how long a task waits for its worker to stop (which puts it back in the queue)."""

MAX_PENDING_CALLS = 16
"""Requests one connection may have answered at once; more wait, up to ``MAX_QUEUED_CALLS``, then are refused."""
MAX_QUEUED_CALLS = 64
MAX_LARGE_CALLS = 2
"""Of those, how many may have a large answer (a list, a piece of a file), from reading it until the machine took it:
what a machine asks for and does not read stays in the gateway's memory."""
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

MIB = 1024 * 1024
UPLOAD_MAX_BYTES = {"diff.patch": 6 * MIB, "previews": 3 * MIB, "checks": 16 * MIB}
"""The largest of each kind, a little above what the runner makes (by name, or by folder). The API reads a screenshot
whole to show it. A bundle may be as large as the protocol allows."""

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
    clock: Clock
    public_url: str
    server_version: str
    user_tokens: UserTokens | None = None
    """The Vizhi tokens users saved for their tasks (D-101); None: this server keeps none."""


@dataclass(slots=True, eq=False)
class Handshake:
    """A connection that has not proved its key yet."""

    address: str
    end: Callable[[], None]
    answered: bool = False
    """It sent its answer, which is being looked at. Until then it only takes a place."""


@dataclass(slots=True)
class HandshakeGate:
    """Admission of connections that have not proved a key yet.

    Never a lockout: machines behind one proxy or one office network share an address, and blocking the address
    would let anyone who fails on purpose lock all of them out. Instead, unauthenticated sockets are capped (per
    address and in all). When there is no place left, the one that has said nothing for the longest makes room: a
    machine answers in the time one message takes, so somebody who only holds places never keeps it out. An address
    that failed often gets each refusal later (a lookup in the database each)."""

    max_pending: int = 256
    max_pending_per_address: int = 16
    max_failures: int = 20
    window_s: float = 300.0
    penalty_delay_s: float = 1.0
    _pending: dict[Handshake, None] = field(default_factory=lambda: {})  # in the order they came
    _of: dict[str, dict[Handshake, None]] = field(default_factory=lambda: {})
    _failures: dict[str, deque[float]] = field(default_factory=lambda: {})

    def admit(self, address: str, end: Callable[[], None]) -> Handshake | None:
        """A place for one more connection of ``address``, or None when all of them are being answered. ``end`` is
        called when it has to make room for another one."""
        theirs = self._of.get(address, {})
        among = theirs if len(theirs) >= self.max_pending_per_address else self._pending
        if among is theirs or len(among) >= self.max_pending:
            silent = next((one for one in among if not one.answered), None)
            if silent is None:
                return None
            self.release(silent)
            silent.end()
        one = Handshake(address, end)
        self._pending[one] = None
        self._of.setdefault(address, {})[one] = None
        return one

    def release(self, one: Handshake) -> None:
        self._pending.pop(one, None)
        theirs = self._of.get(one.address)
        if theirs is not None:
            theirs.pop(one, None)
            if not theirs:
                del self._of[one.address]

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
