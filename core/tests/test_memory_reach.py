"""A memory has one origin and a reach (task 56077e57, docs/adr/0123).

The defect, measured in production on 2026-12-15 (note fb5c6199): a lesson
written in one project could not be recalled from another. ``memory_search``
with a project returned only that project's members, and with no project only
the blobs written in no project, so a decision kept in symbolum was
unreachable from collatz and the session that needed it wrote a second copy.
Two copies then diverged, with nothing to join them.

DB-driven, against the real engine. FakeEmbedder is a hashed bag of words, so
two texts that differ by one word out of many are near-duplicates by cosine,
which is what the deduplication tests rely on; every query carries a token no
other row contains, so the lexical branch decides membership.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobTag, Reach
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import taxonomy
from mycelium_core.services.auth import signup
from mycelium_core.services.retrieval.types import ProjectScope
from mycelium_mcp.server import _PRINCIPAL, memory_search, memory_write


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _token() -> str:
    """A word no other row in the database contains."""
    return "zr" + uuid.uuid4().hex[:12]


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="R"
        )
    return r.org_id, r.user_id


async def _project(org: uuid.UUID, user: uuid.UUID, name: str) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return (await taxonomy.create_project(s, org_id=org, actor_id=user, name=name)).id


async def _write(
    org: uuid.UUID,
    user: uuid.UUID,
    text: str,
    *,
    project: uuid.UUID | None,
    reach: Reach | None,
    channel_key: str | None = "agent",
    sources: list[tuple[str, str]] | None = None,
) -> memory_svc.WriteOutcome:
    async with tenant_session(str(org), str(user)) as s:
        return await memory_svc.write_memory(
            s,
            org_id=org,
            actor_id=user,
            project_id=project,
            text_body=text,
            operation_id=f"r-{uuid.uuid4().hex[:8]}",
            namespace="agent",
            channel_key=channel_key,
            reach=reach,
            sources=sources or (),
            dedupe=True,
        )


async def _recall(
    org: uuid.UUID, user: uuid.UUID, project: ProjectScope, query: str
) -> set[uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        hits = await memory_svc.retrieve(
            s,
            org_id=org,
            actor_id=user,
            project_id=project,
            query=query,
            operation_id=f"r-q-{uuid.uuid4().hex[:8]}",
            limit=50,
        )
        return {h.blob.id for h in hits}


async def _count(org: uuid.UUID, user: uuid.UUID, word: str) -> int:
    async with tenant_session(str(org), str(user)) as s:
        return int(
            (
                await s.execute(
                    select(func.count())
                    .select_from(MemoryBlob)
                    .where(MemoryBlob.text.contains(word))
                )
            ).scalar_one()
        )


async def test_a_workspace_lesson_written_in_a_is_recalled_from_a_project_created_later() -> None:
    org, user = await _org()
    alpha = await _project(org, user, "Alpha")
    word = _token()
    lesson = (
        await _write(org, user, f"lesson {word} travels", project=alpha, reach=Reach.workspace)
    ).blob
    beta = await _project(org, user, "Beta")  # did not exist when the lesson was written

    assert lesson.id in await _recall(org, user, beta, word)
    async with tenant_session(str(org), str(user)) as s:
        origins = await memory_svc.origin_project_names(s, [lesson])
    assert origins[lesson.id] == "Alpha"


async def test_a_project_fact_written_in_a_is_not_recalled_from_b() -> None:
    org, user = await _org()
    alpha = await _project(org, user, "Alpha")
    beta = await _project(org, user, "Beta")
    word = _token()
    fact = (
        await _write(org, user, f"migration head {word}", project=alpha, reach=Reach.project)
    ).blob

    assert fact.id in await _recall(org, user, alpha, word)
    assert fact.id not in await _recall(org, user, beta, word)


async def test_memory_search_with_no_project_finds_the_memories_of_every_project() -> None:
    """Through the MCP tool, the surface where "no project" used to mean
    "the blobs in no project": the two meanings are now one, and the old one
    is an explicit filter."""
    org, user = await _org()
    alpha = await _project(org, user, "Alpha")
    beta = await _project(org, user, "Beta")
    word = _token()
    a = (await _write(org, user, f"{word} in alpha", project=alpha, reach=Reach.project)).blob
    b = (await _write(org, user, f"{word} in beta", project=beta, reach=Reach.project)).blob
    loose = (await _write(org, user, f"{word} in none", project=None, reach=Reach.project)).blob

    reset = _PRINCIPAL.set((user, org, None))
    try:
        everywhere = await memory_search("", "", query=word, operation_id="r-all")
        nowhere = await memory_search("", "", query=word, operation_id="r-none", no_project=True)
        with pytest.raises(UnprocessableError) as refused:
            await memory_search(
                "", "", query=word, operation_id="r-both", project_id=str(alpha), no_project=True
            )
    finally:
        _PRINCIPAL.reset(reset)

    by_id = {h["blob"]["id"]: h for h in everywhere["hits"]}
    assert set(by_id) == {str(a.id), str(b.id), str(loose.id)}
    assert by_id[str(a.id)]["origin_project"] == "Alpha"
    assert by_id[str(b.id)]["origin_project"] == "Beta"
    assert "origin_project" not in by_id[str(loose.id)]  # compacted: no project
    assert {h["blob"]["id"] for h in nowhere["hits"]} == {str(loose.id)}
    assert refused.value.code == MessageCode.MEMORY_PERIMETER_AMBIGUOUS


async def test_promotion_changes_the_reach_in_place_and_refuses_a_stale_read() -> None:
    org, user = await _org()
    alpha = await _project(org, user, "Alpha")
    beta = await _project(org, user, "Beta")
    word = _token()
    blob = (await _write(org, user, f"lesson {word}", project=alpha, reach=Reach.project)).blob
    assert blob.id not in await _recall(org, user, beta, word)

    async with tenant_session(str(org), str(user)) as s:
        widened = await memory_svc.set_reach(
            s,
            org_id=org,
            actor_id=user,
            blob_id=blob.id,
            reach=Reach.workspace,
            expected_reach=Reach.project,
        )
    assert widened.id == blob.id
    assert widened.project_id == alpha  # the origin does not move
    assert await _count(org, user, word) == 1  # no copy
    assert blob.id in await _recall(org, user, beta, word)

    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(ConflictError) as stale:
            await memory_svc.set_reach(
                s,
                org_id=org,
                actor_id=user,
                blob_id=blob.id,
                reach=Reach.project,
                expected_reach=Reach.project,
            )
    assert stale.value.code == MessageCode.MEMORY_REACH_CHANGED
    assert stale.value.params["current"] == "workspace"


async def test_a_near_duplicate_write_merges_instead_of_inserting() -> None:
    """The twin of the production case: the same decision written again from
    another project. It updates the first memory (the newer wording wins),
    takes the wider reach and the new source, keeps the first origin, and
    says so; no second row exists."""
    org, user = await _org()
    symbolum = await _project(org, user, "Symbolum")
    collatz = await _project(org, user, "Collatz")
    word = _token()
    body = (
        f"decision {word} the default prover is symbolum and lean with mathlib may be used "
        "when it is better for one precise step every use is recorded in a task with the "
        "lean fallback tag naming the date the statement what failed and where the proof lives"
    )
    first = (await _write(org, user, body, project=symbolum, reach=Reach.project)).blob
    second = await _write(
        org,
        user,
        body + " today",
        project=collatz,
        reach=Reach.workspace,
        sources=[("note", "917b3939")],
    )

    assert second.merged_into is not None
    assert second.merged_into.blob_id == first.id
    assert second.merged_into.similarity >= memory_svc.DEDUP_MIN_SIMILARITY
    assert second.blob.id == first.id
    assert await _count(org, user, word) == 1
    async with tenant_session(str(org), str(user)) as s:
        row = (await s.execute(select(MemoryBlob).where(MemoryBlob.id == first.id))).scalar_one()
        sources = set(
            (
                await s.execute(
                    select(BlobSource.source_kind, BlobSource.source_id).where(
                        BlobSource.blob_id == first.id
                    )
                )
            ).all()
        )
    assert row.reach == Reach.workspace.value
    assert row.project_id == symbolum
    assert row.text is not None and row.text.endswith(" today")
    assert ("note", "917b3939") in sources


async def test_two_project_facts_in_two_projects_stay_two_and_the_write_says_so() -> None:
    """A near-identical text in two projects, both project facts, is two
    facts ("the migration head is N" of two repositories): merging them would
    lose one. The write keeps both and names the other, so the writer can
    widen it if it is in fact one lesson."""
    org, user = await _org()
    alpha = await _project(org, user, "Alpha")
    beta = await _project(org, user, "Beta")
    word = _token()
    body = f"state {word} the head of the migrations of this repository is the one named here " * 3
    first = (await _write(org, user, body, project=alpha, reach=Reach.project)).blob
    second = await _write(org, user, body, project=beta, reach=Reach.project)

    assert second.merged_into is None
    assert second.blob.id != first.id
    assert [n.blob_id for n in second.similar_elsewhere] == [first.id]
    assert await _count(org, user, word) == 2


async def test_the_agent_channel_requires_an_explicit_reach_and_others_default_to_project() -> None:
    org, user = await _org()
    alpha = await _project(org, user, "Alpha")
    with pytest.raises(UnprocessableError) as refused:
        await _write(org, user, f"lesson {_token()}", project=alpha, reach=None)
    assert refused.value.code == MessageCode.MEMORY_REACH_REQUIRED

    plain = (
        await _write(org, user, f"note {_token()}", project=alpha, reach=None, channel_key=None)
    ).blob
    assert plain.reach == Reach.project.value

    with pytest.raises(UnprocessableError) as unknown:
        memory_svc.parse_reach("everywhere")
    assert unknown.value.code == MessageCode.MEMORY_REACH_INVALID


async def test_the_mcp_write_reports_the_merge() -> None:
    org, user = await _org()
    alpha = await _project(org, user, "Alpha")
    word = _token()
    body = f"lesson {word} " + "the same words repeated so the bag is large enough " * 4
    reset = _PRINCIPAL.set((user, org, None))
    try:
        first = await memory_write(
            "",
            "",
            text=body,
            operation_id="r-w1",
            project_id=str(alpha),
            channel_key="agent",
            reach="workspace",
            namespace="agent",
        )
        second = await memory_write(
            "",
            "",
            text=body + " again",
            operation_id="r-w2",
            project_id=str(alpha),
            channel_key="agent",
            reach="project",
            namespace="agent",
        )
    finally:
        _PRINCIPAL.reset(reset)
    assert first["reach"] == "workspace"
    assert second["id"] == first["id"]
    assert second["deduplicated"]["blob_id"] == first["id"]
    assert second["reach"] == "workspace"  # a merge never narrows


async def test_merge_duplicate_folds_the_copy_into_the_survivor() -> None:
    """The repair for copies written before deduplication: the data step of
    the deploy (scripts/memory_merge_duplicate.py) calls this."""
    org, user = await _org()
    symbolum = await _project(org, user, "Symbolum")
    collatz = await _project(org, user, "Collatz")
    word = _token()
    keep = (
        await _write(org, user, f"{word} kept wording", project=symbolum, reach=Reach.project)
    ).blob
    async with tenant_session(str(org), str(user)) as s:
        copy = await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=collatz,
            text_body=f"{word} copied wording, unrelated enough to stay a second row",
            operation_id="r-copy",
            namespace="agent",
            channel_key="agent",
            reach=Reach.project,
            sources=[("note", "917b3939")],
        )
    async with tenant_session(str(org), str(user)) as s:
        merged = await memory_svc.merge_duplicate(
            s,
            org_id=org,
            actor_id=user,
            survivor_id=keep.id,
            duplicate_id=copy.id,
            reach=Reach.workspace,
            text_body=f"{word} one decision, recalled from every project",
            operation_id="r-merge",
        )
        assert merged.id == keep.id
    async with tenant_session(str(org), str(user)) as s:
        rows = (
            (await s.execute(select(MemoryBlob).where(MemoryBlob.text.contains(word))))
            .scalars()
            .all()
        )
        tags = set(
            (await s.execute(select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == keep.id)))
            .scalars()
            .all()
        )
        sources = set(
            (
                await s.execute(
                    select(BlobSource.source_kind, BlobSource.source_id).where(
                        BlobSource.blob_id == keep.id
                    )
                )
            ).all()
        )
    assert [r.id for r in rows] == [keep.id]
    assert rows[0].reach == "workspace" and rows[0].project_id == symbolum
    assert rows[0].text == f"{word} one decision, recalled from every project"
    assert collatz not in tags  # the copy's origin does not become a second project
    assert ("note", "917b3939") in sources
    assert await _recall(org, user, collatz, word) == {keep.id}


async def test_a_gone_project_is_named_by_its_id_not_dropped() -> None:
    """None means "no project"; a blob whose origin no longer resolves has
    one. Moved here from the whoami unit test when the label became the
    service's (one definition for every surface)."""
    org, user = await _org()
    gone = uuid.uuid4()
    named, loose = MemoryBlob(id=uuid.uuid4(), project_id=gone), MemoryBlob(id=uuid.uuid4())
    async with tenant_session(str(org), str(user)) as s:
        labels = await memory_svc.origin_project_names(s, [named, loose])
    assert labels == {named.id: f"unknown project {str(gone)[:8]}", loose.id: None}
