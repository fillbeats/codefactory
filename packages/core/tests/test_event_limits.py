from __future__ import annotations

from typing import Any

from codefactory.core.event_limits import MAX_EVENT_DATA_BYTES, MAX_RAW_BYTES_PER_RUN, fit_event_data, json_size


def test_honest_data_is_kept_as_it_is() -> None:
    data = {"command": "npm test", "exit_code": 0, "output_tail": "x" * 2000}
    assert fit_event_data(data) is data


def test_long_texts_are_cut_and_the_rest_is_kept() -> None:
    kept = fit_event_data({"tool_call_id": "c1", "command": "cat <<EOF\n" + "x" * 500_000})
    assert kept["tool_call_id"] == "c1"
    assert kept["command"].startswith("cat <<EOF")
    assert kept["truncated"] is True
    assert json_size(kept) <= MAX_EVENT_DATA_BYTES


def test_data_that_stays_too_large_is_only_marked() -> None:
    assert fit_event_data({"list": ["x" * 100] * 10_000}) == {"truncated": True}
    assert fit_event_data({str(n): "x" * 3000 for n in range(100)}) == {"truncated": True}


def test_data_that_is_no_json_counts_as_too_large() -> None:
    loop: dict[str, Any] = {}
    loop["me"] = loop
    assert json_size(loop) > MAX_RAW_BYTES_PER_RUN
    assert fit_event_data(loop) == {"truncated": True}
