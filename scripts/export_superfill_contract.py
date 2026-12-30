"""Regenerate Superfill's Code Factory contract fixture from ``codefactory.contracts.tools``.

Superfill's tests (``tests/code-factory.test.ts``) check that its Zod inputs match the Pydantic models: same JSON
Schema shape, and the same accept/reject verdict and parsed defaults for each case. Run this after changing a tool
input, then run Superfill's tests::

    uv run python scripts/export_superfill_contract.py <superfill>/tests/fixtures/code-factory-contract.json

Existing cases in the file are kept (and re-judged by the current models); ``EXTRA_CASES`` adds cases per tool.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from codefactory.contracts import CONTRACT_VERSION
from codefactory.contracts.tools import TOOL_INPUTS

EXTRA_CASES: dict[str, list[dict[str, Any]]] = {
    "explain_code": [
        {"repository": "acme/web"},
        {"repository": "acme/web", "question": "How does login work?"},
        {"repository": "acme/web", "question": "Explain the router", "base_branch": "main"},
        {"repository": "acme/web", "base_branch": None},
        {"repository": "acme/web", "question": ""},
        {"repository": "acme/web", "question": "x" * 4001},
        {"repository": "acme/web", "question": "x" * 4000},
        {"repository": "acme"},
        {"repository": "acme/web", "base_branch": "a..b"},
        {"repository": "acme/web", "extra": 1},
        {},
    ],
    "get_settings": [{}, {"extra": 1}],
    "save_settings": [
        {"values": {}},
        {"values": {"max_budget_usd": 10}},
        {"values": {"max_budget_usd": None, "default_checks": ["npm test"]}},
        {},
        {"values": "not a mapping"},
        {"values": {}, "extra": 1},
    ],
    "run_app": [
        {"repository": "acme/web"},
        {"repository": "acme/web", "branch": "codefactory/phase-2"},
        {"repository": "acme/web", "branch": None, "instructions": None},
        {"repository": "acme/web", "instructions": "It is in DemoCrm/; npm run dev"},
        {"repository": "acme/web", "instructions": "x" * 2000},
        {"repository": "acme/web", "instructions": "x" * 2001},
        {"repository": "acme/web", "branch": "a..b"},
        {"repository": "acme/web", "machine": "laptop"},
        {"repository": "acme/web", "machine": ""},
        {"repository": "acme/web", "machine": "x" * 65},
        {"repository": "acme"},
        {"repository": "acme/web", "question": "extra"},
        {},
    ],
}


def judge(tool: str, data: dict[str, Any]) -> dict[str, Any]:
    model = TOOL_INPUTS[tool]
    try:
        parsed = model.model_validate(data)
    except ValidationError:
        return {"input": data, "valid": False}
    return {"input": data, "parsed": parsed.model_dump(mode="json"), "valid": True}


def main(target: Path) -> int:
    old: dict[str, Any] = json.loads(target.read_text()) if target.exists() else {"tools": {}}
    tools: dict[str, Any] = {}
    for name in sorted(TOOL_INPUTS):
        inputs = [case["input"] for case in old.get("tools", {}).get(name, {}).get("cases", [])]
        for extra in EXTRA_CASES.get(name, []):
            if extra not in inputs:
                inputs.append(extra)
        tools[name] = {
            "cases": [judge(name, data) for data in inputs],
            "schema": TOOL_INPUTS[name].model_json_schema(),
        }
    out = {
        "_source": f"Generated from codefactory.contracts.tools (contracts {CONTRACT_VERSION}) with Pydantic: "
        "model_json_schema() and validation verdicts. "
        "Regenerate with codefactory/scripts/export_superfill_contract.py.",
        "tools": tools,
    }
    target.write_text(json.dumps(out, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"wrote {target} ({len(tools)} tools)")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(Path(sys.argv[1])))
