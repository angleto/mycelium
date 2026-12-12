"""REST-side scope enforcement for scoped assistants (task c19f2f63, enabler B).

The MCP gateway gates every tool against the assistant's scope. These tokens also
authenticate here, so without the same gate a scoped assistant just stops speaking
MCP and regains full access -- the boundary would be a preference, not a permission.

Covered: the drift guard (the map matches the live route table), the
privilege-escalation fence (a scoped assistant must not be able to widen its own
scope), cross-surface consistency with TOOL_SCOPES, and the live 403 through a real
agent token over the real app.
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api import route_scopes
from mycelium_api.app import create_app
from mycelium_api.main import app
from mycelium_api.route_scopes import (
    HUMAN_ONLY,
    META,
    PUBLIC,
    ROUTE_SCOPES,
    agent_permits,
    scope_permits,
)
from mycelium_core.mcp_scopes import VALID_SCOPE_KEYS
from mycelium_mcp.tool_scopes import TOOL_SCOPES


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _live_routes() -> set[tuple[str, str]]:
    a = create_app()
    out: set[tuple[str, str]] = set()
    for r in a.routes:
        methods = getattr(r, "methods", None)
        path = getattr(r, "path", None)
        if not methods or not path:
            continue
        for m in methods - {"HEAD", "OPTIONS"}:
            out.add((m, path))
    return out


# --------------------------------------------------------------------------
# Drift guard + map invariants
# --------------------------------------------------------------------------


def test_route_scopes_covers_every_live_route() -> None:
    """Fail-closed means an unmapped route is DENIED, so a route added without a
    scope entry would silently become unreachable for every scoped assistant.
    Catch it here instead."""
    live = _live_routes()
    mapped = set(ROUTE_SCOPES)
    missing = live - mapped
    stale = mapped - live
    assert not missing, f"routes missing a ROUTE_SCOPES entry: {sorted(missing)}"
    assert not stale, f"stale ROUTE_SCOPES entries (route no longer exists): {sorted(stale)}"


def test_route_scopes_reference_only_catalog_keys() -> None:
    # The sentinels are enumerated rather than "anything that is not a str":
    # a value that is neither a sentinel nor a key must still fall through to
    # the check below and fail, or a typo'd sentinel silently opens a route.
    sentinels = (PUBLIC, HUMAN_ONLY, META)
    bad: dict[tuple[str, str], list[str]] = {}
    for k, v in ROUTE_SCOPES.items():
        if any(v is sentinel for sentinel in sentinels):
            continue
        # A value is a single key or an any-of frozenset (kind multiplexer);
        # every member must be a real catalog key.
        keys = v if isinstance(v, frozenset) else {v}
        outside = {str(x) for x in keys if x not in VALID_SCOPE_KEYS}
        if outside:
            bad[k] = sorted(outside)
    assert not bad, f"ROUTE_SCOPES references keys absent from SCOPE_CATALOG: {bad}"


def test_link_multiplexer_routes_use_any_of() -> None:
    """Review #5: the note<->task link routes cannot map to one key (subject is
    a notes:write op, artifact a tasks:write one), so the gate uses an any-of
    frozenset and the handler enforces the exact key per kind."""
    for path in ("/notes/{note_id}/task-links", "/tasks/{task_id}/note-links"):
        req = ROUTE_SCOPES[("POST", path)]
        assert isinstance(req, frozenset)
        assert req == {"notes:write", "tasks:write"}
        # any-of: holding either key passes the coarse gate, holding neither fails
        assert scope_permits("POST", path, ["notes:write"])
        assert scope_permits("POST", path, ["tasks:write"])
        assert not scope_permits("POST", path, ["notes:read"])


def test_credential_and_assistant_routes_are_human_only() -> None:
    """The privilege-escalation fence. An assistant that could PATCH its own row
    would simply widen its own scope and undo the whole boundary; one that could
    mint an agent token would hand itself a fresh, unscoped credential."""
    for method, path in (
        ("POST", "/ai-assistants"),
        ("PATCH", "/ai-assistants/{assistant_id}"),
        ("DELETE", "/ai-assistants/{assistant_id}"),
        ("POST", "/ai-assistants/{assistant_id}/rotate"),
        ("POST", "/agent-tokens"),
    ):
        assert ROUTE_SCOPES.get((method, path)) is HUMAN_ONLY, f"{method} {path} must be HUMAN_ONLY"


def test_taxonomy_review_route_remaps() -> None:
    """Taxonomy review (task c19f2f63): the read-only notification routes moved
    off notifications:write onto the new notifications:read, and the search
    click write moved off search:read onto the new search:write."""
    for method, path in (
        ("GET", "/notifications"),
        ("GET", "/notifications/prefs"),
        ("GET", "/notifications/push/vapid-public-key"),
        ("GET", "/tasks/{task_id}/reminders"),
    ):
        assert ROUTE_SCOPES[(method, path)] == "notifications:read", (method, path)
    assert ROUTE_SCOPES[("POST", "/search/click")] == "search:write"


def test_rest_and_mcp_agree_on_equivalent_operations() -> None:
    """Cross-surface consistency: the same operation must cost the same key on
    both surfaces, or the cheaper one becomes the bypass."""
    for (method, path), tool in (
        (("GET", "/tasks"), "list_tasks"),
        (("POST", "/tasks"), "create_task"),
        (("GET", "/notes"), "list_notes"),
        (("POST", "/notes"), "create_note"),
        # The destructive pairs, where a divergence costs the most: the
        # part PURGE is the danger key on both surfaces, and the
        # restorable trash/restore pair is an ordinary note write on both.
        (("DELETE", "/notes/{note_id}/parts/{part_id}"), "delete_note_part"),
        (("POST", "/notes/{note_id}/parts/{part_id}/trash"), "trash_note_part"),
        (("POST", "/notes/{note_id}/parts/{part_id}/restore"), "restore_note_part"),
        (("GET", "/notes/{note_id}/parts:trashed"), "list_trashed_note_parts"),
    ):
        assert ROUTE_SCOPES.get((method, path)) == TOOL_SCOPES[tool], (
            f"{method} {path} and MCP {tool} disagree"
        )


def test_comment_writes_reach_the_same_rows_on_both_surfaces() -> None:
    """The annotation body/lifecycle writes are an any-of pair, not a single
    key, because the MCP twins are split across the two families that both
    address the same ``comments`` rows: ``update_comment`` / ``delete_comment``
    / ``restore_comment`` / ``replace_in_comment`` cost comments:write, while
    ``edit_annotation`` / ``delete_annotation`` cost annotations:write. Mapping
    the REST routes to one key would make whichever surface is cheaper the
    bypass; the any-of makes them agree by construction."""
    for method, path in (
        ("PATCH", "/annotations/{annotation_id}"),
        ("DELETE", "/annotations/{annotation_id}"),
        ("POST", "/annotations/{annotation_id}/body/patch"),
        ("POST", "/annotations/{annotation_id}/body/replace"),
        ("PATCH", "/annotations/{annotation_id}/body/stream"),
        ("POST", "/annotations/{annotation_id}/restore"),
    ):
        req = ROUTE_SCOPES[(method, path)]
        assert isinstance(req, frozenset), (method, path)
        assert req == {"annotations:write", "comments:write"}, (method, path)
        assert scope_permits(method, path, ["comments:write"])
        assert scope_permits(method, path, ["annotations:write"])
        assert not scope_permits(method, path, ["annotations:read"])
    # Both MCP families really do target the same rows, which is why the
    # any-of is the honest mapping rather than a widening.
    assert TOOL_SCOPES["update_comment"] == "comments:write"
    assert TOOL_SCOPES["edit_annotation"] == "annotations:write"


# --------------------------------------------------------------------------
# scope_permits semantics
# --------------------------------------------------------------------------


def test_no_scope_is_unrestricted() -> None:
    """A human session carries no scope list and reaches every route, the
    HUMAN_ONLY ones included: they exist for it."""
    assert scope_permits("POST", "/tasks", None)
    assert scope_permits("PATCH", "/ai-assistants/{assistant_id}", None)
    assert scope_permits("GET", "/a/route/that/does/not/exist", None)


def test_bare_agent_credential_holds_every_key_but_never_human_only() -> None:
    """A stored agent token with no scope list is not a person, whoever minted
    it: every agent session on the machine can read it. So it keeps every
    scope key and loses exactly the routes reserved to a person."""
    assert agent_permits("POST", "/tasks", None)
    assert agent_permits("DELETE", "/tasks/{task_id}", None)
    assert not agent_permits("POST", "/agent-tokens", None)
    assert not agent_permits("PATCH", "/ai-assistants/{assistant_id}", None)
    assert not agent_permits("POST", "/auth/device/approve", None)
    assert not agent_permits("PATCH", "/admin/users/{user_id}", None)
    assert not agent_permits("POST", "/mfa/disable", None)


def test_scoped_agent_credential_matches_scope_permits() -> None:
    """With a scope list the two predicates are one: nothing changes for an
    assistant."""
    for method, path in [("GET", "/tasks"), ("POST", "/tasks"), ("POST", "/agent-tokens")]:
        for scope in (["tasks:read"], sorted(VALID_SCOPE_KEYS), []):
            assert agent_permits(method, path, scope) == scope_permits(method, path, scope)


def test_scoped_assistant_is_confined() -> None:
    assert scope_permits("GET", "/tasks", ["tasks:read"])
    assert not scope_permits("POST", "/tasks", ["tasks:read"])


def test_human_only_and_unmapped_are_denied_even_with_every_scope() -> None:
    every = sorted(VALID_SCOPE_KEYS)
    assert not scope_permits("PATCH", "/ai-assistants/{assistant_id}", every)
    assert not scope_permits("GET", "/not/a/real/route", every)


def test_public_routes_stay_open() -> None:
    assert scope_permits("GET", "/healthz", [])
    assert route_scopes.required_scope("GET", "/healthz") is PUBLIC


# --------------------------------------------------------------------------
# Live enforcement through the real app
# --------------------------------------------------------------------------


async def _signup_owner(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={"email": _email(), "password": "pw-strong-123", "workspace_name": "SCOPE"},
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _assistant_headers(
    c: AsyncClient, owner: dict[str, str], scope: list[str]
) -> dict[str, str]:
    created = (
        await c.post(
            "/ai-assistants",
            headers=owner,
            json={"label": "A", "handle": f"a{uuid.uuid4().hex[:8]}", "scope": scope},
        )
    ).json()
    return {
        "Authorization": f"Bearer {created['raw_secret']}",
        "X-Workspace-Id": owner["X-Workspace-Id"],
    }


async def test_scoped_assistant_token_is_confined_over_http() -> None:
    """End to end: a read-only assistant can read tasks and nothing else -- and
    critically cannot reach the route that would widen its own scope."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        workspace_id = owner["X-Workspace-Id"]

        created = (
            await c.post(
                "/ai-assistants",
                headers=owner,
                json={
                    "label": "Reader",
                    "handle": f"r{uuid.uuid4().hex[:8]}",
                    "scope": ["tasks:read"],
                },
            )
        ).json()
        assert "raw_secret" in created, created
        agent_headers = {
            "Authorization": f"Bearer {created['raw_secret']}",
            "X-Workspace-Id": workspace_id,
        }

        # In scope: unchanged behaviour.
        r = await c.get("/tasks", headers=agent_headers)
        assert r.status_code == 200, r.text

        # Out of scope: denied, with the stable machine code.
        r = await c.post("/tasks", headers=agent_headers, json={"title": "nope"})
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.scope_denied"

        # The escalation route: denied even though it is "just" a write on a
        # row this assistant owns. Pre-fix this let a scoped assistant grant
        # itself every scope and walk out of the boundary.
        r = await c.patch(
            f"/ai-assistants/{created['assistant']['id']}",
            headers=agent_headers,
            json={"scope": sorted(VALID_SCOPE_KEYS)},
        )
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.person_only"


async def _bare_token(
    c: AsyncClient, owner: dict[str, str], name: str
) -> tuple[str, dict[str, str]]:
    """Mint a bare agent token the way ``mycelium auth login`` does."""
    mint = (
        await c.post("/agent-tokens", headers=owner, json={"name": name, "scope": "cli"})
    ).json()
    return str(mint["id"]), {
        "Authorization": f"Bearer {mint['raw']}",
        "X-Workspace-Id": owner["X-Workspace-Id"],
        "X-Workspace-Role": "owner",
    }


async def test_bare_agent_token_keeps_its_work_but_not_human_only_routes() -> None:
    """The CLI's stored PAT keeps ordinary work and loses the routes reserved
    to a person: an agent session holding it could otherwise mint credentials,
    widen assistants, approve devices and change MFA on the owner's account."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        _tid, pat = await _bare_token(c, owner, "cli")

        # Its work on a task is done as a worker it opens (docs/adr/0115).
        worker = await c.post("/tasks/workers", headers=pat, json={"label": "shell"})
        assert worker.status_code == 200, worker.text
        as_worker = pat | {"X-Mycelium-Worker": worker.json()["id"]}
        r = await c.post("/tasks", headers=as_worker, json={"title": "allowed"})
        assert r.status_code in (200, 201), r.text

        r = await c.post("/agent-tokens", headers=pat, json={"name": "x", "scope": "cli"})
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.person_only"

        r = await c.post(
            "/ai-assistants",
            headers=pat,
            json={"label": "W", "handle": f"w{uuid.uuid4().hex[:8]}", "scope": ["tasks:read"]},
        )
        assert r.status_code == 403, r.text

        r = await c.get("/workspaces", headers=pat)
        assert r.status_code == 403, r.text

        r = await c.post("/mfa/setup", headers=pat)
        assert r.status_code == 403, r.text

        # The person's own session is unaffected.
        r = await c.get("/workspaces", headers=owner)
        assert r.status_code == 200, r.text


async def test_an_agent_token_may_revoke_itself_and_nothing_else() -> None:
    """Revoking itself only removes authority, and ``mycelium auth logout
    --revoke`` depends on it. Revoking ANOTHER credential is administering
    credentials, which stays a person's act."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        tid_a, pat_a = await _bare_token(c, owner, "a")
        tid_b, _pat_b = await _bare_token(c, owner, "b")

        r = await c.delete(f"/agent-tokens/{tid_b}", headers=pat_a)
        assert r.status_code == 403, r.text

        r = await c.delete(f"/agent-tokens/{tid_a}", headers=pat_a)
        assert r.status_code == 204, r.text

        r = await c.get("/tasks", headers=pat_a)
        assert r.status_code == 401, r.text

        # B was never touched.
        listed = (await c.get("/agent-tokens", headers=owner)).json()
        by_id = {str(t["id"]): t for t in listed}
        assert by_id[tid_b]["revoked_at"] is None


async def test_gate_covers_route_that_bypasses_tenant_ctx() -> None:
    """POST /notes/quick-create resolves the bearer itself and opens its own
    tenant session on the token's home workspace, bypassing the tenant_ctx
    dependency chain and X-Workspace-Id. A gate hooked onto tenant_ctx would silently miss it. The
    APP-level dependency runs before any of that, so a scoped assistant is
    denied here exactly like on the ordinary routes -- this is the reason the
    gate is app-level rather than folded into current_claims/tenant_ctx."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        created = (
            await c.post(
                "/ai-assistants",
                headers=owner,
                json={
                    "label": "Reader",
                    "handle": f"r{uuid.uuid4().hex[:8]}",
                    "scope": ["tasks:read"],
                },
            )
        ).json()
        agent_headers = {
            "Authorization": f"Bearer {created['raw_secret']}",
            "X-Workspace-Id": owner["X-Workspace-Id"],
        }
        # notes:write route, and this assistant only holds tasks:read. The gate
        # must 403 BEFORE the endpoint's admin_session runs.
        r = await c.post("/notes/quick-create", headers=agent_headers, json={"text": "x"})
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.scope_denied"


async def test_accepting_a_suggestion_needs_the_target_family_write_scope() -> None:
    """Propose-then-accept was a working bypass: accepting splices the proposed
    text INTO the note/task body, so ``comments:write`` (enough to REACH the
    accept route) must not be enough to accept -- the caller also needs write on
    the target family. This fence lives in the service, so it holds identically
    on the MCP tool. Denial changes nothing, so the same suggestion version is
    still acceptable by the properly-scoped assistant afterwards."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        # Owner (full access) seeds a note part and a suggestion on it.
        note = (
            await c.post(
                "/notes", headers=owner, json={"kind": "text", "text": "The quick brown fox jumps."}
            )
        ).json()
        pid = (await c.get(f"/notes/{note['id']}", headers=owner)).json()["parts"][0]["id"]
        sug = (
            await c.post(
                "/annotations/suggestion",
                headers=owner,
                json={
                    "doc_kind": "note_part",
                    "doc_id": pid,
                    "original_text": "quick brown fox",
                    "proposed_text": "lazy dog",
                    "rationale": "shorter",
                },
            )
        ).json()

        # ``comments:write`` alone is refused, as it always was.
        commenter = await _assistant_headers(c, owner, ["comments:write"])
        r = await c.post(
            f"/annotations/{sug['id']}/accept",
            headers=commenter,
            json={"expected_version": sug["version"]},
        )
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.person_only"
        # Nothing changed: the body is untouched and the suggestion still open.
        body = (await c.get(f"/notes/{note['id']}", headers=owner)).json()["parts"][0]["body"]
        assert body == "The quick brown fox jumps."

        # And so is the assistant that holds BOTH keys, which used to be the
        # combination that let it through. That is the change (task ce3b244b):
        # disposing of a suggestion is no longer a matter of holding enough
        # scope, it is not an assistant's act at all. The server's own
        # instructions have said so to every client all along -- agents
        # "PROPOSE, never impose" -- while the map let whoever proposed
        # dispose.
        editor = await _assistant_headers(c, owner, ["comments:write", "notes:write"])
        r = await c.post(
            f"/annotations/{sug['id']}/accept",
            headers=editor,
            json={"expected_version": sug["version"]},
        )
        assert r.status_code == 403, r.text
        body = (await c.get(f"/notes/{note['id']}", headers=owner)).json()["parts"][0]["body"]
        assert body == "The quick brown fox jumps."

        # A PERSON accepts, and the splice happens. Kept from the previous
        # shape of this test on purpose: fencing a verb must not cost the
        # coverage that the verb still works, or the fence and a breakage
        # look the same.
        r = await c.post(
            f"/annotations/{sug['id']}/accept",
            headers=owner,
            json={"expected_version": sug["version"]},
        )
        assert r.status_code == 200, r.text
        body = (await c.get(f"/notes/{note['id']}", headers=owner)).json()["parts"][0]["body"]
        assert body == "The lazy dog jumps."


async def test_link_route_enforces_scope_per_kind() -> None:
    """Review #5 end to end: a notes:write-only assistant reaches the link route
    (the any-of gate passes) and may create a subject link (a notes:write op),
    but the handler denies an artifact link (a tasks:write op) on the SAME
    route. Exactly mirrors the two separate MCP tools."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        note = (
            await c.post("/notes", headers=owner, json={"kind": "text", "text": "linkable"})
        ).json()
        task = (await c.post("/tasks", headers=owner, json={"title": "linkable"})).json()
        writer = await _assistant_headers(c, owner, ["notes:write"])

        # subject == a notes:write operation -> allowed for a notes:write assistant.
        r = await c.post(
            f"/notes/{note['id']}/task-links",
            headers=writer,
            json={"task_id": task["id"], "kind": "subject"},
        )
        assert r.status_code in (200, 201), r.text

        # artifact == a tasks:write operation -> denied by the per-kind handler
        # fence, even though the any-of gate let the request reach the handler.
        r = await c.post(
            f"/notes/{note['id']}/task-links",
            headers=writer,
            json={"task_id": task["id"], "kind": "artifact"},
        )
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.scope_denied"


def test_reviewing_generated_text_is_human_only() -> None:
    """The REST twin of the MCP fence on ``garden_review_approve`` and
    ``garden_review_reject``: an agent token over REST must not approve a
    summary either, or the fence would only move the door."""
    for method, path in (
        ("POST", "/garden/review/approve"),
        ("POST", "/garden/review/reject"),
        ("POST", "/kg/review/approve"),
        ("POST", "/kg/review/reject"),
    ):
        assert ROUTE_SCOPES.get((method, path)) is HUMAN_ONLY, f"{method} {path} must be HUMAN_ONLY"


async def test_refiling_a_task_through_patch_costs_tags_assign_not_tags_write() -> None:
    """``PATCH /tasks/{id}`` carries ``project_tag_id`` / ``client_tag_id``,
    the REST twin of MCP ``move_task_to_project`` / ``set_task_client``. The
    route's own gate is ``tasks:write``; the handler asks for ``tags:assign``
    on top. Before the split ``tags:write`` passed there too, and nothing
    tested that it no longer does: putting it back left every test green
    (verification of task e2ef53be, 2026-11-16)."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        client = (
            await c.post("/clients", headers=owner, json={"name": "C", "legal_name": "C srl"})
        ).json()
        project = (
            await c.post(
                "/projects", headers=owner, json={"name": "P", "client_tag_id": client["id"]}
            )
        ).json()
        task = (await c.post("/tasks", headers=owner, json={"title": "refile me"})).json()

        wide = await _assistant_headers(c, owner, ["tasks:read", "tasks:write", "tags:write"])
        for field, tag in (("project_tag_id", project["id"]), ("client_tag_id", client["id"])):
            r = await c.patch(
                f"/tasks/{task['id']}",
                headers=wide,
                json={"expected_version": task["version"], field: tag},
            )
            assert r.status_code == 403, (field, r.text)
            assert r.json()["code"] == "agent.scope_denied"
            assert r.json()["params"]["scope"] == "tags:assign"

        narrow = await _assistant_headers(c, owner, ["tasks:read", "tasks:write", "tags:assign"])
        worker = await c.post("/tasks/workers", headers=narrow, json={"label": "refile"})
        assert worker.status_code == 200, worker.text
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=narrow | {"X-Mycelium-Worker": worker.json()["id"]},
            json={"expected_version": task["version"], "project_tag_id": project["id"]},
        )
        assert r.status_code == 200, r.text


async def test_a_token_revokes_itself_whatever_role_the_request_runs_at() -> None:
    """Self-revocation must not depend on the owner role. A token whose
    request runs below owner -- a member's, or an owner's without the
    ``X-Workspace-Role: owner`` lever -- was refused its own logout with
    ``rbac.role_insufficient`` (verification of task f34a0292, 2026-11-16).
    Revoking ANOTHER token still needs the owner role and a person."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        tid_a, pat_a = await _bare_token(c, owner, "a")
        tid_b, _pat_b = await _bare_token(c, owner, "b")
        below_owner = {k: v for k, v in pat_a.items() if k != "X-Workspace-Role"}
        below_owner["X-Workspace-Role"] = "member"

        r = await c.delete(f"/agent-tokens/{tid_b}", headers=below_owner)
        assert r.status_code == 403, r.text

        r = await c.delete(f"/agent-tokens/{tid_a}", headers=below_owner)
        assert r.status_code == 204, r.text
        r = await c.get("/tasks", headers=below_owner)
        assert r.status_code == 401, r.text

        listed = (await c.get("/agent-tokens", headers=owner)).json()
        assert {str(t["id"]): t for t in listed}[tid_b]["revoked_at"] is None


async def test_a_person_below_owner_cannot_revoke_someone_elses_token() -> None:
    """The self-revocation exemption is for a token revoking itself, read
    from the session. It must not turn into "the role check is skipped": a
    person whose request runs below owner still may not revoke another
    token. Skipping the check always left every test green (second
    verification of task f34a0292, 2026-11-16)."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        owner = await _signup_owner(c)
        tid, _pat = await _bare_token(c, owner, "victim")
        member_view = {**owner, "X-Workspace-Role": "member"}

        r = await c.delete(f"/agent-tokens/{tid}", headers=member_view)
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "rbac.role_insufficient", r.text

        listed = (await c.get("/agent-tokens", headers=owner)).json()
        assert {str(t["id"]): t for t in listed}[tid]["revoked_at"] is None


def test_no_route_lets_a_scoped_credential_write_a_workflow() -> None:
    """Writing a workflow decides where an agent's work needs another
    worker's check, so it is a person's act on REST as on MCP."""
    from mycelium_api.route_scopes import ROUTE_SCOPES
    from mycelium_core.mcp_scopes import HUMAN_ONLY

    writes = {k: v for k, v in ROUTE_SCOPES.items() if "workflow" in k[1] and k[0] != "GET"}
    assert len(writes) == 7 and all(v is HUMAN_ONLY for v in writes.values()), writes
