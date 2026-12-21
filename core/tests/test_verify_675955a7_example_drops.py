"""The example of a refused call must not be a call that drops what was asked.

Second independent check of task 675955a7, at e048a590. The refusal promises
that ``example`` "is your call in the right shape". When a key cannot be
placed, the example leaves it out and keeps the rest, so a caller that runs it
gets the unfiltered total the task exists to prevent. Measured over HTTP with
three tasks in the workspace: the call asked for a filter matching none, and
the example it was given answered 3.

The xfail cases are the defects; they turn the suite red once fixed.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from mycelium_mcp.gateway import gateway

FILTER = {"q": "zz-none"}


async def _refused(arguments: dict[str, Any]) -> dict[str, Any]:
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", arguments)
    return dict(json.loads(str(caught.value))["error"])


@pytest.mark.parametrize(
    "wrong",
    [
        pytest.param(
            key,
            marks=pytest.mark.xfail(
                strict=True, reason="the example drops the whole arguments object"
            ),
        )
        for key in ("args", "params", "input")
    ]
    + ["argument", "Arguments"],
)
async def test_the_example_keeps_the_filter_of_a_misnamed_arguments(wrong: str) -> None:
    error = await _refused({"name": "count_tasks", wrong: FILTER})
    assert error["unknown"] == [wrong]
    # Either no example, or one that still carries the filter.
    assert "example" not in error or "zz-none" in error["example"], error


@pytest.mark.xfail(strict=True, reason="a valid filter in a JSON string is lost, and not named")
async def test_the_example_keeps_arguments_sent_as_a_json_string() -> None:
    """``arguments`` as a JSON string is a form the tool runs (FastMCP parses
    it), so a stray key beside it must not cost the filter inside it."""
    error = await _refused({"name": "count_tasks", "arguments": json.dumps(FILTER), "limit": 3})
    assert error["unknown"] == ["limit"]
    assert "example" not in error or "zz-none" in error["example"], error
