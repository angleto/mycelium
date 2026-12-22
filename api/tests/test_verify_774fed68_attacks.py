"""Independent verification of task 774fed68: attacks on the delivery.

Each test is an attack on a claim of the delivery (branch
task-transitions-2.6, 41099b4e + 48e88b94). A green test is a claim that held
under the attack; a red one is a defect.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from test_transition_refusal_payload import (  # type: ignore[import-not-found]
    _closing_workflow,
    _into_verify,
)
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _cli_token,
    _owner,
    _task,
    _to,
)
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import CLIError
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.person_decision import PersonDecision, PersonDecisionTask
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services.auth import signup


async def _count_decisions(c: AsyncClient, h: dict[str, str], *task_ids: str) -> int:
    me = (await c.get("/auth/me", headers=h)).json()["user_id"]
    async with tenant_session(h["X-Workspace-Id"], me) as s:
        return int(
            (
                await s.execute(
                    select(func.count(func.distinct(PersonDecision.id)))
                    .join(PersonDecisionTask, PersonDecisionTask.decision_id == PersonDecision.id)
                    .where(PersonDecisionTask.task_id.in_(task_ids))
                )
            ).scalar_one()
        )


async def _close(c: AsyncClient, h: dict[str, str], tid: str, state_id: str) -> dict[str, Any]:
    version = (await c.get(f"/tasks/{tid}", headers=h)).json()["version"]
    return {"task_id": tid, "expected_version": version, "state_id": state_id}


async def _state_of(c: AsyncClient, h: dict[str, str], tid: str) -> str:
    return str((await c.get(f"/tasks/{tid}", headers=h)).json()["state_id"])


# --- a. authorization of decide_and_close on every surface -----------------


async def test_a_rest_decide_and_close_refused_to_every_agent_credential() -> None:
    """REST: a CLI token and an MCP-scoped agent token are refused, and
    nothing is recorded or moved."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        cli = await _cli_token(c, owner)
        r = await c.post("/agent-tokens", headers=owner, json={"name": "m", "scope": "mcp"})
        assert r.status_code in (200, 201), r.text
        mcp = {
            "Authorization": f"Bearer {r.json()['raw']}",
            "X-Workspace-Id": owner["X-Workspace-Id"],
        }

        for who in (cli, mcp, {**cli, "X-Workspace-Role": "owner"}):
            r = await c.post(
                "/tasks/decisions/close",
                headers=who,
                json={
                    "kind": "wontfix",
                    "closes": [await _close(c, owner, tid, states["wontfix"]["id"])],
                    "reason": "an agent's own decision",
                },
            )
            assert r.status_code in (401, 403), (who, r.status_code, r.text)

        assert await _count_decisions(c, owner, tid) == 0
        assert await _state_of(c, owner, tid) == states["verify"]["id"]


async def test_a_mcp_decide_and_close_is_proposed_never_done() -> None:
    """Over MCP the act is proposed for the person to confirm, like the
    decision alone (docs/adr/0066): nothing is decided and nothing moves.
    When this test was written, on 2.6.4, the tool refused an agent."""
    from mycelium_mcp import tools_person_acts

    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="VERIFY 774",
        )
    assert su.token is not None
    org = str(su.org_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = {
            "Authorization": f"Bearer {su.token}",
            "X-Workspace-Id": org,
            "X-Workspace-Role": "owner",
        }
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        close = await _close(c, owner, tid, states["wontfix"]["id"])
        async with tenant_session(org, str(su.user_id)) as s:
            raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw

        async with as_agent(raw):
            out = await tools_person_acts.TOOLS["task_decide_and_close"](
                token="",
                org_id="",
                kind="wontfix",
                closes=[close],
                reason="an agent's own decision",
            )
        assert out["status"] == "pending", out
        assert await _count_decisions(c, owner, tid) == 0
        assert await _state_of(c, owner, tid) == states["verify"]["id"]


@pytest.fixture
def _runner() -> Iterator[CliRunner]:
    yield CliRunner()


async def test_a_cli_close_into_refused_with_an_agent_token(
    monkeypatch: pytest.MonkeyPatch, _runner: CliRunner
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        cli = await _cli_token(c, owner)
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)
        with pytest.raises(CLIError) as refused:
            await asyncio.to_thread(
                _runner.invoke,
                tasks_cmd.app,
                ["decide", "wontfix", tid, "-m", "mine", "--close-into", "wontfix"],
                catch_exceptions=False,
            )
        assert str(refused.value).startswith("403"), str(refused.value)
        assert await _count_decisions(c, owner, tid) == 0
        assert await _state_of(c, owner, tid) == states["verify"]["id"]


# --- b. atomicity ------------------------------------------------------------


async def test_b_second_close_refused_for_stale_version_rolls_back_all() -> None:
    """A 409 on the 2nd task (re-raised with task_id through a different
    error class than the 400 path the author tested)."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        a, b = await _task(c, owner), await _task(c, owner)
        await _into_verify(c, owner, states, a)
        await _into_verify(c, owner, states, b)
        cb = await _close(c, owner, b, states["wontfix"]["id"])
        cb["expected_version"] -= 1
        r = await c.post(
            "/tasks/decisions/close",
            headers=owner,
            json={
                "kind": "wontfix",
                "closes": [await _close(c, owner, a, states["wontfix"]["id"]), cb],
                "reason": "superseded",
            },
        )
        assert r.status_code == 409, r.text
        assert r.json()["params"]["task_id"] == b
        assert await _count_decisions(c, owner, a, b) == 0
        assert await _state_of(c, owner, a) == states["verify"]["id"]


async def test_b_concurrent_decide_and_close_on_the_same_task_records_one() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        close = await _close(c, owner, tid, states["wontfix"]["id"])
        body = {"kind": "wontfix", "closes": [close], "reason": "race"}
        r1, r2 = await asyncio.gather(
            c.post("/tasks/decisions/close", headers=owner, json=body),
            c.post("/tasks/decisions/close", headers=owner, json=body),
        )
        codes = sorted([r1.status_code, r2.status_code])
        assert codes == [200, 409], (r1.text, r2.text)
        assert await _count_decisions(c, owner, tid) == 1
        assert await _state_of(c, owner, tid) == states["wontfix"]["id"]


# --- c. evidence -------------------------------------------------------------


async def _dup(
    c: AsyncClient, h: dict[str, str], states: dict[str, Any], tid: str, original: str
) -> httpx.Response:
    return await _to(c, h, tid, states["duplicated"]["id"], duplicate_of=original)


async def test_c_duplicate_of_a_closed_wontfix_or_duplicated_original_is_refused() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        dropped = await _task(c, owner)
        dup = await _task(c, owner)
        live = await _task(c, owner)
        x = await _task(c, owner)
        for t in (dropped, dup, x):
            await _into_verify(c, owner, states, t)
        r = await c.post(
            "/tasks/decisions/close",
            headers=owner,
            json={
                "kind": "wontfix",
                "closes": [await _close(c, owner, dropped, states["wontfix"]["id"])],
                "reason": "no",
            },
        )
        assert r.status_code == 200, r.text
        assert (await _dup(c, owner, states, dup, live)).status_code == 200

        for original in (dropped, dup, x):
            r = await _dup(c, owner, states, x, original)
            assert r.status_code == 400, (original, r.text)
            reason = r.json()["params"]["reason"]
            want = "duplicate_of_itself" if original == x else "duplicate_of_closed"
            assert reason == want, r.text
            assert r.json()["params"]["from_state"] == "verify"


async def test_c_duplicate_of_a_deleted_original_is_refused_as_absent() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        gone, tid = await _task(c, owner), await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        v = (await c.get(f"/tasks/{gone}", headers=owner)).json()["version"]
        r = await c.post(f"/tasks/{gone}/delete", headers=owner, json={"expected_version": v})
        assert r.status_code == 200, r.text
        r = await _dup(c, owner, states, tid, gone)
        assert r.status_code == 400, r.text
        assert r.json()["params"]["reason"] == "duplicate_of_not_found"


async def test_c_duplicate_of_another_workspace_task_is_absent_and_leaks_nothing() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        other = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        secret = "SECRET-TITLE-" + uuid.uuid4().hex[:8]
        r = await c.post("/tasks", headers=other, json={"title": secret})
        assert r.status_code in (200, 201), r.text
        foreign = r.json()["id"]
        r = await _dup(c, owner, states, tid, foreign)
        assert r.status_code == 400, r.text
        assert r.json()["params"]["reason"] == "duplicate_of_not_found"
        assert secret not in r.text
        assert await _state_of(c, owner, tid) == states["verify"]["id"]


async def test_c_wontfix_citing_a_revoked_or_previous_round_decision_is_refused() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        r = await c.post(
            "/tasks/decisions",
            headers=owner,
            json={"kind": "wontfix", "task_ids": [tid], "reason": "a"},
        )
        revoked = r.json()["id"]
        r = await c.post("/tasks/decisions/revoke", headers=owner, json={"decision_id": revoked})
        assert r.status_code == 200, r.text
        r = await _to(c, owner, tid, states["wontfix"]["id"], decision_id=revoked)
        assert r.status_code == 400, r.text
        assert r.json()["params"]["reason"] == "decision_revoked"

        # Previous round: close with a live decision, reopen, cite it again.
        r = await c.post(
            "/tasks/decisions",
            headers=owner,
            json={"kind": "wontfix", "task_ids": [tid], "reason": "b"},
        )
        old = r.json()["id"]
        assert (
            await _to(c, owner, tid, states["wontfix"]["id"], decision_id=old)
        ).status_code == 200
        assert (await _to(c, owner, tid, states["todo"]["id"])).status_code == 200
        await _into_verify(c, owner, states, tid)
        r = await _to(c, owner, tid, states["wontfix"]["id"], decision_id=old)
        assert r.status_code == 400, r.text
        assert r.json()["params"]["reason"] == "decision_of_another_round"
        got = (await c.get("/tasks/decisions", headers=owner, params={"task_id": tid})).json()
        assert {d["id"]: d["of_current_round"] for d in got["decisions"]}[old] is False


async def test_c_decision_of_another_workspace_is_absent() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        other = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        otid = await _task(c, other)
        r = await c.post(
            "/tasks/decisions",
            headers=other,
            json={"kind": "wontfix", "task_ids": [otid], "reason": "SECRET-REASON"},
        )
        assert r.status_code == 200, r.text
        r = await _to(c, owner, tid, states["wontfix"]["id"], decision_id=r.json()["id"])
        assert r.status_code == 400, r.text
        assert r.json()["params"]["reason"] == "decision_not_found"
        assert "SECRET-REASON" not in r.text


# --- d. the refusal payload --------------------------------------------------


async def test_d_target_state_of_another_workspace_is_not_named() -> None:
    """A state id of another workspace's workflow as the target: the refusal
    must not carry that state's name."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        other = await _owner(c)
        tid = await _task(c, owner)
        wf = next(w for w in (await c.get("/workflows", headers=other)).json() if w["is_default"])
        ostates = (await c.get(f"/workflows/{wf['id']}/states", headers=other)).json()
        oname = {s["id"]: s["name"] for s in ostates}
        otrans = (await c.get(f"/workflows/{wf['id']}/transitions", headers=other)).json()

        def ren(n: str) -> str:
            return "SECRETSTATE" if n == "in_progress" else n

        r = await c.patch(
            f"/workflows/{wf['id']}",
            headers=other,
            json={
                "name": wf["name"],
                "states": [
                    {
                        **{k: s[k] for k in ("id", "ord", "is_initial", "is_terminal")},
                        "name": ren(s["name"]),
                    }
                    for s in ostates
                ],
                "transitions": [
                    {
                        "from_state": ren(oname[t["from_state_id"]]),
                        "to_state": ren(oname[t["to_state_id"]]),
                    }
                    for t in otrans
                ],
            },
        )
        assert r.status_code == 204, r.text
        foreign = next(
            s
            for s in (await c.get(f"/workflows/{wf['id']}/states", headers=other)).json()
            if s["name"] == "SECRETSTATE"
        )
        r = await _to(c, owner, tid, foreign["id"])
        assert r.status_code in (400, 404), r.text
        assert "SECRETSTATE" not in r.text
        params = r.json().get("params") or {}
        assert params.get("to_state") in (None, foreign["id"])
        # allowed only lists states of the caller's own workflow
        own = {
            s["id"]
            for wf2 in (await c.get("/workflows", headers=owner)).json()
            for s in (await c.get(f"/workflows/{wf2['id']}/states", headers=owner)).json()
        }
        assert set(params.get("allowed_ids", [])) <= own


async def test_d_mcp_and_rest_carry_the_same_refusal_params_for_a_close() -> None:
    """Parity: the same refused move (into duplicated, of itself) names its
    move alike over REST, asked by a person, and over the MCP
    set_task_state. Since 2.6.5 a stdio session takes an agent's token only,
    and an agent moves a task it holds: the caller here is a worker that did
    not author the round and holds the task."""
    from mycelium_mcp import server

    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="VERIFY 774 PARITY",
        )
    assert su.token is not None
    org = str(su.org_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = {
            "Authorization": f"Bearer {su.token}",
            "X-Workspace-Id": org,
            "X-Workspace-Role": "owner",
        }
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        rest = (await _to(c, owner, tid, states["duplicated"]["id"], duplicate_of=tid)).json()
        version = (await c.get(f"/tasks/{tid}", headers=owner)).json()["version"]

    from mycelium_core.errors import DomainError, jsonable_params

    async with tenant_session(org, str(su.user_id)) as s:
        raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw
    try:
        async with as_agent(raw):
            worker = (
                await server.worker_open(
                    token="",
                    org_id="",
                    label="checker",
                    model="claude-opus-5-5",
                    provider="anthropic",
                )
            )["worker_id"]
            held = await server.task_lease_acquire(
                token="", org_id="", task_id=tid, worker_id=worker
            )
            assert "error" not in held, held
            got = await server.set_task_state(
                worker_id=worker,
                token="",
                org_id="",
                task_id=tid,
                expected_version=version,
                state_id=states["duplicated"]["id"],
                duplicate_of=tid,
            )
        err = got["error"]
    except DomainError as exc:
        err = {"code": exc.code.value, "params": jsonable_params(exc.params)}
    assert err["code"] == rest["code"] == "task.close_evidence_invalid", (err, rest)
    for k in ("from_state", "to_state", "allowed", "from_state_id", "to_state_id", "allowed_ids"):
        assert str(err["params"][k]) == str(rest["params"][k]), k


# --- g. short ids in closes over MCP ----------------------------------------


async def test_g_mcp_short_id_in_closes_is_a_clean_refusal_that_moves_nothing() -> None:
    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="VERIFY 774 SHORT",
        )
    assert su.token is not None
    org = str(su.org_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = {
            "Authorization": f"Bearer {su.token}",
            "X-Workspace-Id": org,
            "X-Workspace-Role": "owner",
        }
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        version = (await c.get(f"/tasks/{tid}", headers=owner)).json()["version"]

        from mycelium_mcp import tools_person_acts

        try:
            out: Any = await tools_person_acts.TOOLS["task_decide_and_close"](
                token=su.token,
                org_id=org,
                kind="wontfix",
                closes=[
                    {
                        "task_id": tid[:8],
                        "expected_version": version,
                        "state_id": states["wontfix"]["id"],
                    }
                ],
                reason="short id",
            )
        except Exception as exc:  # a raised refusal is a clean refusal too
            out = {"error": repr(exc)}
        assert "valid UUID" in str(out), out
        assert isinstance(out, dict) and "error" in out, out
        assert await _count_decisions(c, owner, tid) == 0
        assert await _state_of(c, owner, tid) == states["verify"]["id"]


async def test_b_decide_and_close_into_a_state_that_asks_no_decision_records_nothing() -> None:
    """The act names a state that does not cite a decision (done, todo,
    duplicated): the move is refused and the decision it wrote is rolled
    back."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        for name in ("done", "todo", "duplicated"):
            r = await c.post(
                "/tasks/decisions/close",
                headers=owner,
                json={
                    "kind": "wontfix",
                    "closes": [await _close(c, owner, tid, states[name]["id"])],
                    "reason": "wrong state",
                },
            )
            assert r.status_code == 400, (name, r.text)
            assert r.json()["params"]["to_state"] == name
            assert await _count_decisions(c, owner, tid) == 0
            assert await _state_of(c, owner, tid) == states["verify"]["id"]
