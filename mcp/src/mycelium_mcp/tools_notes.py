"""The note's MCP tools, bound to the operation registry (ADR-0068).

Imported at the end of ``server.py``, like the garden's. Reading a note
answers lean: null, false and empty fields are left out, and a part does
not repeat the id of the note it belongs to.
"""

from __future__ import annotations

from typing import Any

from mycelium_core.operations.notes_views import NoteListOut
from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.projection import check_fields, project
from mycelium_mcp.read_budget import Mark, TextKind
from mycelium_mcp.server import mcp

#: A part's body, continued by ``get_note_part`` or ``read_text`` from the
#: cursor key note reads have always used.
_PART: dict[str, Any] = {
    "kind": TextKind.part,
    "ref": "id",
    "digest": "body_sha256",
    "cursor_key": "next_cursor",
}
#: A note's summary has no ceiling (it can be appended to), so it is
#: budgeted like a body. Its transcript is the parts joined: it is cut and
#: says so, with no cursor of its own, since the parts reach every byte.
_SUMMARY: dict[str, Any] = {"kind": TextKind.summary, "ref": "id"}


def _without_note_id(part: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in part.items() if k != "note_id"}


def _note(data: dict[str, Any]) -> dict[str, Any]:
    """The outline travels as ``parts``, the key this tool has always used
    for it, and each part drops the note id the caller already has."""
    outline = data.pop("outline", None)
    if outline is not None:
        data["parts"] = outline
    data["parts"] = [_without_note_id(p) for p in data.get("parts") or []]
    return data


def _parts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_without_note_id(p) for p in rows]


def _page(data: dict[str, Any], fields: list[str] | None = None) -> dict[str, Any]:
    """Keep only the named columns of each row (``id`` always), for a
    picker that needs ``[id, title]`` and not the whole row."""
    check_fields(fields, NoteListOut.model_fields)
    if fields is not None:
        data["items"] = [project(row, fields) for row in data["items"]]
    return data


TOOLS: dict[str, Any] = {
    "list_notes": bind_tool(
        mcp,
        op_ctx,
        "notes.list",
        name="list_notes",
        present=_page,
        lean_answer=True,
        # The paged-list contract every list_* tool keeps: the envelope is
        # whole even on the last page.
        lean_keep=frozenset({"items", "next_cursor", "truncated"}),
        texts=(
            Mark(("items", "*", "summary"), **_SUMMARY),
            Mark(("items", "*", "transcript")),
        ),
        extras={
            "fields": (
                list[str] | None,
                None,
                "Keep only these columns of each row (id is always kept).",
            )
        },
    ),
    # A reader of ``parts`` does not need the joined body as well.
    "get_note": bind_tool(
        mcp,
        op_ctx,
        "notes.get",
        name="get_note",
        present=_note,
        defaults={"include_transcript": False},
        lean_answer=True,
        texts=(
            Mark(("summary",), **_SUMMARY),
            Mark(("parts", "*", "body"), **_PART),
            Mark(("outline", "*", "body"), **_PART),
            Mark(("transcript",)),
        ),
    ),
    # A person's pins (migration 0033); ``list_notes(pinned=true)`` reads
    # them back.
    # one way to connect two things, notes or tasks (ADR-0077)
    "list_connections": bind_tool(mcp, op_ctx, "connections.list", name="list_connections"),
    "connect_items": bind_tool(mcp, op_ctx, "connections.connect", name="connect_items"),
    "disconnect_items": bind_tool(mcp, op_ctx, "connections.disconnect", name="disconnect_items"),
    "list_ended_dependencies": bind_tool(
        mcp, op_ctx, "connections.ended_waits", name="list_ended_dependencies"
    ),
    "restore_dependency": bind_tool(
        mcp, op_ctx, "connections.restore_dependency", name="restore_dependency"
    ),
    "pin_note": bind_tool(mcp, op_ctx, "notes.pin", name="pin_note"),
    "unpin_note": bind_tool(mcp, op_ctx, "notes.unpin", name="unpin_note"),
    # The outline is what this tool is for; the bodies are one flag away.
    "list_note_parts": bind_tool(
        mcp,
        op_ctx,
        "notes.parts.list",
        name="list_note_parts",
        present=_parts,
        defaults={"include_body": False},
        lean_answer=True,
        texts=(Mark(("*", "body"), **_PART),),
    ),
}
