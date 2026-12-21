"""Economic data leaves a surface only through the economic grant (docs/adr/0109).

The owner's rule (docs/adr/0100) used to be a check each surface remembered
to call, and two surfaces forgot: the garden health answered every member
with the autonomous LLM spend, and a credit note told a member which state
an invoice was in. A check that has to be remembered is forgotten by the
next endpoint too, so the rule is now carried by the shape of the code:

- an economic value inside an otherwise ordinary answer is typed
  ``Economic[T]``, which accepts only a value built by ``Economic.of(grant,
  value)`` and publishes it only when the grant is there;
- the grant (``EconomicGrant``) is minted only by ``services.economics``,
  for the owner, and a surface cannot build one;
- the services' economic loaders take the grant as a required argument.

These tests hold the parts of that shape a type checker does not: that the
grant cannot be forged, that the type refuses a bare value, and that no
surface reads an economic attribute of a mixed entity (a client's rate, a
task's cost) except through the grant. What reaches a non-owner at run time
is measured by ``api/tests/test_economic_sweep.py``.
"""

from __future__ import annotations

import ast
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from mycelium_core.services import economics
from mycelium_core.services.economics import Economic, EconomicGrant, system_grant

ROOT = Path(__file__).resolve().parents[2]

#: Everything that answers a caller: the REST routers, the MCP server and its
#: tool modules, the CLI, and the transport-neutral operations both bind.
SURFACES = [
    *sorted((ROOT / "api/src/mycelium_api/routers").glob("*.py")),
    ROOT / "api/src/mycelium_api/op_routes.py",
    ROOT / "api/src/mycelium_api/deps.py",
    *sorted((ROOT / "mcp/src/mycelium_mcp").glob("*.py")),
    *sorted((ROOT / "cli/src/mycelium_cli").rglob("*.py")),
    *sorted((ROOT / "core/src/mycelium_core/operations").glob("*.py")),
]

#: The economic attributes of entities that are not themselves economic: a
#: member reads the client, the project, the task, the agent run, the
#: schedule, the check, and not these. An entity that is economic as a whole
#: (an invoice, a budget, a ledger row) is refused by its service before any
#: of it is read, so its attributes are not listed here.
MIXED_ECONOMIC_ATTRS = frozenset(
    {
        "hourly_rate",
        "agent_hourly_rate",
        "payment_iban",
        "monetary_cost",
        "credits_spent",
        "rate_snapshot",
        "credit_budget",
        "credit_rate_per_hour",
        "projected_credit_cost",
        "projected_cost",
        "cost_credits",
        "cost_tokens",
        "budget_credits",
        "budget_tokens",
    }
)

#: The calls that put a value through the grant.
_THROUGH_GRANT = {"of", "reveal_str"}

#: Names a surface gives the caller's own input: reading ``body.hourly_rate``
#: is passing on what the caller wrote, not publishing what the server holds.
_INPUT_NAMES = {"body"}

#: Surfaces over an entity that is economic as a whole, whose service refuses
#: a non-owner before it loads anything (``require_owner`` first, then the
#: lookup), so every attribute they read is already the owner's.
WHOLE_ECONOMIC_SURFACES = frozenset({"api/src/mycelium_api/routers/invoices.py"})


def _through_grant(parents: list[ast.AST]) -> bool:
    for node in reversed(parents):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
            if name in _THROUGH_GRANT:
                return True
    return False


def _bare_reads(source: str, filename: str) -> list[str]:
    """Every load of a mixed economic attribute that no ``Economic.of`` or
    ``reveal_str`` call encloses."""
    out: list[str] = []
    tree = ast.parse(source, filename)

    def walk(node: ast.AST, parents: list[ast.AST]) -> None:
        if (
            isinstance(node, ast.Attribute)
            and node.attr in MIXED_ECONOMIC_ATTRS
            and isinstance(node.ctx, ast.Load)
            and not (isinstance(node.value, ast.Name) and node.value.id in _INPUT_NAMES)
            and not _through_grant(parents)
        ):
            out.append(f"{filename}:{node.lineno}: .{node.attr}")
        for child in ast.iter_child_nodes(node):
            walk(child, [*parents, node])

    walk(tree, [])
    return out


def test_the_scan_sees_a_bare_read_and_passes_a_granted_one() -> None:
    """An empty result means something only if the scan can tell the two apart."""
    assert _bare_reads("out = ClientOut(hourly_rate=prof.hourly_rate)\n", "probe") == [
        "probe:1: .hourly_rate"
    ]
    assert _bare_reads("out = ClientOut(hourly_rate=Economic.of(g, p.hourly_rate))\n", "p") == []
    assert _bare_reads("d = {'r': economics.reveal_str(g, p.hourly_rate)}\n", "p") == []
    assert _bare_reads("svc.update(hourly_rate=body.hourly_rate)\n", "p") == []
    assert all(p.exists() for p in SURFACES)
    assert all((ROOT / f).exists() for f in WHOLE_ECONOMIC_SURFACES)


def test_no_surface_reads_a_mixed_economic_attribute_bare() -> None:
    offenders = [
        hit
        for path in SURFACES
        if str(path.relative_to(ROOT)) not in WHOLE_ECONOMIC_SURFACES
        for hit in _bare_reads(path.read_text(), str(path.relative_to(ROOT)))
    ]
    assert offenders == []


def test_no_surface_mints_or_borrows_a_grant() -> None:
    """``system_grant`` is for server composition (the metering pre-check,
    the payment pipeline, the autonomous budget gate), and ``_MINT`` is the
    module's key: a surface holding either answers as the owner whoever
    called."""
    offenders = []
    for path in SURFACES:
        text = path.read_text()
        for needle in ("system_grant", "_MINT", "EconomicGrant("):
            if needle in text:
                offenders.append(f"{path.relative_to(ROOT)}: {needle}")
    assert offenders == []


def test_a_grant_cannot_be_built_outside_the_rule() -> None:
    with pytest.raises(TypeError):
        EconomicGrant(key=object(), org_id=uuid.uuid4(), basis="forged")


def test_a_grant_covers_only_its_own_workspace() -> None:
    grant = system_grant(uuid.uuid4(), purpose="test")
    with pytest.raises(Exception, match=r"owner"):
        grant.covers(uuid.uuid4())


class _Answer(BaseModel):
    rate: Economic[Decimal]


def test_an_economic_field_refuses_a_bare_value() -> None:
    """A surface that forgets the grant and passes the value itself fails
    on its first call instead of publishing it."""
    with pytest.raises(ValidationError):
        _Answer(rate=Decimal("80"))  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        _Answer.model_validate({"rate": "80"})


def test_an_economic_field_shows_its_value_only_with_the_grant() -> None:
    org = uuid.uuid4()
    shown = _Answer(rate=Economic.of(system_grant(org, purpose="test"), Decimal("80")))
    withheld = _Answer(rate=Economic.of(None, Decimal("80")))
    assert shown.model_dump(mode="json") == {"rate": "80"}
    assert withheld.model_dump(mode="json") == {"rate": None}
    assert "80" not in withheld.model_dump_json()
    assert "80" not in repr(withheld)


def test_the_schema_marks_the_field_and_admits_null() -> None:
    prop = _Answer.model_json_schema(mode="serialization")["properties"]["rate"]
    assert prop.get("x-economic") is True
    assert {"type": "null"} in prop.get("anyOf", [])


def test_reveal_str_withholds_without_the_grant() -> None:
    assert economics.reveal_str(None, Decimal("80")) is None
    assert economics.reveal_str(system_grant(uuid.uuid4(), purpose="t"), Decimal("80")) == "80"


def test_a_revision_snapshot_withholds_the_task_cost_without_the_grant() -> None:
    from mycelium_core.services import entity_revisions

    snap = {"title": "t", "monetary_cost": "80.00"}
    assert entity_revisions.visible_snapshot(snap, None) == {"title": "t", "monetary_cost": None}
    owner = system_grant(uuid.uuid4(), purpose="test")
    assert entity_revisions.visible_snapshot(snap, owner) == snap


def test_a_budget_escalation_withholds_tokens_and_credits_without_the_grant() -> None:
    from mycelium_core.services import escalations

    detail = {
        "over": {
            "credits": {"spent": "12.5", "budget": "10"},
            "tokens": {"spent": 900, "budget": 800},
            "seconds": {"spent": 70, "budget": 60},
        }
    }
    seen = escalations.visible_detail(detail, None)
    assert seen["over"] == {"credits": None, "tokens": None, "seconds": detail["over"]["seconds"]}
    assert escalations.visible_detail(detail, system_grant(uuid.uuid4(), purpose="t")) == detail
