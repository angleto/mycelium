"""The tool that closes a task shows the shape of the report a close is judged
on, read from the core's own model (task c1284cd8).

Seen failing on 21a98664: ``report`` was an open object, and of its nine parts
the description named four; a checker met the other five one refusal at a time.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest
from pydantic import BaseModel

from mycelium_core.services.decision_requests import OptionIn, RequestIn
from mycelium_core.services.verifications import (
    AcceptanceCommand,
    AssertionResult,
    Attack,
    CheckReport,
    CriterionJudgment,
    PossessionCost,
)
from mycelium_mcp.gateway import describe_tools
from mycelium_mcp.server import mcp

TOOL = "set_task_state"


async def _described(minimal: bool) -> dict[str, Any]:
    ((tool),) = await describe_tools([TOOL], minimal=minimal)
    return dict(tool["inputSchema"])


async def _listed() -> dict[str, Any]:
    (tool,) = [t for t in await mcp.list_tools() if t.name == TOOL]
    return dict(tool.inputSchema)


def _shown(schema: dict[str, Any], parameter: str) -> dict[str, Any]:
    """The object a parameter takes, through the reference and the null branch
    either form of the schema puts around it."""
    node = schema["properties"][parameter]
    for branch in [node, *node.get("anyOf", ())]:
        if "$ref" in branch:
            return dict(schema["$defs"][branch["$ref"].rsplit("/", 1)[1]])
    return dict(node)


def _said(model: type[BaseModel]) -> dict[str, str | None]:
    return {name: field.description for name, field in model.model_fields.items()}


@pytest.mark.parametrize("form", ["minimal", "verbatim", "tools/list"])
async def test_every_part_of_the_report_is_shown_as_the_core_describes_it(form: str) -> None:
    schema = await (_listed() if form == "tools/list" else _described(form == "minimal"))
    for parameter, model in (("report", CheckReport), ("cost", PossessionCost)):
        shown = _shown(schema, parameter)["properties"]
        assert {k: v.get("description") for k, v in shown.items()} == _said(model)
    # Nine today. The words are the model's, so what is held here is that a
    # part that stops being served, or served with no description, is seen.
    assert len(_said(CheckReport)) == 9 and None not in _said(CheckReport).values()
    # And what each entry of its lists is made of.
    for part in (
        AcceptanceCommand,
        AssertionResult,
        Attack,
        CriterionJudgment,
        RequestIn,
        OptionIn,
    ):
        shown = schema["$defs"][part.__name__]["properties"]
        assert {k: v.get("description") for k, v in shown.items()} == _said(part), part


async def test_the_description_lists_no_part_of_the_report() -> None:
    """The list has one site. The description keeps the procedure: who closes,
    from where, what a send-back carries."""
    ((tool),) = await describe_tools([TOOL])
    description = tool["description"]
    parts = {*CheckReport.model_fields, *AcceptanceCommand.model_fields} - {"cause", "command"}
    assert "checked_count" in parts and "base_tests" in parts
    assert [p for p in parts if f"``{p}``" in description or f"{p}:" in description] == []
    for kept in ("CHECKER", "task_handoff_write", "``report``", "cause", "task_contract_get"):
        assert kept in description, kept


def test_the_models_are_the_ones_rest_takes() -> None:
    """One definition, so a report REST takes is one MCP takes. A part neither
    knows is dropped by both, as before this task."""
    from mycelium_api.schemas import TaskStateIn

    fn = inspect.signature(mcp._tool_manager.get_tool(TOOL).fn)  # type: ignore[union-attr]
    for name in ("report", "cost"):
        assert fn.parameters[name].annotation == TaskStateIn.model_fields[name].annotation
    assert CheckReport.model_validate(json.loads('{"base_test": []}')) == CheckReport()
