"""The register of the memories served and used (docs/adr/0135).

Which functions recall is read from the code (``_recall_sites``), so a new one
fails here until it records what it gives and somebody writes, below, how it
is called.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field

import pytest
import sqlalchemy as sa
from _recall_sites import RECORDS, Function, calls, recall_sites  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from test_note_erasure_read_set import _account, _message  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,  # noqa: F401 - the fixture, used by name
    _Org,
    _org,
)
from test_verify_ef7d062d_attacks import _Mailbox  # type: ignore[import-not-found]
from test_verify_ef7d062d_r2_attacks import _EchoLLM  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_core.db import admin_session
from mycelium_core.models.email import EmailResponderJob
from mycelium_core.models.memory_blob import MemoryBlob, Reach
from mycelium_core.models.memory_exposure import (
    CitingKind,
    ExposureEvent,
    MemoryExposure,
    RecallSurface,
)
from mycelium_core.models.note import NoteKind
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.user import User
from mycelium_core.models.verification import FailureCause
from mycelium_core.services import annotations as annotations_svc
from mycelium_core.services import (
    assistant,
    email_responder,
    memory_exposures,
    note_derivation,
    startup_context,
    task_context,
    taxonomy,
    work_handoff,
)
from mycelium_core.services import auth as auth_svc
from mycelium_core.services import email as email_svc
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.handoff_form import HandoffIn
from mycelium_core.services.startup_context import StartRole
from mycelium_core.services.verifications import Attack, AttackKind, CheckReport
from mycelium_mcp import server
from mycelium_mcp.gateway import execute_tool
from mycelium_mcp.server import _PRINCIPAL

pytestmark = pytest.mark.usefixtures("_embedder")

OTHER = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}

#: In every memory, in the title of the task and of the note, and what an
#: email of ``_message`` is about: every recall below asks for it.
_ABOUT = "Contract"


@dataclass
class _Shelf:
    """A workspace with memories about one thing, and a task and a note about
    it too, whose index the same searches find."""

    o: _Org
    project: uuid.UUID
    task: uuid.UUID
    #: Each memory by the word only it has.
    memories: dict[str, uuid.UUID] = field(default_factory=dict)

    async def learn(self, *, channel: str = "agent") -> uuid.UUID:
        word = "zq" + uuid.uuid4().hex[:12]
        async with self.o.session(PERSON) as s:
            blob = await memory_svc.write_blob(
                s,
                org_id=self.o.org,
                actor_id=self.o.user,
                project_id=self.project if channel == "agent" else None,
                text_body=f"{_ABOUT} lesson {word}",
                operation_id=uuid.uuid4().hex,
                namespace=channel,
                channel_key=channel,
                reach=Reach.project if channel == "agent" else Reach.workspace,
            )
        self.memories[word] = blob.id
        return blob.id

    def in_text(self, text: str) -> list[uuid.UUID | None]:
        """The memories a text gives, in its order."""
        at = {text.find(word): blob for word, blob in self.memories.items() if word in text}
        return [at[i] for i in sorted(at)]

    async def worker_on_task(self, who: dict[str, str]) -> uuid.UUID:
        worker: uuid.UUID = await self.o.worker("reader", who)
        await self.o.take(who, self.task, worker)
        return worker

    async def rows(self, event: ExposureEvent | None = None) -> list[MemoryExposure]:
        async with self.o.session(PERSON) as s:
            asked = select(MemoryExposure).where(MemoryExposure.org_id == self.o.org)
            if event is not None:
                asked = asked.where(MemoryExposure.event == event.value)
            return list(
                (await s.execute(asked.order_by(MemoryExposure.at, MemoryExposure.rank))).scalars()
            )

    async def lease(self) -> uuid.UUID:
        async with self.o.session(PERSON) as s:
            held = select(TaskLease.id).where(
                TaskLease.task_id == self.task, TaskLease.released_at.is_(None)
            )
            return (await s.execute(held)).scalar_one()


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
async def shelf() -> _Shelf:
    o = await _org()
    async with o.session(PERSON) as s:
        project = await taxonomy.create_project(s, org_id=o.org, actor_id=o.user, name="p")
        task = await tasks_svc.create_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            title=f"{_ABOUT} renewal",
            description="what to do",
            tag_ids=[project.id],
        )
        made = _Shelf(o, project.id, task.id)
        await notes_svc.create_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            kind=NoteKind.text,
            title=f"{_ABOUT} notes",
            text=f"{_ABOUT} of last year",
        )
    for _ in range(3):
        await made.learn()
    await made.learn(channel="email")
    return made


@contextmanager
def _as_agent(shelf: _Shelf) -> Iterator[None]:
    reset = _PRINCIPAL.set((shelf.o.user, shelf.o.org, uuid.UUID(AGENT["actor_subject_id"])))
    try:
        yield
    finally:
        _PRINCIPAL.reset(reset)


@asynccontextmanager
async def _rest(shelf: _Shelf, worker: uuid.UUID | None = None) -> AsyncIterator[AsyncClient]:
    async with admin_session() as s:
        pair = await auth_svc._issue_login_pair(s, user=await s.get_one(User, shelf.o.user))
    head = {
        "Authorization": f"Bearer {pair.access_token}",
        "X-Workspace-Id": str(shelf.o.org),
    } | ({"X-Mycelium-Worker": str(worker)} if worker else {})
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=head
    ) as c:
        yield c


# ------------------------------------------------- every path that recalls


@dataclass(frozen=True)
class _Given:
    """What a caller read in its answer, in order; None for what is there and
    is not a memory."""

    surface: RecallSurface
    ids: list[uuid.UUID | None]
    worker: uuid.UUID | None = None
    on_task: bool = False
    held: bool = False


async def _whoami(shelf: _Shelf) -> _Given:
    with _as_agent(shelf):
        me = await server.whoami("", "")
    return _Given(RecallSurface.whoami, [uuid.UUID(e["id"]) for e in me["memory_lane"]["recall"]])


async def _mcp_memory_search(shelf: _Shelf) -> _Given:
    worker = await shelf.worker_on_task(AGENT)
    with _as_agent(shelf):
        got = await execute_tool(
            name="memory_search", arguments={"query": _ABOUT, "worker_id": str(worker)}
        )
    ids = [uuid.UUID(h["blob"]["id"]) for h in got["hits"]]
    return _Given(RecallSurface.memory_search, ids, worker, on_task=True, held=True)


async def _mcp_search(shelf: _Shelf) -> _Given:
    worker = await shelf.worker_on_task(AGENT)
    with _as_agent(shelf):
        got = await execute_tool(
            name="search", arguments={"query": _ABOUT, "worker_id": str(worker)}
        )
    # A search answers with the first digits of an id.
    whole = {str(i)[:8]: i for i in shelf.memories.values()}
    ids = [whole[h["blob_id"]] if h.get("blob_id") else None for h in got["hits"]]
    return _Given(RecallSurface.search, ids, worker, on_task=True, held=True)


async def _operation_recall(shelf: _Shelf) -> _Given:
    worker = await shelf.worker_on_task(AGENT)
    with _as_agent(shelf):
        got = await execute_tool(
            name="memory_recall", arguments={"query": _ABOUT, "worker_id": str(worker)}
        )
    entries = got["items"] if isinstance(got, dict) else got
    ids = [uuid.UUID(e["id"]) for e in entries]
    return _Given(RecallSurface.memory_recall, ids, worker, on_task=True, held=True)


async def _rest_memory_search(shelf: _Shelf) -> _Given:
    worker = await shelf.worker_on_task(PERSON)
    async with _rest(shelf, worker) as c:
        r = await c.post("/memory/search", json={"query": _ABOUT, "operation_id": uuid.uuid4().hex})
    assert r.status_code == 200, r.text
    ids = [uuid.UUID(h["blob"]["id"]) for h in r.json()]
    return _Given(RecallSurface.memory_search, ids, worker, on_task=True, held=True)


async def _rest_search(shelf: _Shelf) -> _Given:
    async with _rest(shelf) as c:
        r = await c.post("/search", json={"q": _ABOUT})
    assert r.status_code == 200, r.text
    hits = r.json()
    ids = [uuid.UUID(h["blob_id"]) if h["kind"] == "blob" else None for h in hits]
    return _Given(RecallSurface.search, ids)


async def _a_task_taken(shelf: _Shelf) -> _Given:
    worker = await shelf.o.worker("taker")
    async with shelf.o.session(AGENT, worker=worker) as s:
        lease = await leases_svc.acquire(
            s, org_id=shelf.o.org, actor_id=shelf.o.user, task_id=shelf.task, worker_id=worker
        )
        context = await task_context.on_take(
            s, org_id=shelf.o.org, actor_id=shelf.o.user, lease=lease, include=None
        )
    assert context is not None
    return _Given(
        RecallSurface.task_context, shelf.in_text(context.text), worker, on_task=True, held=True
    )


async def _a_session_started(shelf: _Shelf) -> _Given:
    async with shelf.o.session(AGENT) as s:
        started = await startup_context.for_project(
            s,
            org_id=shelf.o.org,
            actor_id=shelf.o.user,
            project=str(shelf.project),
            role=StartRole.implement,
        )
    return _Given(RecallSurface.start_context, shelf.in_text(started.text), on_task=True)


async def _the_assistant_searched(shelf: _Shelf) -> _Given:
    async with shelf.o.session(PERSON) as s:
        seen = await assistant._run_tool(
            s,
            org_id=shelf.o.org,
            actor_id=shelf.o.user,
            action=assistant._Action("search", {"q": _ABOUT}),
            reads=note_derivation.ReadSet(),
            model_id="m",
        )
    ids = [
        uuid.UUID(i) if kind == "blob" else None
        for kind, i in re.findall(r"(task|note|blob):([0-9a-f-]{36})", seen)
    ]
    return _Given(RecallSurface.assistant, ids)


async def _an_email_drafted(shelf: _Shelf) -> _Given:
    org, user = shelf.o.org, shelf.o.user
    prompt: list[str] = []

    def answer(messages: object) -> str:
        prompt.append(str(messages))
        return "ok"

    async with shelf.o.session(PERSON) as s:
        account = await _account(s, org, user)
        incoming = _message(
            None,
            "any news?",
            provider_id=uuid.uuid4().hex,
            header=f"<{uuid.uuid4().hex}@example.test>",
        )
        await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=account, connector=_Mailbox([incoming])
        )
        await email_svc.enqueue_pending_drafts(s, org_id=org, user_id=user, account_id=account)
        await email_responder.claim_pending(s, limit=10)
        job = (await s.execute(select(EmailResponderJob))).scalar_one()
        await email_responder.generate_draft(
            s,
            org_id=org,
            actor_id=user,
            job=job,
            reads=note_derivation.ReadSet(),
            provider=_EchoLLM(answer),
        )
    return _Given(RecallSurface.email_draft, shelf.in_text(prompt[0]))


_CALLED: dict[Function, Callable[[_Shelf], Awaitable[_Given]]] = {
    ("mycelium_api.routers.memory", "search"): _rest_memory_search,
    ("mycelium_api.routers.search", "search"): _rest_search,
    ("mycelium_core.operations.memory", "recall"): _operation_recall,
    ("mycelium_core.services.assistant", "_run_tool"): _the_assistant_searched,
    ("mycelium_core.services.email_responder", "generate_draft"): _an_email_drafted,
    ("mycelium_core.services.startup_context", "_compose"): _a_session_started,
    ("mycelium_core.services.task_context", "on_take"): _a_task_taken,
    ("mycelium_mcp.server", "memory_search"): _mcp_memory_search,
    ("mycelium_mcp.server", "search"): _mcp_search,
    ("mycelium_mcp.server", "whoami"): _whoami,
}

#: What recalls and gives no memory to anybody, and why.
_GIVES_NONE: dict[Function, str] = {
    ("mycelium_core.services.agent_runtime", "_run_tool"): "the run is told how many, not which",
    ("mycelium_core.services.focus_context", "_retrieval_ranks"): "ranks the notes of a walk",
    ("mycelium_core.services.eval_baselines", "run_baselines"): "a measure of the ranking",
    ("mycelium_core.services.eval_baselines", "run_written_reference_ab"): "the same",
    ("mycelium_core.services.eval_offline", "run_eval"): "the same",
    ("mycelium_core.services.eval_public_bench", "score_instance"): "the same",
}


def test_every_function_that_recalls_records_what_it_gives() -> None:
    recording, gives_none, unanswered = recall_sites(set(_GIVES_NONE))
    assert unanswered == set(), "recalls memories, and nothing records which it gave"
    assert gives_none == set(_GIVES_NONE), "listed and no longer recalls"
    assert recording == set(_CALLED), "a call below for each"
    # The reading sees what is known: whoever records was reached as one that
    # recalls, and every surface is somebody's.
    assert {f for f, called in calls().items() if RECORDS in called} == recording


@pytest.mark.parametrize("site", sorted(_CALLED), ids=".".join)
async def test_a_recall_adds_a_row_for_each_memory_it_gave(shelf: _Shelf, site: Function) -> None:
    given = await _CALLED[site](shelf)
    known = set(shelf.memories.values())
    expected = [(rank, i) for rank, i in enumerate(given.ids, start=1) if i in known]
    assert expected, "the call gave no memory"
    rows = await shelf.rows()
    assert [(r.rank, r.blob_id) for r in rows] == expected
    held = await shelf.lease() if given.held else None
    assert {(r.event, r.surface, r.worker_id, r.task_id, r.lease_id) for r in rows} == {
        ("served", given.surface, given.worker, shelf.task if given.on_task else None, held)
    }
    assert {r.probability for r in rows} == {1}
    assert len({r.call_id for r in rows}) == 1
    assert {(r.source_kind, r.source_id) for r in rows} == {(None, None)}


def test_every_surface_is_given_by_one_of_the_calls() -> None:
    """A value of the enumeration nothing writes would be a surface that was
    retired, or one that records under another's name."""
    import ast

    from _recall_sites import _modules

    named = {
        node.attr
        for tree in _modules().values()
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "RecallSurface"
    }
    assert named == {s.name for s in RecallSurface}


# ------------------------------------------------- when it is written


async def _serve(shelf: _Shelf, ids: list[uuid.UUID], *, fail: bool = False) -> None:
    async with shelf.o.session(PERSON) as s:
        await memory_exposures.served(
            s, org_id=shelf.o.org, surface=RecallSurface.search, blob_ids=ids
        )
        if fail:
            raise RuntimeError("the call fails")


async def test_what_a_call_gives_twice_is_one_row_and_a_failed_call_gives_nothing(
    shelf: _Shelf,
) -> None:
    a, b, *_ = shelf.memories.values()
    with pytest.raises(RuntimeError):
        await _serve(shelf, [a, b], fail=True)
    assert await shelf.rows() == []
    await _serve(shelf, [b, a, b])
    assert [(r.rank, r.blob_id) for r in await shelf.rows()] == [(1, b), (2, a)]


async def test_a_page_goes_on_with_the_ranks_of_the_one_before(shelf: _Shelf) -> None:
    async with _rest(shelf) as c:
        for offset in (0, 2):
            r = await c.post("/search", json={"q": _ABOUT, "limit": 2, "offset": offset})
            assert r.status_code == 200, r.text
    async with shelf.o.session(PERSON) as s:
        ranks = list((await s.execute(select(MemoryExposure.rank))).scalars())
    assert ranks and len(ranks) == len(set(ranks))
    assert max(ranks) > 2


async def test_a_worker_with_two_tasks_is_not_guessed_to_be_on_one(shelf: _Shelf) -> None:
    worker = await shelf.worker_on_task(AGENT)
    await shelf.o.take(AGENT, await shelf.o.task(), worker)
    async with shelf.o.session(AGENT, worker=worker) as s:
        await memory_exposures.served(
            s,
            org_id=shelf.o.org,
            surface=RecallSurface.search,
            blob_ids=list(shelf.memories.values()),
        )
    assert {(r.worker_id, r.task_id, r.lease_id) for r in await shelf.rows()} == {
        (worker, None, None)
    }


@contextmanager
def _refused_by_the_database(owner: sa.Engine, org: uuid.UUID) -> Iterator[None]:
    with owner.begin() as c:
        c.exec_driver_sql(
            "CREATE FUNCTION zz_refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            f"IF NEW.org_id = '{org}' THEN RAISE EXCEPTION 'refused'; END IF; RETURN NEW; END $$"
        )
        c.exec_driver_sql(
            "CREATE TRIGGER zz_refuse BEFORE INSERT ON memory_exposure"
            " FOR EACH ROW EXECUTE FUNCTION zz_refuse()"
        )
    try:
        yield
    finally:
        with owner.begin() as c:
            c.exec_driver_sql("DROP FUNCTION zz_refuse() CASCADE")


async def test_a_recall_is_answered_when_the_database_refuses_the_register(
    shelf: _Shelf, owner: sa.Engine
) -> None:
    with _refused_by_the_database(owner, shelf.o.org):
        assert (await _rest_search(shelf)).ids
    assert await shelf.rows() == []


async def test_a_recall_does_not_wait_for_the_register(shelf: _Shelf, owner: sa.Engine) -> None:
    """Somebody holds the table. Without a limit on the wait the answer came
    when they let it go, which here is never."""
    with owner.begin() as c:
        c.exec_driver_sql("LOCK TABLE memory_exposure IN ACCESS EXCLUSIVE MODE")
        assert (await asyncio.wait_for(_rest_search(shelf), 60)).ids
    assert await shelf.rows() == []


async def test_a_memory_being_erased_is_left_out_and_the_others_are_recorded(
    shelf: _Shelf,
) -> None:
    held, free, *_ = shelf.memories.values()
    async with shelf.o.session(PERSON) as s:
        await s.execute(select(MemoryBlob.id).where(MemoryBlob.id == held).with_for_update())
        await asyncio.wait_for(_serve(shelf, [held, free]), 60)
    assert [(r.rank, r.blob_id) for r in await shelf.rows()] == [(2, free)]


async def test_a_memory_being_edited_is_recorded(shelf: _Shelf) -> None:
    held, *_ = shelf.memories.values()
    async with shelf.o.session(PERSON) as s:
        await s.execute(update(MemoryBlob).where(MemoryBlob.id == held).values(text="edited"))
        await asyncio.wait_for(_serve(shelf, [held]), 60)
    assert [r.blob_id for r in await shelf.rows()] == [held]


async def test_recalls_of_the_same_memories_in_opposite_orders_all_succeed(
    shelf: _Shelf,
) -> None:
    """Seen failing with the memories locked for update one by one in the
    order served and no timeout: 9 of the 12 calls ended in a deadlock, and
    their rows were lost."""
    for _ in range(12):
        await shelf.learn()
    ids = list(shelf.memories.values())
    n = 12
    await asyncio.gather(*(_serve(shelf, ids if i % 2 else ids[::-1]) for i in range(n)))
    assert len(await shelf.rows()) == n * len(ids)


# ------------------------------------------------- a citation is a use


async def _comment(shelf: _Shelf, body: str) -> uuid.UUID:
    async with shelf.o.session(PERSON) as s:
        made = await annotations_svc.create_comment(
            s,
            org_id=shelf.o.org,
            actor_id=shelf.o.user,
            doc_kind="task_description",
            doc_id=shelf.task,
            body=body,
        )
        return made.id


async def test_a_comment_that_names_a_memory_is_a_use_of_it(shelf: _Shelf) -> None:
    a, b, c, d = shelf.memories.values()
    said = await _comment(
        shelf,
        f"As in @{str(a)[:8]}, and @memory:{b}. Not `@{str(c)[:8]}`, nor {str(d)[:8]}.",
    )
    rows = await shelf.rows()
    assert {(r.event, r.blob_id, r.source_kind, r.source_id, r.task_id) for r in rows} == {
        ("cited", i, CitingKind.comment, said, shelf.task) for i in (a, b)
    }


async def test_a_check_report_and_a_handoff_that_name_a_memory_are_uses_of_it(
    shelf: _Shelf,
) -> None:
    """The handoff names one in its text and one in its list of the memories
    it rests on."""
    a, b, c, _ = shelf.memories.values()
    o, task = shelf.o, shelf.task
    worker = await shelf.worker_on_task(AGENT)
    await o.move(AGENT, task, "working", worker)
    await o.take(AGENT, task, worker)
    lease = await shelf.lease()
    async with o.session(AGENT, worker=worker) as s:
        await work_handoff.write(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task,
            handoff=HandoffIn.model_validate(
                {
                    "done": [{"what": f"done as @{str(a)[:8]} says"}],
                    "remaining": "",
                    "decided": "",
                    "doubts": "",
                    "outside": [],
                    "memory_ids": [str(b)],
                }
            ),
        )
    rows = await shelf.rows()
    assert {(r.blob_id, r.source_kind, r.worker_id, r.task_id, r.lease_id) for r in rows} == {
        (i, CitingKind.note_part, worker, task, lease) for i in (a, b)
    }

    await o.move(AGENT, task, "checking", worker)
    checker = await o.worker("checker", OTHER)
    await o.take(OTHER, task, checker)
    report = CheckReport(
        cause=FailureCause.implementation,
        attacks=[
            Attack(
                command="pytest",
                kind=AttackKind.absence,
                exit_code=1,
                expected_exit=1,
                note=f"it fails as @{str(c)[:8]} says",
            )
        ],
    )
    await o.move(OTHER, task, "working", checker, report)
    (by_check,) = [r for r in await shelf.rows() if r.source_kind == CitingKind.check_report]
    assert (by_check.blob_id, by_check.worker_id, by_check.task_id) == (c, checker, task)


async def test_a_text_saved_again_cites_once_and_a_new_name_in_it_is_a_new_use(
    shelf: _Shelf,
) -> None:
    a, b, *_ = shelf.memories.values()
    async with shelf.o.session(PERSON) as s:
        note = await notes_svc.create_note(
            s,
            org_id=shelf.o.org,
            actor_id=shelf.o.user,
            kind=NoteKind.text,
            title="n",
            text=f"@{str(a)[:8]}",
        )
        note_id, version = note.id, note.version
    for text in (f"Again @{str(a)[:8]}", f"Again @{str(a)[:8]} and @{str(b)[:8]}"):
        async with shelf.o.session(PERSON) as s:
            version = await notes_svc.update_note(
                s,
                org_id=shelf.o.org,
                actor_id=shelf.o.user,
                note_id=note_id,
                expected_version=version,
                text=text,
            )
    rows = await shelf.rows()
    assert sorted((r.blob_id, r.source_kind) for r in rows) == sorted(
        (i, CitingKind.note_part) for i in (a, b)
    )


async def test_what_a_code_names_twice_or_not_as_a_memory_is_no_use(
    shelf: _Shelf, owner: sa.Engine
) -> None:
    a, b, *_ = shelf.memories.values()
    twin = uuid.UUID(str(a)[:8] + str(uuid.uuid4())[8:])
    async with shelf.o.session(PERSON) as s:
        index = select(MemoryBlob.id).where(MemoryBlob.id.not_in(shelf.memories.values()))
        of_a_note = (await s.execute(index.limit(1))).scalar_one()
    with owner.begin() as c:
        c.exec_driver_sql("SET LOCAL session_replication_role = replica")
        c.execute(sa.text("UPDATE memory_blobs SET id = :t WHERE id = :b"), {"t": twin, "b": b})
    await _comment(shelf, f"@{str(a)[:8]} and @{str(of_a_note)[:8]}")
    assert await shelf.rows() == []
    # Written whole, it names one.
    await _comment(shelf, f"@{a}")
    assert [r.blob_id for r in await shelf.rows()] == [a]


async def test_a_memory_asked_for_by_its_first_digits_is_opened(shelf: _Shelf) -> None:
    a, b, *_ = shelf.memories.values()
    with _as_agent(shelf):
        got = await execute_tool(name="memory_get_blob", arguments={"blob_id": str(a)[:8]})
        assert got["id"] == str(a)
        unknown = await execute_tool(name="memory_get_blob", arguments={"blob_id": "00000000"})
    assert unknown["error"]["code"] == "id.prefix_unknown"
    async with _rest(shelf) as c:
        assert (await c.get(f"/memory/blobs/{b}")).status_code == 200
        found = (await c.get(f"/lookup/{str(b)[:8]}", params={"kinds": "memory"})).json()
    assert [(m["kind"], m["id"], m["route_url"]) for m in found["matches"]] == [
        ("memory", str(b), f"/memory?blob={b}")
    ]
    assert [(r.event, r.blob_id) for r in await shelf.rows()] == [("opened", a), ("opened", b)]


# ------------------------------------------------- whose it is, and until when


async def test_a_member_of_one_workspace_reads_and_writes_no_row_of_another(
    shelf: _Shelf,
) -> None:
    await _serve(shelf, list(shelf.memories.values()))
    other = await _org()
    async with other.session(PERSON) as s:
        assert (await s.execute(sa.text("SELECT current_user"))).scalar_one() == "mycelium_app"
        assert list((await s.execute(select(MemoryExposure))).scalars()) == []
        for asked in (shelf.o.org, other.org):
            assert await memory_exposures.page(s, org_id=asked, limit=10) == []
    with pytest.raises(sa.exc.DBAPIError, match="row-level security"):
        async with other.session(PERSON) as s:
            s.add(
                MemoryExposure(
                    org_id=shelf.o.org,
                    blob_id=next(iter(shelf.memories.values())),
                    event=ExposureEvent.opened.value,
                )
            )
    assert len(await shelf.rows()) == len(shelf.memories)


async def test_a_row_goes_with_its_memory_and_forgets_the_person_who_went(
    shelf: _Shelf, owner: sa.Engine
) -> None:
    worker = await shelf.worker_on_task(AGENT)
    a, b, *_ = shelf.memories.values()
    async with shelf.o.session(AGENT, worker=worker) as s:
        await memory_exposures.served(
            s, org_id=shelf.o.org, surface=RecallSurface.search, blob_ids=[a, b]
        )
    async with shelf.o.session(PERSON) as s:
        await memory_svc.delete_blob(s, org_id=shelf.o.org, actor_id=shelf.o.user, blob_id=a)
    (left,) = await shelf.rows()
    assert (left.blob_id, left.worker_id, left.task_id) == (b, worker, shelf.task)
    # What closing a person's account comes to: the row of ``users`` goes, and
    # their sessions with it.
    with owner.begin() as c:
        c.exec_driver_sql("SET LOCAL session_replication_role = replica")
        c.execute(sa.text("DELETE FROM task_leases WHERE org_id = :o"), {"o": shelf.o.org})
        c.exec_driver_sql("SET LOCAL session_replication_role = origin")
        c.execute(sa.text("DELETE FROM agent_workers WHERE id = :w"), {"w": worker})
    (left,) = await shelf.rows()
    assert (left.blob_id, left.worker_id) == (b, None)


def test_the_register_holds_no_text() -> None:
    """Identifiers, numbers, instants, and words from the closed lists that
    the constraints of the table name."""
    from sqlalchemy import String

    words = {c.name for c in MemoryExposure.__table__.c if isinstance(c.type, String)}
    assert words == {"event", "surface", "source_kind"}


async def test_the_register_is_read_in_pages_from_the_oldest_row(shelf: _Shelf) -> None:
    ids = list(shelf.memories.values())
    for i in ids:
        await _serve(shelf, [i])
    await _comment(shelf, f"@{str(ids[0])[:8]}")
    seen: list[str] = []
    cursor: str | None = None
    async with _rest(shelf) as c:
        while True:
            r = await c.get(
                "/memory/exposures",
                params={"event": "served", "limit": 3} | ({"cursor": cursor} if cursor else {}),
            )
            assert r.status_code == 200, r.text
            seen += [row["blob_id"] for row in r.json()["items"]]
            cursor = r.json()["next_cursor"]
            if cursor is None:
                break
    assert seen == [str(i) for i in ids]
    with _as_agent(shelf):
        got = await execute_tool(name="memory_exposures", arguments={"blob_id": str(ids[0])})
    assert [row["event"] for row in got["items"]] == ["served", "cited"]
