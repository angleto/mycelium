"""Second non-author check of the read budget on task texts (task 0fa73a5c).

Each test attacks the claim that every long text a task answer carries is
cut to one byte budget. All three were observed failing on 51fff008, the
revision checked, with the figures in their docstrings; the passing state is
the one the delivery claims.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _as_worker,
    _call,
    _contract,
)

from mycelium_mcp import read_budget
from mycelium_mcp.gateway import _wire, execute_tool

BUDGET = read_budget.READ_BUDGET_BYTES
#: What an answer may carry besides its texts and still be "about 26 kB".
_ENVELOPE = 4_000


async def _wire_bytes(name: str, arguments: dict[str, Any]) -> int:
    out = await execute_tool(name=name, arguments=_as_worker(name, arguments))
    assert not (isinstance(out, dict) and "error" in out), out
    return len(_wire(out).text.encode())


async def test_a_handoff_read_is_held_to_the_budget() -> None:
    """The handoff is the text a taker is told to read first, and it lives in
    the task's work note; its fields are capped at write (20,000 characters
    each, 200 done items of 4,000) but nothing caps the answer.

    On 51fff008: task_handoff_get answered 521,005 bytes, and
    task_handoff_write echoed 520,993, for three fields of 20,000 four-byte
    characters, ten done items of 4,000 and five outside items."""
    async with _agent():
        task = await _call("create_task", title="handoff", description="breve")
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        args = {
            "task_id": task["id"],
            "done": [{"what": "\U0001f344" * 4_000} for _ in range(10)],
            "remaining": "\U0001f344" * 20_000,
            "decided": "\U0001f344" * 20_000,
            "doubts": "\U0001f344" * 20_000,
            "outside": [
                {"what": "\U0001f344" * 1_000, "state": "\U0001f344" * 2_000, "command": "x"}
                for _ in range(5)
            ],
            "memory_ids": [],
        }
        written = await _wire_bytes("task_handoff_write", args)
        read = await _wire_bytes("task_handoff_get", {"task_id": task["id"]})
    assert read <= BUDGET + _ENVELOPE and written <= BUDGET + _ENVELOPE, (
        f"task_handoff_get {read} bytes, task_handoff_write {written} bytes"
    )


async def test_an_escalation_read_is_held_to_the_budget() -> None:
    """An escalation's question is a task's text a person and the next agent
    read; its fields are capped at 8,000 characters each, eight options of
    1,000, and nothing caps the answer.

    On 51fff008: escalate_task echoed 129,304 bytes and task_escalations
    answered 129,514 for one escalation of four-byte characters."""
    async with _agent():
        task = await _call("create_task", title="escalation", description="breve")
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        request = {
            "context": "\U0001f344" * 8_000,
            "question": "\U0001f344" * 8_000,
            "options": [
                {"label": f"option {i}", "consequence": "\U0001f344" * 1_000} for i in range(8)
            ],
            "recommended": "option 1",
            "recommendation": "\U0001f344" * 8_000,
        }
        echoed = await _wire_bytes(
            "escalate_task", {"task_id": task["id"], "reason": "spec", "request": request}
        )
        listed = await _wire_bytes("task_escalations", {"task_id": task["id"]})
    assert listed <= BUDGET + _ENVELOPE and echoed <= BUDGET + _ENVELOPE, (
        f"task_escalations {listed} bytes, escalate_task {echoed} bytes"
    )


def test_a_text_that_escapes_long_is_never_sent_whole_past_the_budget() -> None:
    """The "a cut never makes an answer longer" rule compares the text's UTF-8
    bytes with the JSON bytes of its cut: a text JSON escapes six-fold (control
    characters, an ANSI-coloured log in the limit) has a cut longer than
    itself, so it goes whole, however long. The cut path is allowed the
    six-fold escape text_window declares; the whole text is not.

    On 51fff008: 120,000 bytes of U+0001 rendered whole, 720,018 bytes on the
    wire; 150,000 bytes were cut to 144,194."""
    body = "\x01" * 120_000
    text = read_budget.Long(body, kind=read_budget.TextKind.task, ref=str(uuid.uuid4()))
    out = read_budget.render({"description": text})
    wire = len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode())
    assert wire <= 6 * BUDGET + _ENVELOPE, (wire, out.get("description_truncated"))
