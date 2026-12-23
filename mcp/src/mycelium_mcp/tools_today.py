"""Oggi bound to the operation registry (task dae41bb8): the same answer
GET /today gives, for an agent reading on the person's behalf.

Imported at the end of ``server.py``, like the other registry-bound tools.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.read_budget import Mark, TextKind
from mycelium_mcp.server import mcp

_ITEM = ("groups", "*", "items", "*")

#: The texts of the day that are not capped at write: what a comment quotes,
#: replaces and proposes, read on by the comment and the field, and the
#: question of an escalation, by the request that asks it. Found by the walk
#: of every read tool over long texts (test_read_budget_every_string.py).
_TEXTS = (
    *(
        Mark(
            (*_ITEM, "comment", f),
            kind=TextKind.comment_field,
            ref="annotation_id",
            anchor=len(_ITEM),
            field=f,
        )
        for f in ("anchor_quote", "original_text", "proposed_text")
    ),
    Mark(
        (*_ITEM, "escalation", "question"),
        kind=TextKind.escalation,
        ref="decision_id",
        anchor=len(_ITEM) + 1,
    ),
    # An escalation's row says the question again as its line: the same
    # text, read on the same way. A row of another kind has no escalation
    # and its line is left to the render.
    Mark(
        (*_ITEM, "detail"),
        kind=TextKind.escalation,
        ref="escalation.decision_id",
        anchor=len(_ITEM),
        field="question",
    ),
)

TOOLS: dict[str, Any] = {
    "today": bind_tool(mcp, op_ctx, "attention.today", name="today", texts=_TEXTS),
}
