"""Independent verification of task ef7d062d (docs/adr/0106): attacks on the
erasure of a note and of everything written from it.

Every test states the property the delivery claims. Those observed RED on
6e7f9c0e are marked in their docstring; the others held.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import uuid
from collections.abc import Sequence

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)

from mycelium_core.ai_providers import LLMResult
from mycelium_core.db import tenant_session
from mycelium_core.email_connector import FetchedMessage, OutgoingMessage
from mycelium_core.errors import ForbiddenError
from mycelium_core.models.email import EmailProvider
from mycelium_core.services import audit, kg, note_erasure, trash
from mycelium_core.services import email as email_svc
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as nt

# --- f. activity_log redaction -------------------------------------------------


async def test_f1_redaction_refuses_a_forged_erasure_row_naming_no_note() -> None:
    """RED on 6e7f9c0e. The application role can INSERT into activity_log, so
    it can write its own ``gdpr_erase`` row. The function checks only that no
    id in it still exists: an "id" that is not a uuid at all (a double quote)
    passes, and the substring match then redacts every row of the workspace
    whose diff contains that character, i.e. the workspace's whole audit
    trail."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        for i in range(3):
            await _note(s, org, user, f"n{i}", f"body {i}")
    async with tenant_session(str(org), str(user)) as s:
        before = await s.scalar(
            text(
                "SELECT count(*) FROM activity_log WHERE org_id = :o AND diff IS NOT NULL"
                " AND diff <> 'null'::jsonb"
                ' AND diff <> \'{"redacted": "gdpr_erase"}\'::jsonb'
            ),
            {"o": str(org)},
        )
    assert before and before > 0
    redacted: int | None = None
    refused = False
    try:
        async with tenant_session(str(org), str(user)) as s:
            row = await audit.log(
                s,
                org_id=org,
                actor_id=user,
                entity="note",
                entity_id=uuid.uuid4(),
                action="gdpr_erase",
                diff={"notes": ['"'], "parts": []},
            )
            redacted = (
                await s.execute(text("SELECT activity_log_redact_erasure(:r)"), {"r": row})
            ).scalar_one()
    except DBAPIError:
        refused = True
    assert refused, (
        f"a forged erasure row naming a double quote redacted {redacted} of {before}"
        " audit rows of the workspace"
    )


async def test_f2_redaction_refuses_the_id_of_a_note_deleted_but_not_erased() -> None:
    """RED on 6e7f9c0e. The function's guard is "the id no longer exists",
    which a note purged from the bin (not erased: ADR-0106 point 7 says the
    bin is not an erasure) also satisfies. Any code holding the app role can
    then redact the audit rows of a note that was never erased."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        n = await _note(s, org, user, "binned", "words that were logged")
        nid = n.id
        await nt.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=nid, expected_version=n.version
        )
    async with tenant_session(str(org), str(user)) as s:
        await trash.purge_rows(s, task_ids=[], note_ids=[nid])
    refused = False
    redacted = None
    try:
        async with tenant_session(str(org), str(user)) as s:
            row = await audit.log(
                s,
                org_id=org,
                actor_id=user,
                entity="note",
                entity_id=nid,
                action="gdpr_erase",
                diff={"notes": [str(nid)], "parts": []},
            )
            redacted = (
                await s.execute(text("SELECT activity_log_redact_erasure(:r)"), {"r": row})
            ).scalar_one()
    except DBAPIError:
        refused = True
    assert refused, f"redacted {redacted} rows of a note that was purged, not erased"


def test_f3_redaction_function_has_fixed_search_path_and_no_public_execute(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Held on 6e7f9c0e."""
    with owner.connect() as c:
        cfg, secdef, acl = c.execute(
            text(
                "SELECT proconfig, prosecdef, proacl::text FROM pg_proc"
                " WHERE proname = 'activity_log_redact_erasure'"
            )
        ).one()
    assert secdef is True
    assert any(x.startswith("search_path=") for x in cfg)
    assert "=X/" not in acl.replace("mycelium_app=X/", "").replace("mycelium=X/", "")


# --- a. derived content through a host -----------------------------------------


class _SlowKgLLM:
    """Reads the body, waits, answers with an entity named from the body."""

    model_id = "slow-kg"

    def __init__(self) -> None:
        self.reading = asyncio.Event()
        self.answer = asyncio.Event()

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        body = messages[-1][1]
        self.reading.set()
        await self.answer.wait()
        found = re.findall(r"zq[0-9a-f]{12}", body)
        name = f"Paolo {found[0]}" if found else "Nobody"
        payload = {
            "entities": [{"name": name, "type": "person"}, {"name": "Milano", "type": "place"}],
            "relations": [{"subject": name, "predicate": "lives_in", "object": "Milano"}],
        }
        return LLMResult(text=json.dumps(payload), tokens_in=1, tokens_out=1, model_id="slow-kg")


async def test_a1_a_fact_extraction_over_a_host_in_flight_does_not_outlive_the_erasure(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """RED on 6e7f9c0e. ADR-0106 point 4 counts the facts extracted from a
    host as generated from the erased content, and point 9 says the host
    case needs the generator to hold its sources before reading. The
    distillation does (``hold_sources``); the knowledge-graph extraction
    (``kg.extract_facts``, also the worker's ``read_autonomously``) does
    not: it reads the host's body with a plain SELECT, the erasure takes the
    host FOR UPDATE without waiting, removes the merged part and the host's
    facts and commits, and then the extraction writes a fact and an entity
    named from the erased text."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "s", f"Paolo {m} lives in Milano")).id
        host = (await _note(s, org, user, "h", "the host's words")).id
    async with tenant_session(str(org), str(user)) as s:
        await parts_svc.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=src, target_note_id=host
        )
    llm = _SlowKgLLM()

    async def extract() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await kg.extract_facts(s, org_id=org, actor_id=user, note_id=host, llm=llm)

    gen = asyncio.create_task(extract())
    await llm.reading.wait()
    async with _person(org, user) as s:
        erased = await asyncio.wait_for(
            note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src), timeout=20
        )
    assert erased.host_note_ids == (host,)
    llm.answer.set()
    await asyncio.wait_for(gen, timeout=30)
    assert _where(owner, m) == []


async def test_a2_a_memory_written_over_a_host_goes_like_the_host_s_other_derivatives(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """RED on 6e7f9c0e. ADR-0106 point 4: "everything generated from a host"
    goes, because nothing records whether a generation over the host came
    before or after the merge. A memory blob an agent wrote citing the host
    (after reading it with the merged part in it) is a generation over the
    host, yet only blobs citing a note of the closure or one of its parts
    are erased. The blob survives with the erased text and is retrievable."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "s", f"Paolo said {m}")).id
        host = (await _note(s, org, user, "h", "the host's words")).id
    async with tenant_session(str(org), str(user)) as s:
        await parts_svc.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=src, target_note_id=host
        )
    async with tenant_session(str(org), str(user)) as s:
        await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=f"agent memory read from the host: Paolo said {m}",
            operation_id=f"mem-{uuid.uuid4()}",
            namespace="agent",
            sources=[("note", str(host))],
            origin_model_id="agent-model",
        )
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)
    assert _where(owner, m) == []


# --- a. a note made from an email ----------------------------------------------


class _Mailbox:
    def __init__(self, messages: list[FetchedMessage]) -> None:
        self.messages = messages

    async def fetch(self, *, limit: int = 50) -> list[FetchedMessage]:
        return self.messages[:limit]

    async def send(self, message: OutgoingMessage) -> str:  # pragma: no cover
        return "<x@x>"


async def test_a3_a_note_made_from_an_email_leaves_no_copy_in_mycelium(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """RED on 6e7f9c0e, against a declared limit whose premise is wrong.
    ADR-0106 "Limits" puts ``email_messages`` with "the upstream ... outside
    Mycelium". It is a table of Mycelium's database: subject, body and
    snippet stay there, readable in the mail view, after the note made from
    them is erased; ``linked_note_id`` is just emptied, so the person can
    make the same note again with one click."""
    org, user = await _org()
    m = _marker()
    msg = FetchedMessage(
        provider_message_id="p1",
        from_addr="alice@example.test",
        to_addrs=["me@example.test"],
        received_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
        thread_id=None,
        message_id="<p1@example.test>",
        subject=f"Contract {m}",
        body_text=f"Paolo's health data {m}",
    )
    async with tenant_session(str(org), str(user)) as s:
        acc = await email_svc.create_account(
            s,
            org_id=org,
            actor_id=user,
            provider=EmailProvider.imap_generic,
            email_address="me@example.test",
            secret="pw",
            imap_host="imap.example.test",
            smtp_host="smtp.example.test",
        )
        await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc.id, connector=_Mailbox([msg])
        )
        mid = (await email_svc.list_messages(s, org_id=org))[0].id
        note_id = await email_svc.email_to_note(s, org_id=org, actor_id=user, message_id=mid)
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    assert _where(owner, m) == []


# --- b. the deferred trigger -------------------------------------------------


async def test_b1_a_raw_insert_of_a_generated_note_without_a_source_is_refused() -> None:
    """Held on 6e7f9c0e: the app role's own INSERT, outside every service."""
    org, user = await _org()
    with pytest.raises(IntegrityError) as e:
        async with tenant_session(str(org), str(user)) as s:
            n = await _note(s, org, user, "x", "body")
            await s.execute(
                text("UPDATE notes SET origin_model_id = 'm' WHERE id = :i"), {"i": n.id}
            )
    assert "records no source" in str(e.value)


async def test_b2_the_app_role_cannot_switch_the_trigger_off() -> None:
    """Held on 6e7f9c0e."""
    org, user = await _org()
    for sql in (
        "SET session_replication_role = replica",
        "ALTER TABLE notes DISABLE TRIGGER trg_notes_generated_have_a_source",
    ):
        with pytest.raises(DBAPIError):
            async with tenant_session(str(org), str(user)) as s:
                await s.execute(text(sql))


async def test_b3_a_derivation_row_cannot_be_written_into_another_workspace() -> None:
    """Held on 6e7f9c0e: org_id of another workspace with that workspace's
    notes, from this workspace's session."""
    org_a, user_a = await _org()
    org_b, user_b = await _org()
    async with tenant_session(str(org_b), str(user_b)) as s:
        b1 = (await _note(s, org_b, user_b, "b1", "x")).id
        b2 = (await _note(s, org_b, user_b, "b2", "y")).id
    with pytest.raises(DBAPIError):
        async with tenant_session(str(org_a), str(user_a)) as s:
            await s.execute(
                text(
                    "INSERT INTO note_derivation (org_id, source_note_id, derived_note_id)"
                    " VALUES (:o, :a, :b)"
                ),
                {"o": str(org_b), "a": str(b1), "b": str(b2)},
            )


# --- d. person-only ------------------------------------------------------------


async def test_d1_the_stdio_transport_driven_by_a_model_is_not_a_person() -> None:
    """RED on 6e7f9c0e (the class of task 6568cd4d). ADR-0106 point 1
    refuses "a person's words turned into calls by a model". The stdio MCP
    transport is exactly that (a model client holding the person's session
    JWT), and ``_tenant`` opens it as ``human_api`` with no subject, i.e. a
    person: ``gdpr_erase_note`` over stdio erases."""
    from mycelium_core.db import admin_session
    from mycelium_core.services.auth import signup
    from mycelium_mcp.server import _PRINCIPAL
    from mycelium_mcp.server import gdpr_erase_note as mcp_erase

    assert _PRINCIPAL.get() is None
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="STDIO",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        nid = (await _note(s, r.org_id, r.user_id, "s", "words")).id
    with pytest.raises(ForbiddenError):
        await mcp_erase(token=r.token, org_id=str(r.org_id), note_id=str(nid))
