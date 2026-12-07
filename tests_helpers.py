"""Cross-package test helpers (importable from any tests/ tree).

Pytest's rootdir is the workspace root (where ``pyproject.toml`` lives)
and gets added to ``sys.path`` automatically, so tests in
``api/tests/``, ``core/tests/``, ``mcp/tests/`` can ``from
tests_helpers import ...`` without any conftest gymnastics.

Kept intentionally minimal --- only the helpers that two or more test
packages would otherwise duplicate.
"""

from __future__ import annotations

import json as _json
import secrets
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.mcp_scopes import SCOPE_CATALOG
from mycelium_core.models.ai_assistant import AiAssistant, AssistantRuntime
from mycelium_core.models.identity import Identity
from mycelium_core.models.note import Note
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_mcp.server import _PRINCIPAL, _PRINCIPAL_SCOPE

# A fully-capable NON-DANGER assistant (every read + every write) for tests that
# need a writable agent. Deliberately DECOUPLED from the product DEFAULT_SCOPES,
# which is reads-only since the taxonomy review (task c19f2f63): tests want a
# working assistant, not the least-privilege default, so the two must not move
# together. Pass an explicit ``scope`` to seed a narrower one.
_TEST_CAPABLE_SCOPES: tuple[str, ...] = tuple(
    s.key for s in SCOPE_CATALOG if s.category != "danger"
)


async def seed_ai_assistant_identity(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    label: str = "agent",
    scope: Sequence[str] | None = None,
    runtime: AssistantRuntime = AssistantRuntime.internal,
) -> Identity:
    """Insert an ``AiAssistant`` and return its mirrored ``Identity``.

    The identity row is materialised by the migration-0085 after-insert
    trigger, conditional on the assistant carrying a non-empty handle
    --- so we mint a unique handle inline rather than going through
    ``ai_assistants_svc.create_assistant`` (which is owner-gated and
    also mints an agent_token we don't need here).

    ``scope`` ``None`` seeds ``_TEST_CAPABLE_SCOPES`` (every non-danger key, so
    the seeded agent can read AND write), NOT the product ``DEFAULT_SCOPES``
    (reads-only since the taxonomy review): tests want a working assistant, and
    decoupling keeps a policy change from silently breaking every write test.
    An empty list is a deliberate deny-all assistant; the model treats ``[]`` as
    "no scopes", matching the gate's fail-closed default. Pass an explicit subset
    to seed a narrowly-scoped assistant.

    Tests that exercise the scheduler / dispatch agent paths use the
    returned identity as ``assignee_id`` so the task is unambiguously
    routed to the llm_agent pool under the "default assignee = creator"
    rule (the human-only fallback would otherwise auto-assign the task
    to the calling user).

    ``runtime`` defaults to ``internal``, which is the OPPOSITE of the
    product default. That is deliberate and it is the point of the
    parameter: the column's server default is ``external``, and an
    external assistant is by definition not routed to the llm pool, so
    inheriting it here would leave every existing scheduler/dispatch
    test asserting the reverse of what it was written to assert -- and
    passing. Tests that want the external half say so explicitly."""
    handle = f"{label}-{uuid.uuid4().hex[:8]}"
    eff_scope = list(_TEST_CAPABLE_SCOPES) if scope is None else list(scope)
    assistant = AiAssistant(
        org_id=org_id,
        user_id=user_id,
        label=label,
        handle=handle,
        scope=eff_scope,
        is_active=True,
        runtime=runtime,
    )
    session.add(assistant)
    await session.flush()
    identity = (
        await session.execute(
            select(Identity).where(
                Identity.org_id == org_id,
                Identity.ai_assistant_id == assistant.id,
            )
        )
    ).scalar_one()
    return identity


def streamed_response(
    status_code: int,
    *,
    content: bytes = b"",
    json: object = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """An ``httpx.Response`` for a ``MockTransport`` that behaves like one off
    the network: its body is an unread stream of the RAW bytes, readable with
    ``aiter_raw``. ``httpx.Response(content=...)`` is not that -- it is
    already read, and its ``content`` is decoded -- so a fake built with it
    cannot exercise code that must count bytes on the wire (the client
    metadata document fetcher reads raw for exactly that reason)."""
    out_headers = dict(headers or {})
    if json is not None:
        content = _json.dumps(json).encode()
        out_headers.setdefault("Content-Type", "application/json")
    return httpx.Response(status_code, headers=out_headers, stream=httpx.ByteStream(content))


def random_ula48() -> str:
    """A random IPv6 /48 prefix under fd00::/8 (unique local addresses), e.g.
    ``fd3a:91c2:7e04``. The OAuth open endpoints count callers per /48
    (``mycelium_core.oauth.origin``), so a test client given its own /48 has
    its own budget, and a suite can run any number of times on one database
    without one run spending the next one's."""
    a, b, c = secrets.randbelow(0xFF), secrets.randbelow(0xFFFF), secrets.randbelow(0xFFFF)
    return f"fd{a:02x}:{b:x}:{c:x}"


@asynccontextmanager
async def as_agent(raw: str) -> AsyncIterator[None]:
    """Call MCP tools the way an agent token reaches them: over HTTP.

    The bearer middleware (``server_http``) authenticates the agent token and
    publishes the principal and its scope list for the duration of the
    request; the tools then read them instead of their ``token`` argument.
    stdio is a person's transport and refuses an agent token, so a test that
    passes one positionally is testing a door that does not exist."""
    principal = await agent_tokens_svc.authenticate(raw)
    if principal is None:
        raise RuntimeError("the agent token did not authenticate")
    reset = _PRINCIPAL.set((principal.user_id, principal.org_id, principal.token_id))
    reset_scope = _PRINCIPAL_SCOPE.set(principal.assistant_scope)
    try:
        yield
    finally:
        _PRINCIPAL_SCOPE.reset(reset_scope)
        _PRINCIPAL.reset(reset)


async def written_by_a_model(
    s: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note: Note,
    model: str,
    source_note_id: uuid.UUID | None = None,
) -> None:
    """Stamp ``note`` as a model's (``origin_model_id``) the way a generator
    does: with the note it was written from recorded beside it, which the
    database requires at commit (migration 0065). A fresh source note is
    created when the test has none of its own."""
    from mycelium_core.models.note import NoteKind
    from mycelium_core.services import note_derivation
    from mycelium_core.services import notes as notes_svc

    if source_note_id is None:
        source = await notes_svc.create_note(
            s,
            org_id=org_id,
            actor_id=actor_id,
            kind=NoteKind.text,
            title="source",
            text="what the model read",
        )
        source_note_id = source.id
    note.origin_model_id = model
    await s.flush()
    await note_derivation.record(
        s, org_id=org_id, derived_note_id=note.id, source_note_ids=[source_note_id]
    )
