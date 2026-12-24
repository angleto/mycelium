"""Attack on the suggestion for an unknown argument (task c5523962).

``id`` is what a caller writes for ``task_id`` or ``note_id``. The prefix rule
reads it as the beginning of ``idempotency_key``, the one published key of most
write tools that starts so, and shows an example call that carries the entity's
id as the retry key and no longer names the entity. On 062028bc the refusal
suggested nothing and gave no example.
"""

from __future__ import annotations

import pytest

from mycelium_mcp.gateway import execute_tool


@pytest.mark.parametrize("tool", ["add_comment", "update_task", "delete_task", "create_task"])
async def test_an_entity_id_is_not_taken_for_the_retry_key(tool: str) -> None:
    res = await execute_tool(name=tool, arguments={"id": "c0fe1545"})
    err = res["error"]
    assert err["unknown"] == ["id"]
    assert "idempotency_key'?" not in err["detail"]
    assert "idempotency_key" not in err.get("example", "")
