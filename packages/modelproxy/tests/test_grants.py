"""Grant state: calls in flight per task token (D-44)."""

from __future__ import annotations

from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.modelproxy.grants import ModelGrants
from codefactory.modelproxy.upstream import Upstream


def test_calls_in_flight_are_limited_and_a_lost_slot_frees_itself() -> None:
    """Parallel calls could run past a budget checked before each call: only a few may be in flight (D-44)."""
    grants = ModelGrants(public_base_url="http://proxy", upstream_for=lambda _m: Upstream("http://up", SecretStr("k")))
    grants.grant(task_id="t", owner="o", model=ModelRef(model="m"), budget_usd=1.0)
    state = grants.get("t")
    assert state is not None
    first = state.enter(limit=2, max_age_s=60, now=0)
    second = state.enter(limit=2, max_age_s=60, now=0)
    assert first is not None and second is not None
    assert state.enter(limit=2, max_age_s=60, now=1) is None
    state.leave(first)
    assert state.enter(limit=2, max_age_s=60, now=2) is not None
    assert state.enter(limit=2, max_age_s=60, now=100) is not None  # the slots never released expired
