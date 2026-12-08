"""Adversarial checks of task 675955a7 (closed argument keys on every MCP level).

Written by a verifier that did not write the change. Each test states what it
attacks. The ones marked ``xfail(strict=True)`` are defects found: they fail
today and turn the suite red the day they are fixed, so the marker has to be
removed with the fix.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from mycelium_core.db import admin_session
from mycelium_core.errors import DomainError
from mycelium_core.security import create_access_token
from mycelium_core.services import verifications as verifications_svc
from mycelium_core.services.auth import signup
from mycelium_mcp.gateway import execute_tool, gateway
from mycelium_mcp.server import _PRINCIPAL


async def _principal() -> tuple[uuid.UUID, uuid.UUID, None]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ArgShapeVerify",
        )
    return r.user_id, r.org_id, None


def _envelope(exc: BaseException) -> dict[str, Any]:
    body = json.loads(str(exc))
    assert body["error"]["code"] == "invalid_arguments", body
    return dict(body["error"])


# --- a. the original repro, plus the org total it used to return --------------


async def test_repro_outer_filter_is_refused_and_nothing_runs() -> None:
    tok = _PRINCIPAL.set(await _principal())
    try:
        for i in range(3):
            made = await execute_tool(name="create_task", arguments={"title": f"t{i}"})
            assert "id" in made, made
        total = await execute_tool(name="count_tasks", arguments={})
        assert total["total"] == 3
        with pytest.raises(ToolError) as caught:
            await gateway.call_tool("execute_tool", {"name": "count_tasks", "q": "zz-none"})
        # a null value one level up is still refused, not treated as absent
        with pytest.raises(ToolError):
            await gateway.call_tool("execute_tool", {"name": "count_tasks", "q": None})
    finally:
        _PRINCIPAL.reset(tok)
    assert _envelope(caught.value)["unknown"] == ["q"]


# --- b. keys colliding with execute_tool's own parameters ---------------------


async def test_meta_parameter_names_inside_arguments_are_refused() -> None:
    for inner in ({"name": "count_tasks"}, {"arguments": {"q": "x"}}):
        res = await execute_tool(name="count_tasks", arguments=inner)
        assert res["error"]["code"] == "invalid_arguments", res
        assert res["error"]["unknown"] == list(inner)


async def test_a_case_slip_on_arguments_itself_is_refused_and_pointed_at() -> None:
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", {"name": "count_tasks", "Arguments": {"q": "x"}})
    err = _envelope(caught.value)
    assert err["unknown"] == ["Arguments"]
    assert err["example"] == "execute_tool(name='count_tasks', arguments={'q': 'x'})"


async def test_arguments_that_is_not_an_object_is_an_error_not_a_drop() -> None:
    with pytest.raises(ToolError):
        await gateway.call_tool("execute_tool", {"name": "count_tasks", "arguments": "q=x"})


async def test_a_tool_whose_own_parameter_is_called_name_still_passes() -> None:
    tok = _PRINCIPAL.set(await _principal())
    try:
        out = await gateway.call_tool(
            "execute_tool",
            {"name": "create_tag", "arguments": {"kind": "generic", "name": "verify-675"}},
        )
    finally:
        _PRINCIPAL.reset(tok)
    body = json.loads(out[0].text)  # type: ignore[index, union-attr]
    assert "error" not in body, body


# --- d. the credential tolerance cannot be reached with a principal bound -----


async def test_org_id_inside_arguments_is_refused_with_a_principal_bound() -> None:
    mine = await _principal()
    other = await _principal()
    tok = _PRINCIPAL.set(mine)
    try:
        res = await execute_tool(name="count_tasks", arguments={"org_id": str(other[1])})
    finally:
        _PRINCIPAL.reset(tok)
    assert res["error"]["unknown"] == ["org_id"], res


# --- e. what the refusal echoes ------------------------------------------------


async def test_a_long_value_is_not_echoed_in_the_example() -> None:
    big = "x" * 200_000
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", {"name": "count_tasks", "q": big})
    assert big not in str(caught.value)
    assert len(str(caught.value)) < 2_000


@pytest.mark.xfail(
    strict=True,
    reason="defect 1: a credential written beside name is moved into 'arguments' in "
    "the example, which is then refused again (with a principal bound) and echoes "
    "the credential's value",
)
async def test_the_example_for_a_credential_beside_name_is_a_call_that_works() -> None:
    secret = "mycelium_at_" + "s3cr3t" * 4
    tok = _PRINCIPAL.set(await _principal())
    try:
        with pytest.raises(ToolError) as caught:
            await gateway.call_tool("execute_tool", {"name": "count_tasks", "token": secret})
        err = _envelope(caught.value)
        # Replay what the example says.
        res = await execute_tool(name="count_tasks", arguments={"token": secret})
    finally:
        _PRINCIPAL.reset(tok)
    assert secret not in err["example"], err["example"]
    assert "error" not in res, res


# --- c. nested objects: the same defect one level down (declared out of scope) --


@pytest.mark.xfail(
    strict=True, reason="defect 2: an unknown key inside set_task_state's cost is dropped"
)
def test_an_unknown_key_inside_cost_is_refused() -> None:
    parsed = verifications_svc.parse(verifications_svc.PossessionCost, {"token": 1200})
    # Observed today: PossessionCost(tokens=None, credits=None), the 1200 is gone.
    assert parsed is None


@pytest.mark.xfail(
    strict=True, reason="defect 2: an unknown key inside set_task_state's report is dropped"
)
def test_an_unknown_key_inside_report_is_refused() -> None:
    with pytest.raises(DomainError):
        verifications_svc.parse(
            verifications_svc.CheckReport,
            {"sha": "abcdef1", "command": [{"command": "pytest", "exit_code": 0}]},
        )


async def _person_args() -> dict[str, str]:
    """The in-process person path (no principal, credential in arguments), the
    one the evaluation harness uses for a person: create_workflow is a
    person-only tool, refused to an assistant credential."""
    user_id, org_id, _ = await _principal()
    return {
        "token": create_access_token(user_id=str(user_id), extra={"org_id": str(org_id)}),
        "org_id": str(org_id),
    }


@pytest.mark.xfail(
    strict=True, reason="defect 2: an unknown key inside a create_workflow state is dropped"
)
async def test_an_unknown_key_inside_a_workflow_state_is_refused() -> None:
    res = await execute_tool(
        name="create_workflow",
        arguments={
            **await _person_args(),
            "name": "wf-verify-" + uuid.uuid4().hex[:6],
            "states": [
                {"name": "open", "is_initial": True},
                {"name": "done", "is_terminal": True},
                # meant: a terminal state that does NOT claim the work done
                {"name": "wontfix", "is_terminal": True, "closesWork": False},
            ],
            "transitions": [["open", "done"], ["open", "wontfix"]],
        },
    )
    # Observed today: created; 'closesWork' is dropped, so closes_work follows
    # is_terminal and 'wontfix' claims the work done, the opposite of what
    # was written. (A drop that leaves no terminal state is caught, indirectly,
    # by workflow.dead_end; a drop like this one is not.)
    assert isinstance(res, dict) and "error" in res, res


@pytest.mark.xfail(
    strict=True, reason="defect 2: an unknown key inside create_task's recurrence is kept unread"
)
async def test_an_unknown_key_inside_a_recurrence_is_refused() -> None:
    tok = _PRINCIPAL.set(await _principal())
    try:
        res = await execute_tool(
            name="create_task",
            arguments={
                "title": "weekly",
                "start_at": "2027-01-04T09:00:00+00:00",
                "duration_minutes": 30,
                "recurrence": {"kind": "weekly", "until_date": "2027-02-01"},
            },
        )
    finally:
        _PRINCIPAL.reset(tok)
    # Observed today: created; 'until_date' is never read, so the chain never ends.
    assert isinstance(res, dict) and "error" in res, res
