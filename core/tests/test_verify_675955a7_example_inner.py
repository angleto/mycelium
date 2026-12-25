"""The example of a refused call, when the slip is in an outer key.

Third independent check of task 675955a7, at b6cef731. When the refused outer
key is a slip (``Arguments``, ``Name``), the arguments go into the example
without the check of the tool they are for. An object that is the value of a
real parameter (``report`` of ``set_task_state``) is read as ``arguments``
itself. Measured over the 374 published tools: the first holds for each.

Every test here was observed failing at b6cef731.
"""

from __future__ import annotations

import ast
import json
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from mycelium_mcp.arg_shape import Nested, Shape, argument_error
from mycelium_mcp.gateway import gateway

SECRET = "not-a-real-credential"


async def _refused(arguments: dict[str, Any]) -> dict[str, Any]:
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", arguments)
    return dict(json.loads(str(caught.value))["error"])


def _example(error: dict[str, Any]) -> dict[str, Any]:
    call = ast.parse(error["example"], mode="eval").body
    assert isinstance(call, ast.Call)
    return {str(k.arg): ast.literal_eval(k.value) for k in call.keywords}


@pytest.mark.parametrize(
    "call",
    [
        {"name": "count_tasks", "Arguments": {"q": "x", "token": SECRET}},
        {"name": "count_tasks", "argument": json.dumps({"q": "x", "token": SECRET})},
        {"Name": "count_tasks", "arguments": {"q": "x", "token": SECRET}},
    ],
    ids=["Arguments", "argument as JSON", "Name"],
)
async def test_a_slip_in_an_outer_key_never_repeats_the_credential(call: dict[str, Any]) -> None:
    assert SECRET not in json.dumps(await _refused(call))


@pytest.mark.parametrize(
    "call",
    [
        {"name": "count_tasks", "Arguments": {"query": "x"}},
        {"Name": "count_tasks", "arguments": {"query": "x"}},
        {"name": "count_tasks", "Arguments": [1]},
    ],
    ids=["Arguments", "Name", "array"],
)
async def test_the_example_is_a_call_the_inner_level_takes(call: dict[str, Any]) -> None:
    assert "example" not in await _refused(call)


@pytest.mark.parametrize("value", [{"sha": "abc"}, {}, {"task_id": "t"}])
async def test_an_object_parameter_is_not_read_as_arguments(value: dict[str, Any]) -> None:
    error = await _refused({"name": "set_task_state", "report": value})
    assert "did you mean 'arguments'" not in error["detail"]
    # Nor is it offered as a call that would be refused again for what it lacks
    # (task a868ed13); what it lacks is said.
    assert "example" not in error
    assert error["missing"] == ["task_id", "expected_version", "state_id"]


def test_an_object_parameter_is_moved_whole_into_arguments() -> None:
    """The same slip where the tool can do without its other arguments, which
    no published tool with an object parameter can today: the example holds
    the object under its own name."""
    refused = argument_error(
        {"name": "review", "report": {"sha": "abc"}},
        Shape(tool="execute_tool", accepted=["name", "arguments"], required=["name"]),
        nested=Nested("arguments", lambda _: Shape(tool="review", accepted=["report", "note"])),
    )
    assert refused is not None
    assert "did you mean 'arguments'" not in refused["error"]["detail"]
    assert _example(refused["error"]) == {
        "name": "review",
        "arguments": {"report": {"sha": "abc"}},
    }


@pytest.mark.parametrize(
    "call",
    [
        {"name": "count_tasks", "arguments": {"query": "x"}, "open_only": True},
        {"name": "count_tasks", "args": {"query": "x"}},
    ],
    ids=["beside real arguments", "inside a misnamed one"],
)
async def test_without_an_example_the_unplaced_key_is_named(call: dict[str, Any]) -> None:
    error = await _refused(call)
    assert "example" not in error
    assert "'query'" in error["detail"]
