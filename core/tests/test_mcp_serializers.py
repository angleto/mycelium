"""Unit tests for MCP serializer shaping (no DB).

Exercises the ``_compact`` null-dropping convention on the read
serializers (``_task_full`` / ``_client`` / ``_project``) with rows of the
real models, never saved: an unset nullable column is dropped, but a real
falsy value (``False`` / ``0`` / ``""`` / ``[]``) is kept.

The rows were hand-written namespaces until task 41a8d1f3, each with the
columns its serializer read on the day it was written. Three times a serializer
read one more and these tests failed for a column every row in the database
has: the economic columns, ``check_round`` and, on 642f704c, ``updated_at``
(``'types.SimpleNamespace' object has no attribute 'updated_at'``, 5 of 10).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from sqlalchemy import inspect as mapping_of

from mycelium_core.models.base import Base
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.models.index_scope import IndexScope
from mycelium_core.models.note import Note, NoteKind, NoteStatus
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Necessity, Task
from mycelium_mcp.server import _client, _compact, _note, _project, _task, _task_full

#: What a column that takes no null holds when a test says nothing of it.
_FILLED: dict[type, Any] = {
    dt.datetime: dt.datetime(2026, 7, 1, tzinfo=dt.UTC),
    bool: False,
    int: 0,
    str: "",
    list: [],
}


def _row[M: Base](model: type[M], **given: Any) -> M:
    """A row of ``model`` with every column it has in the database: those not
    given are null where the column may be, and a plain value of its type where
    it may not. A name that is no column is refused by the model."""
    row = model(**given)
    for column in mapping_of(model).column_attrs:
        (stored, *_) = column.columns
        if column.key not in given and not stored.nullable:
            kind = stored.type.python_type
            setattr(row, column.key, _FILLED.get(kind))
    return row


@pytest.mark.parametrize("model", [Task, Note, Tag, ClientProfile, ProjectProfile])
def test_a_row_lacks_no_column_of_its_model(model: type[Base]) -> None:
    """The columns are read from the model, so one added to it tomorrow is on
    these rows too, and a time can be read as a time."""
    row = _row(model)
    for column in mapping_of(model).column_attrs:
        value = getattr(row, column.key)
        if column.columns[0].type.python_type is dt.datetime and value is not None:
            assert value.isoformat()
    with pytest.raises(TypeError):
        _row(model, no_such_column=1)


def test_compact_drops_only_none() -> None:
    src = {
        "a": None,
        "keep_false": False,
        "keep_zero": 0,
        "keep_empty": "",
        "keep_list": [],
        "x": "v",
    }
    assert _compact(src) == {
        "keep_false": False,
        "keep_zero": 0,
        "keep_empty": "",
        "keep_list": [],
        "x": "v",
    }


def _mock_task(**over: Any) -> Any:
    base = dict(
        id="22222222-2222-2222-2222-222222222222",
        title="A task",
        description=None,
        state_id="33333333-3333-3333-3333-333333333333",
        priority=2,
        importance=4,
        urgency=3,
        start_date=None,
        due_date=None,
        billable=True,
        parent_task_id=None,
        estimate_effort_h=None,
        required_capabilities=[],
        monetary_cost=None,
        location=None,
        necessity=Necessity.should,
        index_scope=IndexScope.org,
        budget_id=None,
        is_archived=False,
        offered=False,
        assignee_id=None,
        owner_id=None,
        verifier_id=None,
        deleted_at=None,
        version=1,
        check_round=0,
        updated_at=dt.datetime(2026, 7, 3, 9, 30, tzinfo=dt.UTC),
    )
    base.update(over)
    return _row(Task, **base)


def test_task_full_drops_unset_nullables_keeps_falsy() -> None:
    out = _task_full(_mock_task(), [], grant=None)
    # Unset nullable columns are absent, not null.
    for k in (
        "description",
        "start_date",
        "due_date",
        "parent_task_id",
        "estimate_effort_h",
        "monetary_cost",
        "location",
        "budget_id",
        "assignee_id",
        "owner_id",
        "deleted_at",
    ):
        assert k not in out, f"{k} should be dropped when None"
    # Real falsy values survive.
    assert out["billable"] is True
    assert out["is_archived"] is False
    assert out["offered"] is False
    # The round an executor's step keys name: 0 is a round, not an absence.
    assert out["check_round"] == 0
    assert out["required_capabilities"] == []
    assert out["tags"] == []
    # Identity / required scalars always present.
    assert out["id"] and out["title"] and out["state_id"]
    assert out["priority"] == 2 and out["version"] == 1
    assert out["updated_at"] == "2026-07-03T09:30:00+00:00"
    # The full shape is the read-back an agent confirms a write against,
    # so it states the index scope even at its default.
    assert out["index_scope"] == "org"


def test_task_full_keeps_set_values() -> None:
    out = _task_full(
        _mock_task(
            description="real",
            location="Rome",
            due_date=None,
            assignee_id="44444444-4444-4444-4444-444444444444",
            owner_id="55555555-5555-5555-5555-555555555555",
        ),
        [],
        grant=None,
    )
    assert out["description"] == "real"
    assert out["location"] == "Rome"
    assert "due_date" not in out  # still dropped, it stayed None
    # Assignment/accountability ids are surfaced for read-back (901f0f9f).
    assert out["assignee_id"] == "44444444-4444-4444-4444-444444444444"
    assert out["owner_id"] == "55555555-5555-5555-5555-555555555555"


def test_task_lean_enriched_drops_unset_keeps_axes() -> None:
    # Enriched lean row (eb874772): the always-present planning axes stay,
    # the sparse fields are dropped when unset so they cost zero tokens.
    out = _task(_mock_task(), [])
    assert out["importance"] == 4
    assert out["urgency"] == 3
    assert out["necessity"] == "should"
    assert out["priority"] == 2 and out["version"] == 1
    assert out["id"] and out["title"] and out["state_id"]
    assert out["collaborators_count"] == 0  # real 0, kept
    assert out["tags"] == []  # empty list, kept
    for k in ("start_date", "due_date", "parent_task_id", "assignee_id", "owner_id"):
        assert k not in out, f"{k} should be dropped when None"
    assert "index_scope" not in out, "the default costs no tokens on the lean row"
    # Served to a list that asks for them, on no row otherwise (task 41a8d1f3).
    assert not {"required_capabilities", "offered", "updated_at"} & set(out)


def test_task_lean_enriched_surfaces_set_fields() -> None:
    out = _task(
        _mock_task(
            start_date=dt.date(2026, 7, 1),
            due_date=dt.datetime(2026, 7, 5, tzinfo=dt.UTC),
            parent_task_id="66666666-6666-6666-6666-666666666666",
            assignee_id="44444444-4444-4444-4444-444444444444",
        ),
        [],
        collaborators_count=2,
    )
    assert out["start_date"] == "2026-07-01"
    assert out["due_date"] == "2026-07-05T00:00:00+00:00"
    assert out["parent_task_id"] == "66666666-6666-6666-6666-666666666666"
    assert out["collaborators_count"] == 2
    # ...but NOT the assignment uuids, set or unset. They were two unreadable
    # ids on every row of every page and, measured over 32 recorded sessions,
    # were never passed back to anything. The row carries the HANDLE instead,
    # which the calling tool resolves in batch; this serializer is given it.
    assert "assignee_id" not in out
    assert "owner_id" not in out
    assert _task(_mock_task(), [], assignee_handle="angelo")["assignee_handle"] == "angelo"


def test_index_scope_costs_a_key_only_when_it_is_not_the_default() -> None:
    # The column is NOT NULL and 'org' on nearly every row, so the lean
    # row (one per list result) pays for the exception only; absence
    # there means 'org'. The full shape states it either way.
    lean_default = _task(_mock_task(), [])
    lean_scoped_out = _task(_mock_task(index_scope=IndexScope.none), [])
    assert "index_scope" not in lean_default
    assert lean_scoped_out["index_scope"] == "none"
    assert _task_full(_mock_task(), [], grant=None)["index_scope"] == "org"
    assert (
        _task_full(_mock_task(index_scope=IndexScope.none), [], grant=None)["index_scope"] == "none"
    )


def _mock_note(**over: Any) -> Any:
    base = dict(
        id="77777777-7777-7777-7777-777777777777",
        kind=NoteKind.text,
        status=NoteStatus.ready,
        title="A note",
        version=1,
        maturity="seed",
        is_archived=False,
        index_scope=IndexScope.org,
        created_at=dt.datetime(2026, 7, 1, tzinfo=dt.UTC),
        updated_at=dt.datetime(2026, 7, 2, tzinfo=dt.UTC),
        review_state=None,
        summary=None,
        deleted_at=None,
        protected=False,
    )
    base.update(over)
    return _row(Note, **base)


def test_a_protected_note_says_so_and_an_ordinary_one_costs_nothing() -> None:
    """The flag is the one thing that decides whether an assistant's write
    will be refused (task d60bb089), so a caller must be able to read it
    instead of discovering it by taking the refusal. Emitted only when
    TRUE, like the other _compact fields: an ordinary note pays nothing
    for a flag that is false on almost every row."""
    assert "protected" not in _note(_mock_note(), [])
    assert _note(_mock_note(protected=True), [])["protected"] is True


def test_note_states_its_index_scope_at_either_value() -> None:
    # Unlike the lean task row, one serializer answers both ``list_notes``
    # and ``get_note``, so the field is stated rather than elided: a caller
    # that just flipped the scope has no other way to read the flip back.
    assert _note(_mock_note(), [], include_transcript=False)["index_scope"] == "org"
    out = _note(_mock_note(index_scope=IndexScope.none), [], include_transcript=False)
    assert out["index_scope"] == "none"


def test_client_drops_unset_card_fields_keeps_falsy() -> None:
    tag = _row(
        Tag,
        kind=TagKind.client,
        id="11111111-1111-1111-1111-111111111111",
        name="ACME",
        status="active",
        version=1,
    )
    prof = _row(
        ClientProfile,
        legal_name="ACME S.p.A.",
        country_code="IT",
        vat_number="12345678901",
        tax_code=None,
        address=None,
        postal_code=None,
        city=None,
        province=None,
        country=None,
        sdi_code=None,
        pec=None,
        description=None,
        default_billable=False,  # a real value, must survive
        hourly_rate=None,
        agent_hourly_rate=None,
        currency="EUR",
    )
    out = _client(tag, prof, grant=None)
    for k in (
        "tax_code",
        "address",
        "pec",
        "description",
        "hourly_rate",
        "agent_hourly_rate",
        "country",
    ):
        assert k not in out, f"{k} should be dropped when None"
    assert out["legal_name"] == "ACME S.p.A."
    assert out["currency"] == "EUR"
    assert out["default_billable"] is False  # falsy but real → kept


def test_project_drops_unset_fields() -> None:
    tag = _row(
        Tag,
        kind=TagKind.project,
        id="11111111-1111-1111-1111-111111111111",
        name="Website",
        status="active",
        version=1,
        color=None,
    )
    prof = _row(
        ProjectProfile,
        client_tag_id=None,
        budget=None,
        description=None,
        workflow_id=None,
    )
    out = _project(tag, prof, grant=None)
    for k in ("client_tag_id", "budget", "description", "workflow_id", "color"):
        assert k not in out, f"{k} should be dropped when None"
    assert out["id"] and out["name"] == "Website" and out["version"] == 1
