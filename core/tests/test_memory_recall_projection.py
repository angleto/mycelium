"""Compact recall projection shared across whoami, MCP, REST, and CLI (task 53d0e70c).

Verifies:
1. Five realistic entries (200-char truncated snippets, multiple tags per blob)
   serialize in ``whoami`` ``memory_lane.recall`` under 2,000 JSON characters
   (down from the 5,402-char production baseline) and omit ``tags`` by default.
2. ``project_recall(..., include_tags=False)`` does not query ``tags_by_blob``
   at all, while ``include_tags=True`` and ``memory_get_blob`` return tags on
   demand.
3. MCP ``whoami``, MCP ``memory_recall``, REST ``GET /memory/recall``, and CLI
   ``mycelium --json memory recall`` produce the exact same JSON projection
   from one core function, for both ``include_tags=False`` and ``True``, and
   for both ``user`` and ``ai_assistant`` authors.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from _fake_embedder import FakeEmbedder
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from mycelium_api.main import app as fastapi_app
from mycelium_cli.cmds import search as search_cmd
from mycelium_cli.main import app as cli_app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.agent_token import AgentToken
from mycelium_core.models.ai_assistant import AiAssistant
from mycelium_core.models.memory_blob import Reach
from mycelium_core.models.tag import TagKind
from mycelium_core.models.user import User
from mycelium_core.services import auth as auth_svc
from mycelium_core.services import identities, taxonomy
from mycelium_core.services import memory as memory_svc
from mycelium_core.services.auth import signup
from mycelium_mcp.server import _PRINCIPAL, memory_get_blob, whoami
from mycelium_mcp.tools_memory import TOOLS as MEMORY_TOOLS


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


@pytest.fixture
def _fake_embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _seed_workspace_with_assistant() -> tuple[
    uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, str
]:
    """Create a workspace, a user, an assistant with identity, and a bound token."""
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="RECALL")
    org, user = r.org_id, r.user_id
    handle = f"agent-{uuid.uuid4().hex[:8]}"
    async with tenant_session(str(org), str(user)) as s:
        assistant = AiAssistant(
            org_id=org,
            user_id=user,
            label="Claude",
            handle=handle,
            scope=["search:read", "memory:read", "memory:write", "tasks:read"],
            is_active=True,
        )
        s.add(assistant)
        await s.flush()
        ident = await identities.ensure_for_ai_assistant(s, org_id=org, assistant_id=assistant.id)
        tok = AgentToken(
            org_id=org,
            user_id=user,
            name="recall-test-token",
            prefix=f"mycelium_at_{secrets.token_hex(4)}",
            token_hash=secrets.token_bytes(32),
            scope="mcp",
            assistant_id=assistant.id,
        )
        s.add(tok)
        await s.flush()
        token_id = tok.id
        assistant_identity_id = ident.id
    return org, user, token_id, assistant_identity_id, handle


async def test_whoami_five_fixed_entries_under_2000_chars_and_omit_tags(
    _fake_embedder: None,
) -> None:
    """Acceptance gate 1: 5 realistic heavily-tagged agent-lane memories with
    long bodies (>200 chars each) stay strictly under 2,000 JSON characters in
    ``whoami`` ``memory_lane.recall``, carrying only the compact projection."""
    org, user, token_id, assistant_identity_id, handle = await _seed_workspace_with_assistant()

    async with tenant_session(str(org), str(user)) as s:
        proj_a = await taxonomy.create_project(s, org_id=org, actor_id=user, name="mycelium")
        proj_b = await taxonomy.create_project(s, org_id=org, actor_id=user, name="symbolum")
        # Attach 5 topic/domain tags (with colors) to every blob so the old
        # projection would have emitted 7 tags per entry (project + channel + 5).
        extra_tags = []
        for idx in range(5):
            t = await taxonomy.create_tag(
                s,
                org_id=org,
                actor_id=user,
                kind=TagKind.generic,
                name=f"memory-audit-tag-{idx}",
                color="#9a63ee",
            )
            extra_tags.append(t.id)

        fixed_entries = [
            (proj_a.id, assistant_identity_id, Reach.workspace, "alpha-one"),
            (proj_a.id, None, Reach.project, "beta-two"),
            (proj_b.id, assistant_identity_id, Reach.workspace, "gamma-three"),
            (proj_b.id, None, Reach.workspace, "delta-four"),
            (proj_a.id, assistant_identity_id, Reach.project, "epsilon-five"),
        ]
        written_ids: dict[str, uuid.UUID] = {}
        full_lengths: dict[str, int] = {}
        for project_id, author_id, reach, slug in fixed_entries:
            body = (
                f"{handle} memory index protocol operational state {slug}: "
                + f"lesson verified in postgres for {slug} across workspace recall. " * 6
            )
            assert len(body) > 250
            blob = await memory_svc.write_blob(
                s,
                org_id=org,
                actor_id=user,
                project_id=project_id,
                text_body=body,
                operation_id=f"w-five-{slug}",
                namespace="agent",
                channel_key="agent",
                tag_ids=extra_tags,
                created_by_identity_id=author_id,
                reach=reach,
            )
            written_ids[slug] = blob.id
            full_lengths[slug] = len(body)

    reset = _PRINCIPAL.set((user, org, token_id))
    try:
        me = await whoami("", "")
    finally:
        _PRINCIPAL.reset(reset)

    recall = me["memory_lane"]["recall"]
    assert len(recall) == 5

    # Both default JSON and compact JSON must stay strictly below 2,000 chars.
    wire_compact = json.dumps(recall, separators=(",", ":"))
    wire_default = json.dumps(recall)
    assert len(wire_compact) < 2000, f"compact JSON is {len(wire_compact)} chars (>= 2000)"
    assert len(wire_default) < 2000, f"default JSON is {len(wire_default)} chars (>= 2000)"

    expected_keys = {
        "id",
        "origin",
        "date",
        "author",
        "reach",
        "text",
        "text_truncated",
        "text_chars",
    }
    by_id = {entry["id"]: entry for entry in recall}
    assert set(by_id) == {str(bid) for bid in written_ids.values()}

    for entry in recall:
        assert set(entry.keys()) == expected_keys
        assert "tags" not in entry
        assert "blob" not in entry
        assert "from_projects" not in entry
        assert len(entry["date"]) == 10
        assert len(entry["text"]) == 200
        assert entry["text_truncated"] is True

    assert by_id[str(written_ids["alpha-one"])]["origin"] == "mycelium"
    assert by_id[str(written_ids["alpha-one"])]["author"] == "ai_assistant"
    assert by_id[str(written_ids["alpha-one"])]["reach"] == "workspace"
    assert by_id[str(written_ids["alpha-one"])]["text_chars"] == full_lengths["alpha-one"]

    assert by_id[str(written_ids["beta-two"])]["origin"] == "mycelium"
    assert by_id[str(written_ids["beta-two"])]["author"] == "user"
    assert by_id[str(written_ids["beta-two"])]["reach"] == "project"

    assert by_id[str(written_ids["gamma-three"])]["origin"] == "symbolum"
    assert by_id[str(written_ids["gamma-three"])]["author"] == "ai_assistant"


async def test_tags_are_loaded_only_on_demand_and_not_queried_by_default(
    _fake_embedder: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default projection skips ``tags_by_blob`` altogether; requesting
    ``include_tags=True`` or opening the blob via ``memory_get_blob`` returns
    the attached tags."""
    org, user, _token_id, _assistant_identity_id, _handle = await _seed_workspace_with_assistant()

    async with tenant_session(str(org), str(user)) as s:
        topic = await taxonomy.create_tag(
            s,
            org_id=org,
            actor_id=user,
            kind=TagKind.generic,
            name="on-demand-topic",
            color="#123456",
        )
        blob = await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body="short projectless operational note",
            operation_id="w-ondemand",
            namespace="agent",
            channel_key="agent",
            tag_ids=[topic.id],
            reach=Reach.workspace,
        )
        blob_id = blob.id

        calls = 0
        orig_tags_by_blob = memory_svc.tags_by_blob

        async def _spy_tags_by_blob(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            return await orig_tags_by_blob(*args, **kwargs)

        monkeypatch.setattr(memory_svc, "tags_by_blob", _spy_tags_by_blob)

        compact = await memory_svc.project_recall(s, [blob], include_tags=False)
        assert calls == 0
        assert len(compact) == 1
        d = compact[0].to_dict()
        assert "tags" not in d
        assert "origin" not in d
        assert "text_truncated" not in d
        assert "text_chars" not in d
        assert d["author"] == "user"

        with_tags = await memory_svc.project_recall(s, [blob], include_tags=True)
        assert calls == 1
        d_tags = with_tags[0].to_dict()
        assert "tags" in d_tags
        assert any(t["name"] == "on-demand-topic" for t in d_tags["tags"])

    # memory_get_blob still returns full text + tags.
    reset = _PRINCIPAL.set((user, org, None))
    try:
        full = await memory_get_blob("", "", str(blob_id))
    finally:
        _PRINCIPAL.reset(reset)
    assert full["text"] == "short projectless operational note"
    assert any(t["name"] == "on-demand-topic" for t in full["tags"])


async def test_mcp_rest_and_cli_return_identical_compact_projection(
    _fake_embedder: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance gate 2: MCP (``whoami`` and ``memory_recall``), REST
    (``GET /memory/recall``), and CLI (``mycelium --json memory recall``)
    return the exact same JSON projection from ``memory.project_recall``."""
    org, user, _token_id, assistant_identity_id, _handle = await _seed_workspace_with_assistant()

    async with tenant_session(str(org), str(user)) as s:
        proj = await taxonomy.create_project(s, org_id=org, actor_id=user, name="humus")
        colored_tag = await taxonomy.create_tag(
            s,
            org_id=org,
            actor_id=user,
            kind=TagKind.generic,
            name="parity-colored",
            color="#abcdef",
        )
        plain_tag = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="parity-plain", color=None
        )
        # 1. Long truncated entry with project, ai_assistant author, colored + plain tags.
        await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=proj.id,
            text_body=(
                "agent memory index protocol operational state parity-long: "
                + "identical projection across mcp rest cli surfaces. " * 6
            ),
            operation_id="w-parity-long",
            namespace="agent",
            channel_key="agent",
            tag_ids=[colored_tag.id, plain_tag.id],
            created_by_identity_id=assistant_identity_id,
            reach=Reach.workspace,
        )
        # 2. Short non-truncated entry without project, user author.
        await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body="agent memory index protocol operational state parity-short",
            operation_id="w-parity-short",
            namespace="agent",
            channel_key="agent",
            reach=Reach.project,
        )

    # 1. MCP whoami (human / user principal, matching the JWT used on REST below).
    reset = _PRINCIPAL.set((user, org, None))
    try:
        me = await whoami("", "")
        whoami_entries = me["memory_lane"]["recall"]
        mcp_compact = await MEMORY_TOOLS["memory_recall"]("", "")
        mcp_with_tags = await MEMORY_TOOLS["memory_recall"]("", "", include_tags=True)
    finally:
        _PRINCIPAL.reset(reset)

    assert len(whoami_entries) == 2
    assert mcp_compact == whoami_entries

    # 2. REST GET /memory/recall (compact and include_tags=true).
    async with admin_session() as s:
        jwt_token = (
            await auth_svc._issue_login_pair(s, user=await s.get_one(User, user))
        ).access_token
    headers = {"Authorization": f"Bearer {jwt_token}", "X-Workspace-Id": str(org)}
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as c:
        r_compact = await c.get("/memory/recall", headers=headers)
        assert r_compact.status_code == 200, r_compact.text
        rest_compact = r_compact.json()

        r_tags = await c.get("/memory/recall", headers=headers, params={"include_tags": "true"})
        assert r_tags.status_code == 200, r_tags.text
        rest_with_tags = r_tags.json()

    assert rest_compact == whoami_entries
    assert rest_compact == mcp_compact
    assert rest_with_tags == mcp_with_tags
    assert all("tags" not in e for e in rest_compact)
    assert all("tags" in e for e in rest_with_tags)

    # 3. CLI ``mycelium --json memory recall`` (default and ``--include-tags``).
    captured: list[tuple[str, dict[str, str]]] = []

    def _cli_handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.url.path, dict(request.url.params)))
        if request.url.params.get("include_tags") == "true":
            return httpx.Response(200, json=rest_with_tags)
        return httpx.Response(200, json=rest_compact)

    @contextlib.contextmanager
    def _stub_client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
        with httpx.Client(
            transport=httpx.MockTransport(_cli_handler), base_url="http://test"
        ) as cl:
            yield cl

    monkeypatch.setattr(search_cmd, "client", _stub_client)
    runner = CliRunner()

    res_compact = runner.invoke(cli_app, ["--json", "memory", "recall"])
    assert res_compact.exit_code == 0, res_compact.output
    cli_compact = json.loads(res_compact.stdout)

    res_tags = runner.invoke(cli_app, ["--json", "memory", "recall", "--include-tags"])
    assert res_tags.exit_code == 0, res_tags.output
    cli_with_tags = json.loads(res_tags.stdout)

    assert captured[0][0] == "/memory/recall"
    assert captured[0][1]["include_tags"] == "false"
    assert captured[1][0] == "/memory/recall"
    assert captured[1][1]["include_tags"] == "true"
    assert cli_compact == rest_compact == mcp_compact == whoami_entries
    assert cli_with_tags == rest_with_tags == mcp_with_tags


async def test_memory_recall_rest_enforces_search_read_scope(_fake_embedder: None) -> None:
    """``GET /memory/recall`` inherits ``search:read`` from ``memory.recall``:
    an assistant holding only ``tasks:read`` is refused (403), while one
    holding ``search:read`` succeeds (200)."""
    from mycelium_core.services import agent_tokens as tok_svc

    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="RECALL-SCOPE")
    org, user = r.org_id, r.user_id

    async with tenant_session(str(org), str(user)) as s:
        narrow_assistant = AiAssistant(
            org_id=org,
            user_id=user,
            label="TasksOnly",
            handle=f"tasks-only-{uuid.uuid4().hex[:6]}",
            scope=["tasks:read"],
            is_active=True,
        )
        search_assistant = AiAssistant(
            org_id=org,
            user_id=user,
            label="SearchReader",
            handle=f"search-ok-{uuid.uuid4().hex[:6]}",
            scope=["search:read"],
            is_active=True,
        )
        s.add_all([narrow_assistant, search_assistant])
        await s.flush()
        mint_narrow = await tok_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            name="narrow",
            assistant_id=narrow_assistant.id,
        )
        mint_search = await tok_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            name="search",
            assistant_id=search_assistant.id,
        )
        raw_narrow = mint_narrow.raw
        raw_search = mint_search.raw

    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as c:
        denied = await c.get(
            "/memory/recall",
            headers={"Authorization": f"Bearer {raw_narrow}", "X-Workspace-Id": str(org)},
        )
        assert denied.status_code == 403, denied.text

        allowed = await c.get(
            "/memory/recall",
            headers={"Authorization": f"Bearer {raw_search}", "X-Workspace-Id": str(org)},
        )
        assert allowed.status_code == 200, allowed.text
        assert isinstance(allowed.json(), list)
