"""Two proposals of one act on two objects never read the same, for every
act that can be proposed (task 5f5e8241, second round).

The verification of a23fe3ce found three acts whose rows were word for word
the same on different objects (a fact by its predicate alone, a decision by
its reason, a time entry by a memo it did not have) although hold releases
had been fixed: the test named the acts it checked. Here the acts and their
targets are the registry's. For each target two objects are made with the
SAME text a person reads, so that only what the server adds can tell them
apart, and a third way a person knows the object must be in the row.

A new act fails here until its target can be made (``_MAKERS``), its other
arguments are given (``_ARGUMENTS``) and its table has a name
(``person_acts._NAMES``).

Observed failing on a23fe3ce, four tests of six.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import os
import typing
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy import text
from test_decision_rows_name_their_object import (  # type: ignore[import-not-found]
    _listed,
    _propose,
    _titled,
)
from test_verification_record import (  # type: ignore[import-not-found]
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core import operations as ops
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.services import act_words, person_acts

__all__ = ["_embedder"]

#: Removed from a name before it is shown: twins the unique indexes admit.
_UNSEEN = "\u200b"
_TWINS = itertools.count(1)


class _World:
    """Writes the objects as the owner of the schema: what is under test is
    how they are named, not how they come to be."""

    def __init__(self, conn: sa.Connection, o: _Org, seed: uuid.UUID) -> None:
        self.conn, self.org, self.user, self.seed = conn, o.org, o.user, seed
        # The database takes a decision only from a person's session.
        conn.execute(
            text(
                "SELECT set_config('app.current_org', :o, true), "
                "set_config('app.current_user', :u, true), "
                "set_config('app.current_actor_kind', 'human_api', true)"
            ),
            {"o": str(o.org), "u": str(o.user)},
        )
        self.state = conn.execute(
            text(
                "SELECT s.id FROM workflow_states s JOIN workflow_defs d ON d.id = s.workflow_id "
                "WHERE d.org_id = :o AND s.is_initial LIMIT 1"
            ),
            {"o": self.org},
        ).scalar_one()

    def add(self, table: str, **values: Any) -> uuid.UUID:
        row = {"id": uuid.uuid4(), "org_id": self.org, **values}
        columns = ", ".join(row)
        self.conn.execute(
            # The table and columns are this file's; the values are bound.
            text(
                f"INSERT INTO {table} ({columns}) VALUES "  # noqa: S608 (literals, above)
                f"({', '.join(':' + c for c in row)})"
            ),
            row,
        )
        return row["id"]

    def unseen(self) -> str:
        return _UNSEEN * next(_TWINS)

    def task(self, title: str = "Port the CLI") -> uuid.UUID:
        row = self.add("tasks", title=title, state_id=self.state, owner_id=self.user)
        return self.filed("task_tags", "task_id", row)

    def project(self) -> uuid.UUID:
        """With its profile, which every project has: an act on one without
        is refused when it is proposed (task 7b159e99)."""
        row = self.add("tags", kind="project", name="Atlas" + self.unseen())
        self.conn.execute(
            text(
                "INSERT INTO project_profile (tag_id, org_id, client_tag_id) "
                "SELECT :r, :o, t.id FROM task_tags x JOIN tags t ON t.id = x.tag_id "
                "WHERE x.task_id = :seed AND t.kind = 'client'"
            ),
            {"r": row, "o": self.org, "seed": self.seed},
        )
        return row

    def machine(self) -> uuid.UUID:
        """One heard now, that offers what the acts here order."""
        services = [
            {
                "key": key,
                "name": key,
                "models": ["alpha", "beta"],
                "modes": ["read_only", "ask", "edit", "never_ask"],
                "capabilities": [],
            }
            for key in ("claude_code", "alpha", "beta")
        ]
        return self.add(
            "agent_machines",
            user_id=self.user,
            token_id=uuid.uuid4(),
            name="workbench",
            projects=["website", "alpha", "beta"],
            seats=2,
            services=json.dumps(services),
            heard_at=dt.datetime.now(dt.UTC),
        )

    def note(self, title: str = "Field notes") -> uuid.UUID:
        return self.filed("note_tags", "note_id", self.add("notes", kind="text", title=title))

    def filed(self, table: str, column: str, row: uuid.UUID) -> uuid.UUID:
        """With the client and the project every task and note carries: those
        of the seed task."""
        self.conn.execute(
            text(
                f"INSERT INTO {table} ({column}, tag_id, org_id) "  # noqa: S608 (literals, above)
                "SELECT :r, tag_id, org_id FROM task_tags WHERE task_id = :seed"
            ),
            {"r": row, "seed": self.seed},
        )
        return row

    def entity(self, name: str) -> uuid.UUID:
        name += self.unseen()
        return self.add("kg_entity", entity_type="person", name=name, normalized_name=name.lower())

    def fact(self) -> uuid.UUID:
        return self.add(
            "kg_edge",
            subject_id=self.entity("Alice"),
            predicate="member_of",
            object_id=self.entity("Globex"),
        )

    def entry(self) -> uuid.UUID:
        at = dt.datetime(2026, 12, 1, 9, tzinfo=dt.UTC)
        return self.add(
            "time_entries",
            task_id=self.task("Bill the client"),
            user_id=self.user,
            started_at=at,
            ended_at=at + dt.timedelta(hours=1),
            source="manual",
        )

    def decision(self) -> uuid.UUID:
        me = self.conn.execute(text("SELECT caller_person_identity(:o)"), {"o": self.org}).scalar()
        row = self.add(
            "person_decisions", kind="wontfix", reason="superseded", decided_by_identity_id=me
        )
        self.conn.execute(
            text(
                "INSERT INTO person_decision_tasks (org_id, decision_id, task_id, work_round) "
                "VALUES (:o, :d, :t, 0)"
            ),
            {"o": self.org, "d": row, "t": self.task("Port the TUI")},
        )
        return row

    def closing_state(self) -> uuid.UUID:
        """A state of the seed's workflow that closes a task citing a
        person's decision, under one name for every twin."""
        workflow = self.conn.execute(
            text("SELECT workflow_id FROM workflow_states WHERE id = :s"), {"s": self.state}
        ).scalar_one()
        return self.add(
            "workflow_states",
            workflow_id=workflow,
            name="dropped" + self.unseen(),
            ord=100 + next(_TWINS),
            is_terminal=True,
            close_evidence="person_decision",
        )

    def method_release(self) -> uuid.UUID:
        return self.add(
            "method_releases",
            person_id=self.user,
            project_id=self.project(),
            declared_version="1.0.0",
            declared_commit="abcdef012345" + "0" * 28,
            manifest=b'{"files":[]}',
            manifest_sha256=uuid.uuid4().hex * 2,
            file_count=0,
            byte_count=0,
        )

    def method_activation(self) -> uuid.UUID:
        self.conn.execute(
            text(
                "UPDATE method_activations SET ended_at = now(), end_reason = 'stopped' "
                "WHERE person_id = :u AND ended_at IS NULL"
            ),
            {"u": self.user},
        )
        aid = self.add(
            "method_activations",
            release_id=self.method_release(),
            person_id=self.user,
        )
        self.conn.execute(
            text(
                "UPDATE method_activations SET ended_at = now(), end_reason = 'stopped' "
                "WHERE id = :id"
            ),
            {"id": aid},
        )
        return aid

    def reference(self) -> uuid.UUID:
        source = self.add(
            "body_reference_source", task_id=self.task("Cites a code"), body_sha256="0" * 64
        )
        return self.add(
            "body_reference",
            source_id=source,
            syntax="at",
            token="1234abcd",
            ordinal=0,
            status="ambiguous",
        )


#: One object of each table, always with the same text, and what of it a
#: person knows it by.
_MAKERS: dict[str, tuple[Callable[[_World], uuid.UUID], tuple[str, ...]]] = {
    "tasks": (lambda w: w.task(), ("Port the CLI",)),
    "workflow_states": (lambda w: w.closing_state(), ("dropped",)),
    "notes": (lambda w: w.note(), ("Field notes",)),
    "workflow_defs": (
        lambda w: w.add("workflow_defs", name="Review" + w.unseen()),
        ("Review",),
    ),
    "tags": (lambda w: w.project(), ("Atlas",)),
    "comments": (
        lambda w: w.add(
            "comments",
            doc_kind="task_description",
            task_id=w.task(),
            kind="suggestion",
            body="why",
            proposed_text="use the short form",
        ),
        ("use the short form",),
    ),
    "time_entries": (lambda w: w.entry(), ("Bill the client", "2026-12-01")),
    "person_decisions": (lambda w: w.decision(), ("superseded", "Port the TUI")),
    "kg_edge": (lambda w: w.fact(), ("Alice", "member_of", "Globex")),
    "link_proposal": (
        lambda w: w.add(
            "link_proposal",
            proposer="similar",
            source_note_id=w.note("Mosses"),
            target_note_id=w.note("Lichens"),
        ),
        ("Mosses", "Lichens"),
    ),
    "task_dependencies": (
        lambda w: w.add(
            "task_dependencies",
            predecessor_id=w.task("Design the schema"),
            successor_id=w.task("Write the importer"),
            type="FS",
        ),
        ("Design the schema", "Write the importer"),
    ),
    "delegated_decision": (
        lambda w: w.add(
            "delegated_decision",
            kind="synthesis",
            target_kind="synthesis",
            target_id=w.note(),
            verdict="approve",
            reason="reads well",
        ),
        ("approve", "reads well"),
    ),
    "body_reference": (lambda w: w.reference(), ("1234abcd", "Cites a code")),
    "agent_sessions": (
        lambda w: w.add(
            "agent_sessions",
            opened_by_user_id=w.user,
            agent="claude_code",
            host_ref=uuid.uuid4().hex,
            title="Fix the build",
            attention="working",
            attention_since=dt.datetime.now(dt.UTC),
            join_key_hash=uuid.uuid4().hex * 2,
            last_seen_at=dt.datetime.now(dt.UTC),
        ),
        ("Fix the build",),
    ),
    "agent_machines": (lambda w: w.machine(), ("workbench",)),
    "method_releases": (lambda w: w.method_release(), ("1.0.0", "abcdef012345")),
    "method_activations": (lambda w: w.method_activation(), ("1.0.0", "abcdef012345")),
    "agent_orders": (
        lambda w: w.add(
            "agent_orders",
            machine_id=w.machine(),
            author_user_id=w.user,
            project="website",
            instruction="Port the footer",
            service="claude_code",
            mode="edit",
            worktree=True,
            state="queued",
            state_since=dt.datetime.now(dt.UTC),
        ),
        ("website", "workbench", "claude_code"),
    ),
}

_STATES = [
    {"name": "queued", "ord": 0, "is_initial": True},
    {"name": "over", "ord": 1, "is_terminal": True},
]
_TRANSITIONS = [["queued", "over"]]

#: The arguments an act requires besides the objects it touches.
_ARGUMENTS: dict[str, dict[str, Any]] = {
    "tasks.set_escalation_threshold": {"failures": 4},
    "tasks.set_escalation_deadlines": {"at_risk_hours": 1, "overdue_hours": 9},
    "tasks.decide": {"kind": "wontfix", "reason": "superseded"},
    "tasks.decide_and_close": {"kind": "wontfix", "reason": "superseded"},
    "garden.review.remove": {"expected_version": 1},
    "garden.references.choose": {"target_kind": "task"},
    "garden.link_proposals.shown": {"surface": "web"},
    "garden.link_proposals.accept": {"kind": "related"},
    "garden.proposals.decide": {
        "kind": "fact",
        "verdict": "accept",
        "expected_version": 1,
        "link_kind": "related",
    },
    "garden.proposals.reopen": {"kind": "fact"},
    "sessions.set_alerts": {"level": "all"},
    "agents.order_write": {
        "project": "website",
        "service": "claude_code",
        "mode": "ask",
        "instruction": "Port the footer",
    },
    "annotations.suggestion.accept": {"expected_version": 1},
    "annotations.suggestion.reject": {"expected_version": 1},
    "time.entry.update": {"expected_version": 1},
    "workflows.create": {"name": "Review", "states": _STATES, "transitions": _TRANSITIONS},
    "workflows.update": {"name": "Review", "states": _STATES, "transitions": _TRANSITIONS},
    "workflows.set_project": {"expected_version": 1},
    "methods.activate": {"manifest_sha256": "a" * 64},
}


def _proposable() -> list[ops.Operation]:
    return [o for o in ops.load_all().values() if o.access is HUMAN_ONLY and o.only != "rest"]


def _cases(op: ops.Operation) -> list[tuple[str, str, dict[str, Any]]]:
    """(field, table, the arguments that pick that table) of every target
    naming an object by an argument of its own."""
    out: list[tuple[str, str, dict[str, Any]]] = []
    outside = any("." not in t.field for t in op.targets)
    for t in op.targets:
        if "." in t.field and outside:
            continue  # an item inside an object already named, see below
        if isinstance(t.table, str):
            out.append((t.field, t.table, {}))
        else:
            out.extend((t.field, table, {str(t.by): k}) for k, table in t.table.items())
    return out


def _required(op: ops.Operation, field: str) -> bool:
    return op.params.model_fields[field.split(".")[0]].is_required()


def _given(op: ops.Operation, values: dict[str, Any]) -> dict[str, Any]:
    """The arguments with an object at each target: an id inside an
    argument's items (``closes.task_id``) goes in its one item."""
    out: dict[str, Any] = {}
    for f, v in values.items():
        outer, dot, key = f.partition(".")
        if dot:
            out.setdefault(outer, [dict(_ITEM.get(op.id, {}))])[0][key] = v
        else:
            out[f] = v
    return out


def test_every_target_of_every_act_has_a_name() -> None:
    tables = {
        table
        for op in _proposable()
        for t in op.targets
        for table in ([t.table] if isinstance(t.table, str) else t.table.values())
    }
    assert "kg_edge" in tables and "tasks" in tables
    assert sorted(tables - set(person_acts._NAMES)) == [], "tables whose objects have no name"
    assert sorted(set(person_acts._NAMES) - tables) == [], "names of tables no act touches"


def test_an_act_on_items_inside_an_object_names_the_object_too() -> None:
    """The targets :func:`_cases` leaves out are inside one it covers."""
    for op in _proposable():
        if any("." in t.field for t in op.targets):
            assert _cases(op), op.id


def _text(pieces: list[dict[str, Any]]) -> str:
    return "".join(p["text"] for p in pieces)


#: Two values of an argument that is not a closed set, by its type.
_PAIRS: dict[type, tuple[Any, Any]] = {
    int: (3, 5),
    str: ("alpha", "beta"),
    Decimal: ("1.5", "2"),
    dt.datetime: ("2026-12-01T09:00:00Z", "2026-12-01T10:00:00Z"),
}

#: The rest of each item of an argument made of items whose ids are the
#: act's objects (``closes.task_id``).
_ITEM: dict[str, dict[str, Any]] = {"tasks.decide_and_close": {"expected_version": 1}}

_CLOSED = str(uuid.uuid4())

#: The same for the arguments made of items.
_ITEMS: dict[str, tuple[Any, Any]] = {
    "closes": (
        [{"task_id": _CLOSED, "expected_version": 1, "state_id": str(uuid.uuid4())}],
        [{"task_id": _CLOSED, "expected_version": 1, "state_id": str(uuid.uuid4())}],
    ),
    "states": (_STATES, [{**_STATES[0], "checks_work": True}, _STATES[1]]),
    "transitions": (_TRANSITIONS, [*_TRANSITIONS, ["over", "queued"]]),
    "manifest_sha256": ("a" * 64, "b" * 64),
}

#: What an argument is told apart under: the kind of a link is of a link
#: accepted, and a swap changes nothing of a link with no direction.
_UNDER: dict[tuple[str, str], dict[str, Any]] = {
    ("garden.link_proposals.accept", "swap"): {"kind": "hypha_of"},
    ("garden.proposals.decide", "link_kind"): {"kind": "link"},
}


def _two_or_more(name: str, annotation: Any) -> tuple[Any, ...]:
    closed = act_words.closed_values(annotation)
    if closed:
        return closed
    if name in _ITEMS:
        return _ITEMS[name]
    kinds = [k for k in _PAIRS if annotation is k or k in typing.get_args(annotation)]
    assert len(kinds) == 1, f"no two values for {name!r}: {annotation}"
    return _PAIRS[kinds[0]]


async def test_every_argument_that_changes_the_act_changes_the_row(_embedder: None) -> None:
    """Silencing a session and lifting the silence were one row, and so were
    accepting and declining a proposal: the row said the act and its object,
    never what the argument made of them. For every argument of every act
    that can be proposed, but the object and the call's own bookkeeping, two
    proposals that differ in it alone differ in the list, in the words the
    page draws and in the question the message carries; those the row leaves
    to the page (``act_words.PAGE_ONLY``, each with its reason) differ there.
    An argument the service ignores (``act_words.IGNORED``) is not said.

    Observed failing on 05cd6c8d."""
    o = await _org()
    seed = await _titled(o, "Seed")
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    with engine.begin() as conn:
        world = _World(conn, o, seed)
        link = str(_MAKERS["link_proposal"][0](world))
        # An edit of a workflow that is not there is not proposed.
        workflow = str(_MAKERS["workflow_defs"][0](world))
        # Nor is an order to a machine that is not there.
        machine = str(world.machine())
    engine.dispose()
    show = ops.get("decisions.show")
    asked: list[tuple[str, str, list[uuid.UUID]]] = []
    for op in _proposable():
        ids = _given(
            op,
            {
                f: {"workflow_defs": workflow, "agent_machines": machine}.get(
                    table, str(uuid.uuid4())
                )
                for f, table, _ in _cases(op)
                if _required(op, f)
            },
        )
        many = {f: [v] for f, v in ids.items() if f.endswith("_ids")}
        base = {**ids, **many, **_ARGUMENTS.get(op.id, {})}
        if op.id == "agents.order_write":
            base["task_id"] = str(seed)  # an order with no instruction needs one
        touched = {t.field for t in op.targets} | {t.by for t in op.targets}
        for name, fi in op.params.model_fields.items():
            if name in touched or name in act_words.BOOKKEEPING:
                continue
            if (op.id, name) in act_words.IGNORED:
                continue
            if (op.id, name) == ("methods.activate", "manifest_sha256"):
                with engine.begin() as conn:
                    w2 = _World(conn, o, seed)
                    r1, r2 = w2.method_release(), w2.method_release()
                    s1 = conn.execute(
                        text("SELECT manifest_sha256 FROM method_releases WHERE id = :r"), {"r": r1}
                    ).scalar_one()
                    s2 = conn.execute(
                        text("SELECT manifest_sha256 FROM method_releases WHERE id = :r"), {"r": r2}
                    ).scalar_one()
                engine.dispose()
                asked.append(
                    (
                        op.id,
                        name,
                        [
                            await _propose(
                                o,
                                op.id,
                                {"release_id": str(r1), "manifest_sha256": s1, "replaces": None},
                            ),
                            await _propose(
                                o,
                                op.id,
                                {"release_id": str(r2), "manifest_sha256": s2, "replaces": None},
                            ),
                        ],
                    )
                )
                continue
            under = dict(_UNDER.get((op.id, name), {}))
            if (op.id, name) in _UNDER or op.id == "garden.link_proposals.accept":
                # The outcome names the two notes, so the proposal exists.
                under["id" if "id" in ids else "proposal_id"] = link
            values = list(_two_or_more(name, fi.annotation))
            # A link accepted with no kind is refused, not proposed.
            if ops.null_means(fi) is not None and (op.id, name) not in _UNDER:
                values.append(None)
            if len(values) == 1:
                continue  # a set of one value: nothing can differ
            asked.append(
                (
                    op.id,
                    name,
                    [await _propose(o, op.id, {**base, **under, name: v}) for v in values],
                )
            )
    assert {("sessions.mute", "muted"), ("garden.proposals.decide", "verdict")} <= {
        (op_id, name) for op_id, name, _ in asked
    }
    alike = []
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ctx = ops.OpCtx(session=s, org_id=o.org, actor_id=o.user)
        for op_id, name, requests in asked:
            seen: list[tuple[str, ...]] = []
            for r in requests:
                row = show.dump(await show(ctx, show.parse({"decision_id": str(r)})))
                act = next(x["act"] for x in row["options"] if x["act"])
                if (op_id, name) in act_words.PAGE_ONLY:
                    field = next((f for f in act["fields"] if f["name"] == name), None)
                    seen.append((field["value"] if field else "",))
                else:
                    seen.append((row["question"], act["summary"] + _text(row["about"])))
            for spelling in zip(*seen, strict=True):
                if len(set(spelling)) != len(spelling):
                    alike.append((op_id, name, spelling))
    assert not alike, alike
    # The list of what the row leaves out names arguments that exist.
    for op_id, name in act_words.PAGE_ONLY:
        assert name in ops.get(op_id).params.model_fields, (op_id, name)


async def test_the_page_says_what_the_silence_will_be(_embedder: None) -> None:
    """ "False lifts it. yes" stood beside Confirm for the act that silences."""
    o = await _org()
    show = ops.get("decisions.show")
    target = str(uuid.uuid4())
    said = {}
    for muted in (True, False):
        r = await _propose(o, "sessions.mute", {"session_id": target, "muted": muted})
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            ctx = ops.OpCtx(session=s, org_id=o.org, actor_id=o.user)
            row = show.dump(await show(ctx, show.parse({"decision_id": str(r)})))
        act = next(x["act"] for x in row["options"] if x["act"])
        field = next(f for f in act["fields"] if f["name"] == "muted")
        said[muted] = (act["summary"], field["label"], field["value"])
    assert said == {
        True: ("Silence a session: it stops alerting you", "Its alerts", "silenced"),
        False: (
            "Lift a session's silence: it can alert you again",
            "Its alerts",
            "no longer silenced",
        ),
    }


async def test_two_targets_give_two_rows_for_every_act(_embedder: None) -> None:
    o = await _org()
    seed = await _titled(o, "Seed")
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    asked: list[tuple[str, uuid.UUID, uuid.UUID, tuple[str, ...]]] = []
    try:
        for op in _proposable():
            for field, table, picks in _cases(op):
                make, known_by = _MAKERS[table]
                with engine.begin() as conn:
                    world = _World(conn, o, seed)
                    # The other objects of the act stay the same in both.
                    fixed = {
                        f: str(_MAKERS[other][0](world))
                        for f, other, _ in _cases(op)
                        if f != field and _required(op, f)
                    }
                    twins = [make(world), make(world)]
                many = "." not in field and "list" in str(op.params.model_fields[field].annotation)
                if op.id == "methods.activate":
                    # _admit_activation checks the real digest and the single open activation.
                    rows_out: list[uuid.UUID] = []
                    for i in twins:
                        rid = i if field == "release_id" else uuid.UUID(fixed["release_id"])
                        with engine.begin() as conn:
                            _World(conn, o, seed)
                            sha = conn.execute(
                                text("SELECT manifest_sha256 FROM method_releases WHERE id = :r"),
                                {"r": rid},
                            ).scalar_one()
                            extra_args: dict[str, Any] = {"manifest_sha256": sha}
                            target_val = i
                            if field == "replaces":
                                conn.execute(
                                    text(
                                        "UPDATE method_activations SET ended_at = now(), "
                                        "end_reason = 'stopped' "
                                        "WHERE person_id = :u AND ended_at IS NULL"
                                    ),
                                    {"u": o.user},
                                )
                                target_val = _World(conn, o, seed).add(
                                    "method_activations",
                                    release_id=_World(conn, o, seed).method_release(),
                                    person_id=o.user,
                                )
                            else:
                                extra_args["replaces"] = None
                        rows_out.append(
                            await _propose(
                                o,
                                op.id,
                                {
                                    **_given(op, {**fixed, field: str(target_val)}),
                                    **extra_args,
                                    **picks,
                                },
                            )
                        )
                    first, second = rows_out
                else:
                    first, second = [
                        await _propose(
                            o,
                            op.id,
                            {
                                **_ARGUMENTS.get(op.id, {}),
                                **_given(op, {**fixed, field: [str(i)] if many else str(i)}),
                                **picks,
                            },
                        )
                        for i in twins
                    ]
                asked.append((f"{op.id}.{field}:{table}", first, second, known_by))
    finally:
        engine.dispose()
    rows: dict[str, dict[str, Any]] = {}
    op = ops.get("decisions.show")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ctx = ops.OpCtx(session=s, org_id=o.org, actor_id=o.user)
        for _, first, second, _ in asked:
            for i in (first, second):
                rows[str(i)] = op.dump(await op(ctx, op.parse({"decision_id": str(i)})))
    alike, unnamed = [], []
    for row in rows.values():
        row["about"] = _text(row["about"])
    for case, first, second, known_by in asked:
        a, b = rows[str(first)], rows[str(second)]
        if a["question"] == b["question"] or a["about"] == b["about"]:
            alike.append((case, a["question"]))
        for said in (a["question"], a["about"]):
            if any(word not in said for word in known_by):
                unnamed.append((case, said))
    assert len(asked) >= len([p for p in _proposable() if p.targets])
    assert not alike, alike
    assert not unnamed, unnamed


async def test_two_new_workflows_are_two_rows(_embedder: None) -> None:
    o = await _org()
    args = _ARGUMENTS["workflows.create"]
    first = await _propose(o, "workflows.create", {**args, "name": "Editorial"})
    second = await _propose(o, "workflows.create", {**args, "name": "Legal"})
    rows = await _listed(o)
    assert "Editorial" in rows[str(first)]["question"]
    assert "Legal" in rows[str(second)]["question"]


async def test_two_long_lists_sharing_their_first_names_differ(_embedder: None) -> None:
    """The row stops at ten names: past them it says which others."""
    o = await _org()
    seed = await _titled(o, "Seed")
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.begin() as conn:
            w = _World(conn, o, seed)
            ids = sorted(str(w.task()) for _ in range(13))
    finally:
        engine.dispose()
    act = {"kind": "wontfix", "reason": "superseded"}
    first = await _propose(o, "tasks.decide", {**act, "task_ids": ids[:12]})
    second = await _propose(o, "tasks.decide", {**act, "task_ids": [*ids[:11], ids[12]]})
    rows = await _listed(o)
    assert rows[str(first)]["question"] != rows[str(second)]["question"]
