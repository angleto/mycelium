"""``mycelium search`` — hybrid (keyword + semantic) memory retrieval, and
``mycelium memory`` — what can be done to one memory from the terminal."""

from __future__ import annotations

import uuid

import typer

from mycelium_cli.cmds._common import client, get_json
from mycelium_cli.cmds.tasks import _pick_tag, _tag_index
from mycelium_cli.ui import emit_json, emit_table, info, json_mode, success

app = typer.Typer(
    help="Memory: recall compact memory entries, read what one memory said, or change how far it is"
    " recalled from.",
    no_args_is_help=True,
)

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
    A result of a task or a note shows that task's or note's id, the one
    ``task show`` and ``note show`` open; a memory of its own shows its id
    under ``memory``. Each row names the project it comes from and its reach.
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
        kind = h.get("entity_kind")
        rows.append(
            (
                f"{h.get('rrf', 0):.3f}",
                kind or "memory",
                str(h["entity_id"])[:8] if kind else "-",
                "-" if kind else str(blob.get("id", ""))[:8],
                h.get("origin_project") or "-",
                blob.get("reach") or "",
                text,
            )
        )
    emit_table(None, ["score", "kind", "id", "memory", "from", "reach", "snippet"], rows)


@app.command("recall")
def recall(
    query: str | None = typer.Argument(
        None,
        help="Optional free-text query; omitted = default agent-lane recall matching whoami.",
    ),
    limit: int = typer.Option(5, "--limit", "-n", min=1, max=100),
    channel: str | None = typer.Option(
        None, "--channel", help="Memory channel system key (e.g. agent, note)."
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
    snippet_chars: int = typer.Option(
        200, "--snippet-chars", min=1, help="Snippet character cap per entry (default 200)."
    ),
    include_tags: bool = typer.Option(
        False, "--include-tags", help="Include attached tags on each entry."
    ),
) -> None:
    """Compact memory recall using the shared projection (task 53d0e70c).

    Calls ``GET /memory/recall`` so CLI, REST and MCP return the exact same
    projection (id, origin, date, author, reach, text; tags only when
    ``--include-tags`` is passed).
    """
    params: dict[str, str | int | bool] = {
        "limit": limit,
        "snippet_chars": snippet_chars,
        "include_tags": include_tags,
    }
    if query is not None:
        params["query"] = query
    if channel:
        params["channel_key"] = channel
    if no_project:
        params["no_project"] = True
    with client() as c:
        if project:
            params["project_id"] = _pick_tag(
                _tag_index(c), project, kinds=("project",), flag="--project"
            )
        entries = get_json(c.get("/memory/recall", params=params))
    if json_mode():
        emit_json(entries)
        return
    if not entries:
        info("[dim]no recalled memories.[/dim]")
        return
    rows: list[tuple[str, ...]] = []
    for e in entries:
        text = str(e.get("text") or "")[:100]
        if include_tags:
            tag_names = ", ".join(t.get("name", "") for t in (e.get("tags") or []))
            rows.append(
                (
                    str(e.get("id", ""))[:8],
                    e.get("origin") or "-",
                    e.get("date") or "",
                    e.get("author") or "-",
                    e.get("reach") or "",
                    tag_names or "-",
                    text,
                )
            )
        else:
            rows.append(
                (
                    str(e.get("id", ""))[:8],
                    e.get("origin") or "-",
                    e.get("date") or "",
                    e.get("author") or "-",
                    e.get("reach") or "",
                    text,
                )
            )
    headers = (
        ["id", "from", "date", "author", "reach", "tags", "snippet"]
        if include_tags
        else ["id", "from", "date", "author", "reach", "snippet"]
    )
    emit_table(None, headers, rows)


@app.command("history")
def history(
    blob_id: str = typer.Argument(..., help="The memory's full id."),
    at: str | None = typer.Option(
        None, "--at", help="Only the text it had then: ISO 8601 with an offset."
    ),
) -> None:
    """What a memory says and what it said: each text with who wrote it and
    when, the one it has now first."""
    with client() as c:
        out = get_json(
            c.get(f"/memory/{blob_id}/history", params={"at": at} if at is not None else {})
        )
    if json_mode():
        emit_json(out)
        return
    versions = out.get("versions") or []
    if not versions:
        info("[dim]no text at that moment.[/dim]")
        return
    emit_table(
        None,
        ["written", "replaced", "author", "model", "text"],
        [
            (
                str(v.get("written_at") or ""),
                str(v.get("replaced_at") or "-"),
                v.get("author") or "-",
                v.get("origin_model_id") or "-",
                str(v.get("text") or ""),
            )
            for v in versions
        ],
    )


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
