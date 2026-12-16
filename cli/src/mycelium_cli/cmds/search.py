"""``mycelium search`` — hybrid (keyword + semantic) memory retrieval, and
``mycelium memory`` — what can be done to one memory from the terminal."""

from __future__ import annotations

import uuid

import typer

from mycelium_cli.cmds._common import client, get_json
from mycelium_cli.cmds.tasks import _pick_tag, _tag_index
from mycelium_cli.ui import emit_json, emit_table, info, json_mode, success

app = typer.Typer(help="Memory: change how far one memory is recalled from.", no_args_is_help=True)

_REACHES = ("project", "workspace")


def search(
    query: str = typer.Argument(..., help="Free-text query."),
    limit: int = typer.Option(10, "--limit", "-n", min=1, max=100),
    channel: str | None = typer.Option(
        None, "--channel", help="Memory channel system key (e.g. note, conversation)."
    ),
    project: str | None = typer.Option(
        None,
        "--project",
        help=(
            "Project name or UUID: its memories plus every memory with reach 'workspace'."
            " Omitted = every project."
        ),
    ),
    no_project: bool = typer.Option(
        False, "--no-project", help="Only the memories written in no project."
    ),
) -> None:
    """Hybrid search across memory blobs (notes + ingested context).

    Uses ``/memory/search`` with RRF fusion of keyword and semantic
    retrieval. Each call generates a fresh operation_id for telemetry.
    Each row names the project the memory comes from and its reach.
    """
    payload: dict[str, object] = {
        "query": query,
        "limit": limit,
        "operation_id": str(uuid.uuid4()),
    }
    if channel:
        payload["channel_key"] = channel
    if no_project:
        payload["no_project"] = True
    with client() as c:
        if project:
            payload["project_id"] = _pick_tag(
                _tag_index(c), project, kinds=("project",), flag="--project"
            )
        hits = get_json(c.post("/memory/search", json=payload))
    if json_mode():
        emit_json(hits)
        return
    if not hits:
        info("[dim]no hits.[/dim]")
        return
    rows = []
    for h in hits:
        blob = h.get("blob") or {}
        text = (blob.get("text") or blob.get("summary") or "")[:100]
        rows.append(
            (
                f"{h.get('rrf', 0):.3f}",
                str(blob.get("id", ""))[:8],
                h.get("origin_project") or "-",
                blob.get("reach") or "",
                text,
            )
        )
    emit_table(None, ["score", "id", "from", "reach", "snippet"], rows)


@app.command("reach")
def reach(
    blob_id: str = typer.Argument(..., help="The memory's full id."),
    to: str = typer.Argument(..., help="'workspace' or 'project'."),
    expected: str = typer.Option(
        ...,
        "--from",
        help="The reach you read on it; refused, with the current one, if it changed.",
    ),
) -> None:
    """Widen a memory to the whole workspace, or keep it to its project, in
    place: the memory is never copied (ADR-0123)."""
    for value, flag in ((to, "TO"), (expected, "--from")):
        if value not in _REACHES:
            raise typer.BadParameter(f"{flag}: one of {', '.join(_REACHES)}")
    with client() as c:
        out = get_json(
            c.post(
                "/memory/reach",
                json={"blob_id": blob_id, "reach": to, "expected_reach": expected},
            )
        )
    if json_mode():
        emit_json(out)
        return
    success(f"memory {str(out.get('blob_id', blob_id))[:8]}: reach {out.get('reach')}")
