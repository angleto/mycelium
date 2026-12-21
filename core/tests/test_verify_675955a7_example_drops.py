"""The example of a refused call must not be a call that drops what was asked.

Second independent check of task 675955a7, at e048a590. The refusal promises
that ``example`` "is your call in the right shape". When a key cannot be
placed, the example leaves it out and keeps the rest, so a caller that runs it
gets the unfiltered total the task exists to prevent. Measured over HTTP with
three tasks in the workspace: the call asked for a filter matching none, and
the example it was given answered 3.

Observed failing at e048a590: ``args``, ``params``, ``input`` and the JSON string.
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


async def _answer(arguments: dict[str, Any]) -> dict[str, Any]:
    """The refusal wherever it is raised: by the gateway, or by the tool run."""
    try:
        out = await gateway.call_tool("execute_tool", arguments)
    except ToolError as refused:
        return dict(json.loads(str(refused))["error"])
    blocks = out[0] if isinstance(out, tuple) else out
    return dict(json.loads(blocks[0].text)["error"])


@pytest.mark.parametrize("wrong", ["args", "params", "input", "argument", "Arguments"])
async def test_the_example_keeps_the_filter_of_a_misnamed_arguments(wrong: str) -> None:
    error = await _refused({"name": "count_tasks", wrong: FILTER})
    assert error["unknown"] == [wrong]
    # Either no example, or one that still carries the filter.
    assert "example" not in error or "zz-none" in error["example"], error


async def test_the_example_keeps_arguments_sent_as_a_json_string() -> None:
    """``arguments`` as a JSON string is a form the tool runs (FastMCP parses
    it), so a stray key beside it must not cost the filter inside it."""
    error = await _refused({"name": "count_tasks", "arguments": json.dumps(FILTER), "limit": 3})
    assert error["unknown"] == ["limit"]
    assert "example" not in error or "zz-none" in error["example"], error


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": "count_tasks", "arguments": {"query": "zz-none"}},
        {"name": "count_tasks", "query": "zz-none"},
        {"name": "count_tasks", "arguments": FILTER, "args": {"state_id": "x"}},
        {"name": "count_tasks", "arguments": FILTER, "q": "other"},
        {"name": "count_tasks", "arguments": "not json", "limit": 3},
    ],
    ids=["inner stray", "outer stray", "two objects", "said twice", "unreadable"],
)
async def test_no_example_when_it_would_say_less_than_the_call(arguments: dict[str, Any]) -> None:
    """Each of these has a value with no place in the corrected call."""
    content = await _answer(arguments)
    assert "example" not in content, content


async def test_two_spellings_of_one_argument_give_no_example() -> None:
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("search_tools", {"Query": "a", "querY": "b"})
    assert "example" not in json.loads(str(caught.value))["error"]
