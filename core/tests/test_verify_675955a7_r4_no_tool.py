"""Fourth check of task 675955a7, at 72d435aa: the example of a refused call
when the tool it is for cannot be known. Observations, not part of the task's
contract: nothing runs, and the example, sent as it is, is refused again.

Both observed failing at 72d435aa. The first holds since task a868ed13: an
example is given only when the call it shows would be taken. The second is
still a strict expected failure.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from mycelium_mcp.gateway import gateway

SECRET = "not-a-real-credential"


async def _refused(arguments: dict[str, Any]) -> dict[str, Any]:
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", arguments)
    return dict(json.loads(str(caught.value))["error"])


@pytest.mark.parametrize("key", ["tool", "tool_name"])
async def test_no_example_without_the_name_of_a_tool(key: str) -> None:
    assert "example" not in await _refused({key: "count_tasks", "arguments": {"q": "x"}})


@pytest.mark.xfail(strict=True, reason="no key is checked when the named tool does not exist")
async def test_a_misspelled_credential_is_not_repeated_for_an_unknown_tool() -> None:
    assert SECRET not in json.dumps(await _refused({"name": "count_task", "Token": SECRET}))
