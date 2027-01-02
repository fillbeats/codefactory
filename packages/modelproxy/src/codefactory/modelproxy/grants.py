"""Per-task model grants: a random token, the one model it may call, and a USD budget (brief 02 WS-P 1, D-16).

Grants live in memory in the worker process. A token is ``sk-cf-`` plus 32 random bytes (urlsafe base64), so the
shared redaction in ``codefactory.core`` already recognises it. Only its SHA-256 is used as a lookup key; the match is
then confirmed with ``hmac.compare_digest``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.core import get_logger
from codefactory.modelproxy.upstream import Upstream, upstream_from_env, upstream_with_key

log = get_logger(__name__)

TOKEN_PREFIX = "sk-cf-"  # noqa: S105 - a public prefix, not a secret
TOKEN_BYTES = 32
_TAG_UNSAFE = re.compile(r"[^A-Za-z0-9_.\-]")


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _tag_value(text: str) -> str:
    return _TAG_UNSAFE.sub("_", text)[:80] or "_"


@dataclass(frozen=True, slots=True)
class Grant:
    """What a sandbox gets: the proxy's OpenAI-compatible base URL and its own token. Satisfies the runner's
    ``ModelEndpoint`` (``base_url``, ``api_key``)."""

    task_id: str
    model: str
    base_url: str
    api_key: SecretStr


@dataclass(slots=True)
class GrantState:
    """The proxy's side of a grant. ``spent_usd`` grows with each call's usage; ``revoked`` ends it."""

    task_id: str
    owner: str
    model: ModelRef
    budget_usd: float | None
    upstream: Upstream
    token: SecretStr
    spent_usd: float = 0.0
    calls: int = 0
    revoked: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _in_flight: dict[int, tuple[float, float]] = field(default_factory=lambda: {}, repr=False)  # since when, least cost
    _tickets: int = 0
    _refused: deque[float] = field(default_factory=lambda: deque[float](maxlen=100), repr=False)
    _told: set[str] = field(default_factory=lambda: set[str](), repr=False)

    def refused(self, now: float) -> None:
        self._refused.append(now)

    def refusals(self, now: float) -> int:
        """Requests refused in the last minute."""
        while self._refused and now - self._refused[0] > 60:
            self._refused.popleft()
        return len(self._refused)

    def first_time(self, name: str) -> bool:
        """Whether ``name`` was not told about yet, for a line in the log per task and not per call."""
        if name in self._told or len(self._told) >= 50:
            return False
        self._told.add(name)
        return True

    def affords(self, least_usd: float) -> bool:
        """Whether the budget is enough for a call that costs at least this, next to those under way. Without it one
        call with 2 MB of text cost six times the budget: spending is only known when a call has ended."""
        with self._lock:
            under_way = sum(least for _, least in self._in_flight.values())
            return self.budget_usd is None or self.spent_usd + under_way + least_usd <= self.budget_usd

    def enter(self, *, limit: int, max_age_s: float, now: float, least_usd: float = 0.0) -> int | None:
        """Take one of ``limit`` slots for a call in flight; None when all are taken. A slot older than ``max_age_s``
        (a call whose end was never seen) is freed, so a lost release never blocks the task for good. Bounds how far
        parallel calls can run past the budget, which is checked before each call."""
        with self._lock:
            for ticket, (started, _) in list(self._in_flight.items()):
                if now - started > max_age_s:
                    del self._in_flight[ticket]
            if len(self._in_flight) >= limit:
                return None
            self._tickets += 1
            self._in_flight[self._tickets] = (now, least_usd)
            return self._tickets

    def busy(self) -> bool:
        """Whether a call is under way."""
        with self._lock:
            return bool(self._in_flight)

    def leave(self, ticket: int) -> None:
        with self._lock:
            self._in_flight.pop(ticket, None)

    @property
    def tags(self) -> list[str]:
        """``X-Vizhi-Tags`` entries the proxy always sets (task and owner), whatever the sandbox sends."""
        return ["codefactory", f"task-{_tag_value(self.task_id)}", f"owner-{_tag_value(self.owner)}"]

    def over_budget(self) -> bool:
        return self.budget_usd is not None and self.spent_usd >= self.budget_usd

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        """USD for one call from the profile's per-million prices. An unknown price counts as 0 (warned at grant)."""
        cost_in = (self.model.input_cost_per_mtok or 0.0) * prompt_tokens / 1_000_000
        cost_out = (self.model.output_cost_per_mtok or 0.0) * completion_tokens / 1_000_000
        return cost_in + cost_out

    @property
    def priced(self) -> bool:
        return self.model.input_cost_per_mtok is not None or self.model.output_cost_per_mtok is not None

    def charge(self, prompt_tokens: int, completion_tokens: int, reported_usd: float | None = None) -> float:
        """Add one call's cost; returns it. Thread-safe. The profile's prices win; without them, the cost the endpoint
        reported (``usage.cost``, e.g. the ACP bridge) is charged, so the budget still holds (harness eval F5)."""
        if not self.priced and reported_usd is not None and reported_usd >= 0:
            amount = reported_usd
        else:
            amount = self.cost(max(prompt_tokens, 0), max(completion_tokens, 0))
        with self._lock:
            self.spent_usd += amount
            self.calls += 1
        return amount


UpstreamResolver = Callable[[ModelRef], Upstream]


class ModelGrants:
    """The grant table. Thread-safe; every method is cheap and synchronous."""

    def __init__(self, *, public_base_url: str, upstream_for: UpstreamResolver = upstream_from_env) -> None:
        """``public_base_url`` is the proxy as sandboxes reach it (``Settings.model_proxy_url``); ``/v1`` is added.
        ``upstream_for`` turns the profile's ``ModelRef`` into the real endpoint and key (default: its ``CF_*``
        environment variables, D-12)."""
        base = public_base_url.rstrip("/")
        self._base_url = base if base.endswith("/v1") else f"{base}/v1"
        self._upstream_for = upstream_for
        self._by_task: dict[str, GrantState] = {}
        self._by_digest: dict[bytes, GrantState] = {}
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        return self._base_url

    def grant(
        self,
        *,
        task_id: str,
        owner: str,
        model: ModelRef,
        budget_usd: float | None,
        user_key: SecretStr | None = None,
    ) -> Grant:
        """A new token for ``task_id`` that may call only ``model.model``, up to ``budget_usd`` (None: no ceiling).
        ``user_key``: the user's own key for the endpoint, used in place of the server's (D-101).

        Granting again for the same task revokes the earlier token. Raises ``ConfigError`` when the profile's model
        endpoint is not configured.
        """
        upstream = self._upstream_for(model) if user_key is None else upstream_with_key(model, user_key)
        token = TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)
        state = GrantState(
            task_id=task_id, owner=owner, model=model, budget_usd=budget_usd, upstream=upstream, token=SecretStr(token)
        )
        with self._lock:
            self._drop(task_id)
            self._by_task[task_id] = state
            self._by_digest[_digest(token)] = state
        if budget_usd is not None and model.input_cost_per_mtok is None and model.output_cost_per_mtok is None:
            # Only a warning: an endpoint that reports usage.cost is still charged correctly.
            log.warning("model_proxy_prices_unknown", task_id=task_id, model=model.model)
        log.info(
            "model_grant_created",
            task_id=task_id,
            model=model.model,
            budget_usd=budget_usd,
            charged_to="server" if user_key is None else "user",
        )
        return Grant(task_id=task_id, model=model.model, base_url=self._base_url, api_key=SecretStr(token))

    def revoke(self, task_id: str, *, token: SecretStr | None = None) -> GrantState | None:
        """End the task's grant. Idempotent; returns the final state (spend) when there was one.

        With ``token`` only that grant ends: a late clean-up of an earlier run never revokes the task's newer grant."""
        with self._lock:
            current = self._by_task.get(task_id)
            if token is not None and (
                current is None
                or not hmac.compare_digest(current.token.get_secret_value().encode(), token.get_secret_value().encode())
            ):
                return None
            state = self._drop(task_id)
        if state is not None:
            log.info(
                "model_grant_revoked",
                task_id=task_id,
                calls=state.calls,
                spent_usd=round(state.spent_usd, 6),
            )
        return state

    def revoke_all(self) -> None:
        with self._lock:
            task_ids = list(self._by_task)
        for task_id in task_ids:
            self.revoke(task_id)

    def _drop(self, task_id: str) -> GrantState | None:
        state = self._by_task.pop(task_id, None)
        if state is not None:
            state.revoked = True
            self._by_digest.pop(_digest(state.token.get_secret_value()), None)
        return state

    def authenticate(self, token: str) -> GrantState | None:
        """The live grant for ``token``, or None. The final comparison is constant-time."""
        if not token:
            return None
        with self._lock:
            state = self._by_digest.get(_digest(token))
        if state is None or state.revoked:
            return None
        if not hmac.compare_digest(state.token.get_secret_value().encode(), token.encode()):
            return None
        return state

    def get(self, task_id: str) -> GrantState | None:
        with self._lock:
            return self._by_task.get(task_id)

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_task)
