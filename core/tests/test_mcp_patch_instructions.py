"""MCP capability-token block tools: upload / get / set / patch recipes.

Each tool mints a real ``mycelium_cap_`` token (so it touches the DB via
``_tenant`` + ``cap_svc.mint``) and returns a ready ``curl`` with that
ephemeral token baked into the Authorization header -- no ``$MYCELIUM_TOKEN``
placeholder and no ``X-Workspace-Id`` (the org is in the token). The
caller's session ``token`` must never leak into the recipe. Synthetic
target ids are enough: ``mint`` does not require the resource to exist.
"""

from __future__ import annotations

import shlex
import uuid
from typing import Any

import pytest
from tests_helpers import stdio_agent

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.services.auth import signup
from mycelium_mcp import server as mcp_server
from mycelium_mcp.gateway import execute_tool


async def _signup() -> tuple[uuid.UUID, uuid.UUID, str]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCPCAP",
        )
    assert r.token is not None
    await stdio_agent(r.token, r.org_id)
    return r.org_id, r.user_id, r.token


async def _refused(tool: str, call: dict[str, Any], argument: str) -> dict[str, str]:
    """What the argument check says of ``argument``, before anything runs."""
    answer = await execute_tool(tool, call)
    assert answer["error"]["code"] == "invalid_arguments", answer
    said: dict[str, str] = answer["error"]["wrong_values"][argument]
    return said


def _assert_capability_curl(out: dict[str, Any], *, method: str, token: str) -> None:
    """Shared invariants: the recipe carries an ephemeral mycelium_cap_ token
    in the Authorization header, never the caller's session token, never a
    $MYCELIUM_TOKEN placeholder or an X-Workspace-Id (the org is in the token),
    and never an S3 URL (gateway rule)."""
    base = get_settings().frontend_base_url.rstrip("/")
    assert out["endpoint"].startswith(f"{base}/api/")
    assert out["method"] == method
    assert out["headers"]["Authorization"].startswith("Bearer mycelium_cap_")
    assert "mycelium_cap_" in out["curl"]
    assert "expires_at" in out
    # The caller's secret session token never leaks.
    assert token not in out["curl"]
    assert token not in repr(out)
    # Capability recipes bake the token in: no placeholder, no workspace header.
    assert "$MYCELIUM_TOKEN" not in out["curl"]
    assert "X-Workspace-Id" not in out["curl"]
    assert "X-Workspace-Id" not in out["headers"]
    # Gateway rule: never an object-store URL.
    assert "amazonaws" not in out["curl"].lower()
    assert "s3" not in out["endpoint"].lower()


async def test_upload_attachment_capability_recipe() -> None:
    org, _user, token = await _signup()
    tid = uuid.uuid4()
    out = await mcp_server.upload_attachment_capability(
        token=token, org_id=str(org), parent_kind="task", parent_id=str(tid)
    )
    assert len(out["uploads"]) == 1
    up = out["uploads"][0]
    _assert_capability_curl(up, method="POST", token=token)
    assert up["file"] is None
    assert f"/api/tasks/{tid}/attachments" in up["endpoint"]
    assert "-X POST" in up["curl"]
    assert "-F 'file=@<path-to-file>'" in up["curl"]
    assert out["max_bytes"] == get_settings().attachment_max_bytes
    assert token not in repr(out)


def _form_value(curl: str) -> str:
    """The ``-F`` value exactly as curl receives it, after the shell unquotes."""
    argv = shlex.split(curl.replace("\\\n", " "))
    return argv[argv.index("-F") + 1]


async def test_upload_attachment_capability_mints_one_token_per_named_file() -> None:
    """Four files, four single-use tokens: one token per upload, because each is
    consumed by the first upload it authenticates. The paths come back filled
    in and typed, so the caller runs the curls as they are."""
    org, _user, token = await _signup()
    tid = uuid.uuid4()
    files = [
        "/home/me/a/fattura.pdf",
        "/home/me/a/scan.png",
        "/home/me/a/estratto.pdf",
        "/home/me/a/x.unknownext",
    ]
    out = await mcp_server.upload_attachment_capability(
        token=token, org_id=str(org), parent_kind="task", parent_id=str(tid), files=files
    )
    uploads = out["uploads"]
    assert [u["file"] for u in uploads] == files
    for u in uploads:
        _assert_capability_curl(u, method="POST", token=token)
    assert len({u["headers"]["Authorization"] for u in uploads}) == len(files)
    assert _form_value(uploads[0]["curl"]) == 'file=@"/home/me/a/fattura.pdf";type=application/pdf'
    assert _form_value(uploads[1]["curl"]) == 'file=@"/home/me/a/scan.png";type=image/png'
    # No type is guessed for an unknown extension: the server sniffs the bytes.
    assert _form_value(uploads[3]["curl"]) == 'file=@"/home/me/a/x.unknownext"'


async def test_upload_attachment_capability_quotes_a_hostile_path() -> None:
    """A path is user data reaching a shell, and then curl's own ``-F`` parser,
    which splits an unquoted value on ``;`` and ``,``. Both layers must read
    the path back whole: the shell through ``shlex.quote``, curl through its
    double quotes with ``\\`` and ``"`` escaped.

    Observed failing (2026-11-22) with the path interpolated into single
    quotes and left unescaped inside curl's double quotes."""
    org, _user, token = await _signup()
    path = """/home/me/it's a;b,"c" $(touch pwned) `id`.pdf"""
    out = await mcp_server.upload_attachment_capability(
        token=token, org_id=str(org), parent_kind="note", parent_id=str(uuid.uuid4()), files=[path]
    )
    value = _form_value(out["uploads"][0]["curl"])
    escaped = path.replace('"', '\\"')
    assert value == f'file=@"{escaped}";type=application/pdf'


@pytest.mark.parametrize("files", [[], [f"/home/me/f{i}.pdf" for i in range(21)]])
async def test_upload_attachment_capability_bounds_the_batch(files: list[str]) -> None:
    """The refusal carries the limit and what to do with the rest."""
    said = await _refused(
        "upload_attachment_capability",
        {"parent_kind": "task", "parent_id": str(uuid.uuid4()), "files": files},
        "files",
    )
    assert ("at least 1" if not files else "at most 20") in said["why"]
    assert "the rest go in another call" in said["about"]
    assert "Leave it out" in said["about"]


async def test_upload_attachment_capability_rejects_bad_parent() -> None:
    said = await _refused(
        "upload_attachment_capability",
        {"parent_kind": "widget", "parent_id": str(uuid.uuid4())},
        "parent_kind",
    )
    assert said["expected"] == "one of 'note', 'task'"


async def test_get_note_part_body_capability_recipe() -> None:
    org, _user, token = await _signup()
    nid, pid = uuid.uuid4(), uuid.uuid4()
    out = await mcp_server.get_note_part_body_capability(
        token=token, org_id=str(org), note_id=str(nid), part_id=str(pid)
    )
    _assert_capability_curl(out, method="GET", token=token)
    assert f"/api/notes/{nid}/parts/{pid}/body/raw" in out["endpoint"]
    # download recipe dumps headers (-D -) so the caller captures the base gate
    assert "-D -" in out["curl"]
    assert "-o <path-to-file>" in out["curl"]


async def test_patch_note_part_body_capability_recipe() -> None:
    org, _user, token = await _signup()
    nid, pid = uuid.uuid4(), uuid.uuid4()
    digest = "a" * 64
    out = await mcp_server.patch_note_part_body_capability(
        token=token,
        org_id=str(org),
        note_id=str(nid),
        part_id=str(pid),
        expected_version=7,
        base_sha256=digest,
    )
    _assert_capability_curl(out, method="POST", token=token)
    assert f"/api/notes/{nid}/parts/{pid}/body/patch" in out["endpoint"]
    assert "expected_version=7" in out["endpoint"]
    assert f"base_sha256={digest}" in out["endpoint"]
    assert "-X POST" in out["curl"]
    assert "--data-binary @<path-to-patch.diff>" in out["curl"]
    assert out["headers"]["Content-Type"] == "text/x-diff"
    assert out["max_bytes"] == get_settings().note_patch_max_bytes


@pytest.mark.parametrize(
    "kind, collection, leaf, write_method",
    [
        ("task_description", "tasks", "description", "PUT"),
        ("annotation", "annotations", "body", "PATCH"),
    ],
)
async def test_text_block_capability_recipes(
    kind: str, collection: str, leaf: str, write_method: str
) -> None:
    org, _user, token = await _signup()
    rid = uuid.uuid4()
    digest = "b" * 64

    get_out = await mcp_server.get_text_block_capability(
        token=token, org_id=str(org), kind=kind, resource_id=str(rid)
    )
    _assert_capability_curl(get_out, method="GET", token=token)
    assert f"/api/{collection}/{rid}/{leaf}/raw" in get_out["endpoint"]
    assert "-D -" in get_out["curl"]

    set_out = await mcp_server.set_text_block_capability(
        token=token, org_id=str(org), kind=kind, resource_id=str(rid), expected_version=3
    )
    _assert_capability_curl(set_out, method=write_method, token=token)
    assert f"/api/{collection}/{rid}/{leaf}/stream" in set_out["endpoint"]
    assert "expected_version=3" in set_out["endpoint"]
    assert "--data-binary @<path-to-file>" in set_out["curl"]

    patch_out = await mcp_server.patch_text_block_capability(
        token=token,
        org_id=str(org),
        kind=kind,
        resource_id=str(rid),
        expected_version=3,
        base_sha256=digest,
    )
    _assert_capability_curl(patch_out, method="POST", token=token)
    assert f"/api/{collection}/{rid}/{leaf}/patch" in patch_out["endpoint"]
    assert f"base_sha256={digest}" in patch_out["endpoint"]
    assert patch_out["headers"]["Content-Type"] == "text/x-diff"


@pytest.mark.parametrize("verb", ["get", "set", "patch"])
async def test_text_block_capability_rejects_note_part_kind(verb: str) -> None:
    """Note parts have a two-id path and tools of their own, which the refusal
    names."""
    said = await _refused(
        f"{verb}_text_block_capability",
        {"kind": "note_part", "resource_id": str(uuid.uuid4())},
        "kind",
    )
    assert said["expected"] == "one of 'task_description', 'annotation'"
    way_out = f"{verb}_note_part_body_capability"
    assert way_out in said["about"]
    assert way_out in mcp_server.mcp._tool_manager._tools
