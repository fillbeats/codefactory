"""Review finding 7: a late clean-up of an earlier run never revokes the task's newer grant."""

from __future__ import annotations

from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.modelproxy.upstream import Upstream


def test_revoke_with_a_stale_token_keeps_the_new_grant() -> None:
    from codefactory.modelproxy.grants import ModelGrants

    upstream = Upstream(base_url="https://vizhi.test", api_key=SecretStr("k"))
    grants = ModelGrants(public_base_url="http://proxy:8790", upstream_for=lambda _model: upstream)
    first = grants.grant(task_id="t", owner="u", model=ModelRef(model="m"), budget_usd=None)
    second = grants.grant(task_id="t", owner="u", model=ModelRef(model="m"), budget_usd=None)  # a retry of the task
    assert grants.revoke("t", token=first.api_key) is None
    assert grants.get("t") is not None
    assert grants.revoke("t", token=second.api_key) is not None
    assert grants.get("t") is None
