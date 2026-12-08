"""What still writes while a note is erased, and what the erasure leaves of a
mailbox and of the log (task ef7d062d, docs/adr/0106, second correction).

The independent verification of 6e7f9c0e found that only the distillation
held its sources: a knowledge-graph extraction over a host wrote, after the
erasure, an entity named from the erased text. Every writer from a note's
text now holds what it read when it writes and checks it is still there.
The tests below are the writers the verification did not attack, each made
to read before the erasure and write after it; the email copy of a note,
which stayed whole; and the redaction of the log, which took its ids from a
row the application could forge.

Each was observed failing with its rule taken out (the mutant named in the
docstring), on the tree of this correction.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import uuid
from collections.abc import Iterator, Sequence
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_attachment_store import FakeAttachmentStore
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _SlowLLM,
    _where,
    owner,  # noqa: F401  (fixture)
)

from mycelium_core.ai_providers import LLMResult
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_core.db import tenant_session
from mycelium_core.email_connector import FetchedMessage, OutgoingMessage
from mycelium_core.embedder import EmbedResult, EmbedSide, set_embedder_override
from mycelium_core.errors import NotFoundError
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.email import EmailMessage, EmailProvider
from mycelium_core.services import attachments as att_svc
from mycelium_core.services import audit, kg, note_erasure, trash
from mycelium_core.services import decomposition as decomp
from mycelium_core.services import email as email_svc
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as nt


class _SlowKgLLM(_SlowLLM):
    """Answers with a fact named from the text it read."""

    async def complete(self, *, system: str | None, messages: Any) -> LLMResult:
        body = messages[-1][1]
        self.reading.set()
        await self.answer.wait()
        found = re.findall(r"zq[0-9a-f]{12}", body)
        name = f"Paolo {found[0]}" if found else "Nobody"
        payload = {
            "entities": [{"name": name, "type": "person"}],
            "relations": [{"subject": name, "predicate": "lives_in", "object": "Milano"}],
        }
        return LLMResult(text=json.dumps(payload), tokens_in=1, tokens_out=1, model_id="slow-kg")


class _SlowEmbedder:
    """Embeds like the fake, after it is told to: the window between a writer
    reading a text and writing the blob made of it."""

    model_id = FakeEmbedder.model_id

    def __init__(self) -> None:
        self.embedding = asyncio.Event()
        self.answer = asyncio.Event()
        self._inner = FakeEmbedder()

    async def embed(self, text_body: str, *, side: EmbedSide) -> EmbedResult:
        self.embedding.set()
        await self.answer.wait()
        return await self._inner.embed(text_body, side=side)


@pytest.fixture
def store() -> Iterator[FakeAttachmentStore]:
    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        yield fake
    finally:
        set_attachment_store_override(None)


# --- generators ------------------------------------------------------------


async def test_a_pattern_whose_source_is_erased_while_the_model_reads_writes_nothing(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Mutant: ``hold_sources`` taken out of ``_synthesise_humus``. The
    pattern was written after the erasure, and its derivation row failed on
    the source that was gone (an integrity error, not ``NOTE_NOT_FOUND``)."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        ids = []
        for title, body in (("a", f"first words {m}"), ("b", "second words")):
            n = await _note(s, org, user, title, body)
            await nt.archive_note(
                s, org_id=org, actor_id=user, note_id=n.id, expected_version=n.version
            )
            ids.append(n.id)
    llm = _SlowLLM()

    async def generate() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await decomp.extract_cluster_pattern(
                s, org_id=org, actor_id=user, source_note_ids=ids, llm=llm
            )

    gen = asyncio.create_task(generate())
    await llm.reading.wait()
    async with _person(org, user) as s:
        await asyncio.wait_for(
            note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=ids[0]), timeout=20
        )
    llm.answer.set()
    with pytest.raises(NotFoundError):
        await asyncio.wait_for(gen, timeout=30)
    assert _where(owner, m) == []


async def _unattended_read(
    org: uuid.UUID, user: uuid.UUID, nid: uuid.UUID, llm: _SlowLLM
) -> kg.ExtractionOutcome | None:
    pending = kg.PendingRead(note_id=nid, parts_signature="sig", estimated_tokens=10, attempts=0)
    async with tenant_session(str(org), str(user)) as s:
        return await kg.read_autonomously(
            s,
            org_id=org,
            actor_id=user,
            pending=pending,
            llm=llm,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("answer", ["facts", "unreadable"])
async def test_an_unattended_read_of_a_note_erased_meanwhile_records_nothing(
    owner: sa.Engine,  # noqa: F811
    answer: str,
) -> None:
    """Mutant: the check for a note gone taken out of ``_failed`` in
    ``kg.read_autonomously``. An unreadable answer was recorded as a failed
    read against a note that no longer existed, and the pass died on the
    foreign key. With facts in the answer, the write is refused on the note
    that is gone (before this correction it wrote them)."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        nid = (await _note(s, org, user, "s", f"Paolo {m} lives in Milano")).id
    llm = _SlowKgLLM() if answer == "facts" else _SlowLLM()
    gen = asyncio.create_task(_unattended_read(org, user, nid, llm))
    await llm.reading.wait()
    async with _person(org, user) as s:
        await asyncio.wait_for(
            note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=nid), timeout=20
        )
    llm.answer.set()
    assert await asyncio.wait_for(gen, timeout=30) is None
    assert _where(owner, m) == []


async def test_an_unattended_read_of_a_note_edited_meanwhile_writes_nothing_from_the_old_text(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Mutant: ``hold_sources`` taken out of ``kg._write_reading``. The facts
    of a text the note no longer had were written. The read is recorded as
    failed, and the new text has a new signature, read at the next pass."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        nid = (await _note(s, org, user, "s", f"Paolo {m} lives in Milano")).id
    llm = _SlowKgLLM()
    gen = asyncio.create_task(_unattended_read(org, user, nid, llm))
    await llm.reading.wait()
    async with tenant_session(str(org), str(user)) as s:
        part = (await parts_svc.list_parts(s, org_id=org, note_id=nid))[0]
        await parts_svc.update_part(
            s,
            org_id=org,
            actor_id=user,
            part_id=part.id,
            expected_version=part.version,
            body="Nobody lives anywhere",
        )
    llm.answer.set()
    assert await asyncio.wait_for(gen, timeout=30) is kg.ExtractionOutcome.FAILED
    with owner.connect() as c:
        named = c.execute(
            text("SELECT count(*) FROM kg_entity WHERE name ILIKE :m"), {"m": f"%{m}%"}
        ).scalar_one()
    assert named == 0


async def test_a_consolidation_embedding_its_members_during_the_erasure_leaves_nothing(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Mutant: ``_hold_what_members_cite`` taken out of ``consolidate``. The
    erasure deleted the members while the concept was being embedded; the
    concept was then written with their text and, the members gone, with no
    provenance an erasure could find it by."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "s", "the source")).id
        other = (await _note(s, org, user, "o", "another note")).id
        blobs = []
        for note_id, body in ((src, f"Paolo said {m}"), (other, "unrelated memory")):
            b = await memory_svc.write_blob(
                s,
                org_id=org,
                actor_id=user,
                project_id=None,
                text_body=body,
                operation_id=f"mem-{uuid.uuid4()}",
                namespace="agent",
                sources=[("note", str(note_id))],
            )
            blobs.append(b.id)
    slow = _SlowEmbedder()

    async def consolidate() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await memory_svc.consolidate(
                s,
                org_id=org,
                actor_id=user,
                project_id=None,
                blob_ids=blobs,
                embedder=slow,  # type: ignore[arg-type]
                operation_id=f"cons-{uuid.uuid4()}",
            )

    async def erase() -> None:
        async with _person(org, user) as s:
            await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)

    gen = asyncio.create_task(consolidate())
    await slow.embedding.wait()
    era = asyncio.create_task(erase())
    await asyncio.sleep(1.0)
    slow.answer.set()
    await asyncio.wait_for(gen, timeout=30)
    await asyncio.wait_for(era, timeout=30)
    assert _where(owner, m) == []


# --- attachments in object storage ---------------------------------------------


async def test_the_bytes_of_an_attachment_in_object_storage_go(
    store: FakeAttachmentStore,
) -> None:
    """Measured for the verification, which read only the store in the
    database: the bytes kept off the database are deleted by the erasure."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        nid = (await _note(s, org, user, "s", "words")).id
        await att_svc.add_attachment(
            s,
            org_id=org,
            actor_id=user,
            note_id=nid,
            filename="scan.txt",
            mime_type="text/plain",
            data=f"attachment {m}".encode(),
        )
        key = (
            await s.execute(select(Attachment.storage_key).where(Attachment.note_id == nid))
        ).scalar_one()
    assert key is not None and key in store.objects
    async with _person(org, user) as s:
        erased = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=nid)
    assert len(erased.attachment_ids) == 1
    assert store.objects == {}


# --- a note made from an email ---------------------------------------------------


class _Mailbox:
    def __init__(self, messages: list[FetchedMessage]) -> None:
        self.messages = messages

    async def fetch(self, *, limit: int = 50) -> list[FetchedMessage]:
        return self.messages[:limit]

    async def send(self, message: OutgoingMessage) -> str:  # pragma: no cover
        return "<x@x>"


def _message(m: str) -> FetchedMessage:
    return FetchedMessage(
        # The provider's id is what the tombstone keeps: it names the message,
        # it says nothing of it.
        provider_message_id=f"p-{uuid.uuid4().hex}",
        from_addr="alice@example.test",
        to_addrs=["me@example.test"],
        received_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
        thread_id=f"t-{m}",
        message_id=f"<{m}@example.test>",
        subject=f"Contract {m}",
        body_text=f"Paolo's health data {m}",
    )


async def _mail_note(
    org: uuid.UUID, user: uuid.UUID, msg: FetchedMessage, *, ingest: bool
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """(account, message, note made from it)."""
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
        if ingest:
            await email_svc.update_account(
                s,
                org_id=org,
                actor_id=user,
                account_id=acc.id,
                expected_version=acc.version,
                values={"ingest_to_memory": True},
            )
        await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc.id, connector=_Mailbox([msg])
        )
        mid = (await email_svc.list_messages(s, org_id=org))[0].id
        note_id = await email_svc.email_to_note(s, org_id=org, actor_id=user, message_id=mid)
    return acc.id, mid, note_id


async def test_the_message_a_note_was_made_from_stays_a_tombstone(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Mutant: the ``erased_at`` filter taken out of ``list_messages`` and
    ``get_message``. The emptied message was listed again and could be made
    into a note again. Without the tombstone the next sync stored the message
    again, with its text."""
    org, user = await _org()
    m = _marker()
    msg = _message(m)
    acc, mid, note_id = await _mail_note(org, user, msg, ingest=True)
    async with _person(org, user) as s:
        erased = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    assert erased.email_message_ids == (mid,)
    assert _where(owner, m) == []
    async with tenant_session(str(org), str(user)) as s:
        again = await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc, connector=_Mailbox([msg])
        )
        assert again.created == 0
        assert await email_svc.list_messages(s, org_id=org) == []
        with pytest.raises(NotFoundError):
            await email_svc.email_to_note(s, org_id=org, actor_id=user, message_id=mid)
        with pytest.raises(NotFoundError):
            await email_svc.email_to_task(s, org_id=org, actor_id=user, message_id=mid)
        row = (await s.execute(select(EmailMessage).where(EmailMessage.id == mid))).scalar_one()
        assert row.erased_at is not None and row.provider_message_id == msg.provider_message_id
    assert _where(owner, m) == []


async def test_a_sync_ingesting_the_message_during_the_erasure_leaves_nothing(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Mutant: the share lock taken out of ``ingest_account_to_memory``. The
    erasure emptied the message and looked for its blobs while the sync was
    embedding one; the blob was written after, with the text."""
    org, user = await _org()
    m = _marker()
    acc, _mid, note_id = await _mail_note(org, user, _message(m), ingest=False)
    async with tenant_session(str(org), str(user)) as s:
        account = await email_svc.get_account(s, org_id=org, account_id=acc)
        await email_svc.update_account(
            s,
            org_id=org,
            actor_id=user,
            account_id=acc,
            expected_version=account.version,
            values={"ingest_to_memory": True},
        )
    slow = _SlowEmbedder()
    set_embedder_override(lambda: slow)

    async def sync() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await email_svc.sync_account(
                s, org_id=org, actor_id=user, account_id=acc, connector=_Mailbox([])
            )

    async def erase() -> None:
        async with _person(org, user) as s:
            await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)

    gen = asyncio.create_task(sync())
    await slow.embedding.wait()
    era = asyncio.create_task(erase())
    await asyncio.sleep(1.0)
    slow.answer.set()
    await asyncio.wait_for(gen, timeout=30)
    await asyncio.wait_for(era, timeout=30)
    assert _where(owner, m) == []


# --- the log -------------------------------------------------------------------


async def _call(s: Any, sql: str, **params: Any) -> Any:
    return (await s.execute(text(sql), params)).scalar()


async def _erasure_row(s: Any, org: uuid.UUID, user: uuid.UUID, notes: Sequence[str]) -> uuid.UUID:
    return await audit.log(
        s,
        org_id=org,
        actor_id=user,
        entity="note",
        entity_id=uuid.uuid4(),
        action="gdpr_erase",
        diff={"notes": list(notes), "parts": []},
    )


async def test_the_redaction_takes_only_what_this_transaction_declared_and_deleted() -> None:
    """Mutants, each in ``activity_log_redact_erasure``: the comparison with
    the declaration taken out (a note purged from the bin redacts its rows:
    the verification's ``test_f2``); the timestamp check taken out (a row
    written by an earlier transaction redacts); the declaration not consumed
    (a second call redacts again). And in ``activity_log_open_erasure``: the
    workspace check taken out (a note of another workspace is declared)."""
    org, user = await _org()
    other_org, other_user = await _org()
    async with tenant_session(str(other_org), str(other_user)) as s:
        theirs = (await _note(s, other_org, other_user, "t", "their words")).id
    async with tenant_session(str(org), str(user)) as s:
        a = (await _note(s, org, user, "a", "words a")).id
        b = (await _note(s, org, user, "b", "words b")).id
        old_row = await _erasure_row(s, org, user, [str(a)])
    # A note of another workspace is not declared.
    with pytest.raises(DBAPIError, match="does not hold"):
        async with tenant_session(str(org), str(user)) as s:
            await _call(
                s,
                "SELECT activity_log_open_erasure(CAST(:n AS uuid[]), CAST(:p AS uuid[]))",
                n=[str(theirs)],
                p=[],
            )
    # A row written before this transaction is refused, even naming exactly
    # what this transaction declared and deleted.
    with pytest.raises(DBAPIError, match="not the one this transaction"):
        async with tenant_session(str(org), str(user)) as s:
            await _call(
                s,
                "SELECT activity_log_open_erasure(CAST(:n AS uuid[]), CAST(:p AS uuid[]))",
                n=[str(a)],
                p=[],
            )
            await trash.purge_rows(s, task_ids=[], note_ids=[a])
            await _call(s, "SELECT activity_log_redact_erasure(:r)", r=old_row)
    # The row of this transaction redacts once, and a second call is refused.
    with pytest.raises(DBAPIError, match="not the one this transaction"):
        async with tenant_session(str(org), str(user)) as s:
            await _call(
                s,
                "SELECT activity_log_open_erasure(CAST(:n AS uuid[]), CAST(:p AS uuid[]))",
                n=[str(b)],
                p=[],
            )
            await trash.purge_rows(s, task_ids=[], note_ids=[b])
            row = await _erasure_row(s, org, user, [str(b)])
            assert await _call(s, "SELECT activity_log_redact_erasure(:r)", r=row) >= 1
            await _call(s, "SELECT activity_log_redact_erasure(:r)", r=row)


def test_the_declaration_runs_as_the_owner_with_a_fixed_search_path(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The function the application declares through, and the table it writes
    to, which the application cannot reach."""
    with owner.connect() as c:
        cfg, secdef, acl = c.execute(
            text(
                "SELECT proconfig, prosecdef, proacl::text FROM pg_proc"
                " WHERE proname = 'activity_log_open_erasure'"
            )
        ).one()
        table_acl = c.execute(
            text("SELECT relacl::text FROM pg_class WHERE relname = 'activity_log_erasure_pending'")
        ).scalar_one()
    assert secdef is True
    assert any(x.startswith("search_path=") for x in cfg)
    assert "=X/" not in acl.replace("mycelium_app=X/", "").replace("mycelium=X/", "")
    assert table_acl is None or "mycelium_app" not in table_acl


async def test_a_part_merged_into_a_host_and_erased_is_redacted_by_its_id(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The rows naming an erased part by its id (a quoted uuid in their
    ``diff``) are redacted; a row naming a uuid that only contains it as a
    substring is not."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "s", f"source {m}")).id
        host = (await _note(s, org, user, "h", "host words")).id
    async with tenant_session(str(org), str(user)) as s:
        await parts_svc.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=src, target_note_id=host
        )
    async with tenant_session(str(org), str(user)) as s:
        named = await audit.log(
            s,
            org_id=org,
            actor_id=user,
            entity="other",
            entity_id=None,
            action="mention",
            diff={"note": str(src), "words": f"said {m}"},
        )
        lookalike = await audit.log(
            s,
            org_id=org,
            actor_id=user,
            entity="other",
            entity_id=None,
            action="mention",
            diff={"ref": f"x{src}x", "words": "kept"},
        )
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)
    with owner.connect() as c:
        diffs = dict(
            c.execute(
                text("SELECT id, diff FROM activity_log WHERE id IN (:a, :b)"),
                {"a": named, "b": lookalike},
            ).all()
        )
    assert diffs[named] == {"redacted": "gdpr_erase"}
    assert diffs[lookalike] == {"ref": f"x{src}x", "words": "kept"}
    assert _where(owner, m) == []
