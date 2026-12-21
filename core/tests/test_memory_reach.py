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


# --- Index blobs are not memories (non-author verification of 85c1274c) -----
#
# A task, a note part and a comment are each indexed as blobs in
# ``memory_blobs``, bound to their source by a pointer row, and rewritten by
# the next sync of that source. Folding one into a memory, folding a memory
# into one, or widening its reach treats a copy of a task's text as a lesson.
# ``memory.is_free_memory`` is the one predicate every merge and reach path
# reads.
#
# Observed RED on 85c1274c (before the fix), with these tests as written:
# - test_merge_refuses_an_index_blob[task|note_part|comment]: "DID NOT RAISE",
#   the index blob was deleted and the survivor took its source;
# - test_merge_refuses_the_same_memory_as_survivor_and_copy: raised
#   DomainError memory.cross_subject, not UnprocessableError;
# - test_set_reach_refuses_an_index_blob[task|note_part|comment]: "DID NOT
#   RAISE";
# - test_a_write_never_merges_into_an_index_blob[comment_on_note]: the write
#   returned the comment's blob as merged (the dedup neighbourhood excluded
#   task and note-part pointers and not comment pointers); the [task] and
#   [note_part] cases passed, they were already excluded;
# - test_the_merge_script_refuses_before_its_dry_run[same|index]: exit 0.


async def _index_blobs(org: uuid.UUID, user: uuid.UUID, word: str) -> dict[str, uuid.UUID]:
    """One blob of each kind of index: a task's, a note part's and a
    comment's (on a note part, so it lives in the ``note`` namespace a memory
    write defaults to)."""
    from mycelium_core.models.comment_index_pointer import CommentIndexPointer
    from mycelium_core.models.note import NoteKind
    from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
    from mycelium_core.models.task_index_pointer import TaskIndexPointer
    from mycelium_core.services import annotations as anno
    from mycelium_core.services import note_parts as np
    from mycelium_core.services import notes as nt
    from mycelium_core.services import tasks as tasks_svc

    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"{word} task")
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="N", text=f"{word} note body"
        )
        part = await np.create_part(
            s, org_id=org, actor_id=user, note_id=note.id, body=f"{word} second part"
        )
        comment = await anno.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="note_part",
            doc_id=part.id,
            body=f"{word} a comment on the part, long enough to be its own text",
        )
        task_id, note_id, comment_id = task.id, note.id, comment.id
    async with tenant_session(str(org), str(user)) as s:
        return {
            "task": (
                await s.execute(
                    select(TaskIndexPointer.blob_id).where(TaskIndexPointer.task_id == task_id)
                )
            ).scalar_one(),
            "note_part": (
                await s.execute(
                    select(NotePartIndexPointer.blob_id)
                    .where(NotePartIndexPointer.note_id == note_id)
                    .limit(1)
                )
            ).scalar_one(),
            "comment": (
                await s.execute(
                    select(CommentIndexPointer.blob_id).where(
                        CommentIndexPointer.comment_id == comment_id
                    )
                )
            ).scalar_one(),
        }


async def _still_indexed(org: uuid.UUID, user: uuid.UUID, blob_id: uuid.UUID) -> bool:
    """The blob exists and a pointer still binds it to its source."""
    from mycelium_core.models.comment_index_pointer import CommentIndexPointer
    from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
    from mycelium_core.models.task_index_pointer import TaskIndexPointer

    async with tenant_session(str(org), str(user)) as s:
        if (
            await s.execute(select(MemoryBlob.id).where(MemoryBlob.id == blob_id))
        ).scalar_one_or_none() is None:
            return False
        for pointer in (TaskIndexPointer, NotePartIndexPointer, CommentIndexPointer):
            bound = (
                await s.execute(select(pointer.blob_id).where(pointer.blob_id == blob_id))
            ).first()
            if bound is not None:
                return True
    return False


async def _sources(org: uuid.UUID, user: uuid.UUID, blob_id: uuid.UUID) -> set[tuple[str, str]]:
    async with tenant_session(str(org), str(user)) as s:
        return set(
            (
                await s.execute(
                    select(BlobSource.source_kind, BlobSource.source_id).where(
                        BlobSource.blob_id == blob_id
                    )
                )
            ).all()
        )


@pytest.mark.parametrize("kind", ["task", "note_part", "comment"])
async def test_merge_refuses_an_index_blob(kind: str) -> None:
    """Neither as the copy (it would be deleted and its source taken by the
    survivor) nor as the survivor (a memory would be folded into a text the
    next sync of its source overwrites)."""
    org, user = await _org()
    word = _token()
    index = (await _index_blobs(org, user, word))[kind]
    keep = (
        await _write(org, user, f"{word} a free memory", project=None, reach=Reach.project)
    ).blob
    before = await _sources(org, user, keep.id)
    for survivor_id, duplicate_id in ((keep.id, index), (index, keep.id)):
        async with tenant_session(str(org), str(user)) as s:
            with pytest.raises(UnprocessableError) as refused:
                await memory_svc.merge_duplicate(
                    s,
                    org_id=org,
                    actor_id=user,
                    survivor_id=survivor_id,
                    duplicate_id=duplicate_id,
                    reach=Reach.workspace,
                    operation_id=f"r-merge-{uuid.uuid4().hex[:8]}",
                )
        assert refused.value.code == MessageCode.MEMORY_INDEX_BLOB
        assert refused.value.params["blob"] == str(index)
    assert await _still_indexed(org, user, index)
    assert await _sources(org, user, keep.id) == before
    assert await _count(org, user, f"{word} a free memory") == 1


async def test_merge_refuses_the_same_memory_as_survivor_and_copy() -> None:
    org, user = await _org()
    word = _token()
    keep = (await _write(org, user, f"{word} only one", project=None, reach=Reach.project)).blob
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(UnprocessableError) as refused:
            await memory_svc.merge_duplicate(
                s,
                org_id=org,
                actor_id=user,
                survivor_id=keep.id,
                duplicate_id=keep.id,
                reach=Reach.workspace,
                operation_id="r-merge-self",
            )
    assert refused.value.code == MessageCode.MEMORY_MERGE_SAME
    assert await _count(org, user, word) == 1


@pytest.mark.parametrize("kind", ["task", "note_part", "comment"])
async def test_set_reach_refuses_an_index_blob(kind: str) -> None:
    """Widening a task's indexed text would serve it to every project's
    recall as if it were a lesson."""
    org, user = await _org()
    word = _token()
    index = (await _index_blobs(org, user, word))[kind]
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(UnprocessableError) as refused:
            await memory_svc.set_reach(
                s,
                org_id=org,
                actor_id=user,
                blob_id=index,
                reach=Reach.workspace,
                expected_reach=Reach.project,
            )
    assert refused.value.code == MessageCode.MEMORY_INDEX_BLOB
    async with tenant_session(str(org), str(user)) as s:
        reach = (
            await s.execute(select(MemoryBlob.reach).where(MemoryBlob.id == index))
        ).scalar_one()
    assert reach == Reach.project.value


@pytest.mark.parametrize(
    ("kind", "namespace"),
    [("task", "task"), ("note_part", "note"), ("comment_on_note", "note")],
)
async def test_a_write_never_merges_into_an_index_blob(kind: str, namespace: str) -> None:
    """A memory written with the very text of an index blob, in its
    namespace, is a new memory: the index blob keeps its text."""
    org, user = await _org()
    word = _token()
    index = (await _index_blobs(org, user, word))[kind.removesuffix("_on_note")]
    async with tenant_session(str(org), str(user)) as s:
        text = (await s.execute(select(MemoryBlob.text).where(MemoryBlob.id == index))).scalar_one()
        outcome = await memory_svc.write_memory(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=text,
            operation_id=f"r-{uuid.uuid4().hex[:8]}",
            namespace=namespace,
            reach=Reach.workspace,
            dedupe=True,
        )
    assert outcome.blob.id != index
    assert await _still_indexed(org, user, index)


def _load_script(name: str) -> object:
    """A script under scripts/, loaded as the module it is when run."""
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before it runs: a dataclass resolves its annotations
    # through sys.modules.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _merge_script() -> object:
    return _load_script("memory_merge_duplicate")


@pytest.mark.parametrize("case", ["same", "index"])
async def test_the_merge_script_refuses_before_its_dry_run(
    case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The dry run is what the deploy reads before merging: it must refuse
    what the merge refuses, with the same code, not promise a deletion."""
    org, user = await _org()
    word = _token()
    keep = (await _write(org, user, f"{word} survivor", project=None, reach=Reach.project)).blob
    duplicate = keep.id if case == "same" else (await _index_blobs(org, user, word))["task"]
    script = _merge_script()
    code = await script.main(  # type: ignore[attr-defined]
        [
            "--survivor",
            str(keep.id),
            "--duplicate",
            str(duplicate),
            "--reach",
            "workspace",
            "--dry-run",
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    expected = MessageCode.MEMORY_MERGE_SAME if case == "same" else MessageCode.MEMORY_INDEX_BLOB
    assert expected.value in err
    assert await _count(org, user, f"{word} survivor") == 1


def _measure_script() -> object:
    return _load_script("measure_dedup_threshold")


async def test_the_threshold_measurement_pairs_free_memories_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The ``db`` mode of scripts/measure_dedup_threshold.py reads the
    population the threshold acts on: two near-identical free memories are a
    pair it prints, by id, and an index blob with the same text is not in
    it, because it reads the same ``is_free_memory`` the deduplication does."""
    org, user = await _org()
    word = _token()
    body = f"{word} " + " ".join(f"w{i}" for i in range(40))
    a = (await _write(org, user, body, project=None, reach=Reach.project)).blob
    async with tenant_session(str(org), str(user)) as s:
        b = await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=body + " w41",
            operation_id="r-measure",
            namespace="agent",
            channel_key="agent",
            reach=Reach.project,
        )
    index = (await _index_blobs(org, user, word))["task"]
    code = await _measure_script().db(0.9, "fake-embed")  # type: ignore[attr-defined]
    out = capsys.readouterr().out
    assert code == 0
    pair = next(line for line in out.splitlines() if str(a.id) in line and str(b.id) in line)
    assert float(pair.split()[0]) >= 0.9
    assert str(index) not in out


async def test_a_retried_write_that_merged_returns_the_memory_it_merged_into() -> None:
    """Idempotency (task 35f3f3a9) meets deduplication: a write that merged
    records the memory it merged into under its key, so its retry is a replay
    of that memory, not a sibling still in flight and not a second merge.

    Observed RED before the merge path recorded the key (the rebase onto
    fc4292c4 put the record only after the insert path): the retry was refused
    as a claim still in flight."""
    org, user = await _org()
    word = _token()
    body = f"{word} " + " ".join(f"w{i}" for i in range(40))
    first = (await _write(org, user, body, project=None, reach=Reach.workspace)).blob
    outcomes = []
    for _ in range(2):
        async with tenant_session(str(org), str(user)) as s:
            outcomes.append(
                await memory_svc.write_memory(
                    s,
                    org_id=org,
                    actor_id=user,
                    project_id=None,
                    text_body=body + " w41",
                    operation_id="r-retry",
                    namespace="agent",
                    channel_key="agent",
                    reach=Reach.workspace,
                    dedupe=True,
                    idempotency_key=f"k-{word}",
                )
            )
    assert outcomes[0].merged_into is not None and outcomes[0].blob.id == first.id
    assert outcomes[1].blob.id == first.id
    assert await _count(org, user, word) == 1
