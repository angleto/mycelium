"""A person's reserved act runs only once their passkey signed for that act
(task 6568cd4d round 4, docs/adr/0112, migration 0087).

The threat: a model running as the person's user of the operating system
reads a session from a disk (the terminal's, the web app's) and sends it.
Each test states the claim it attacks. Signatures come from
``tests_helpers.SoftwareAuthenticator``, so the server's WebAuthn checks run
on real assertions.
"""

from __future__ import annotations

import ast
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient, Response
from tests_helpers import SoftwareAuthenticator, register_passkey, stepped_up

from mycelium_api import route_scopes
from mycelium_api.main import app
from mycelium_core.embedder import set_embedder_override
from mycelium_core.services import step_up as step_up_svc

_PASSWORD = "pw-strong-123"


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


class _P:
    def __init__(self, c: AsyncClient, su: dict[str, Any], email: str) -> None:
        self.c = c
        self.token: str = su["token"]
        self.org: str = su["workspace_id"]
        self.user_id: str = su["user_id"]
        self.email = email
        self.key: SoftwareAuthenticator | None = None

    def h(self, token: str | None = None) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token or self.token}",
            "X-Workspace-Id": self.org,
            "X-Workspace-Role": "owner",
        }

    async def terminal(self) -> str:
        """What ``mycelium auth unlock`` keeps in ~/.config/mycelium/terminal:
        the session a model on the same machine reads."""
        r = await self.c.post(
            "/auth/login", json={"email": self.email, "password": _PASSWORD, "terminal": True}
        )
        assert r.status_code == 200, r.text
        return str(r.json()["token"])

    async def task(self) -> str:
        r = await self.c.post("/tasks", headers=self.h(), json={"title": "budgeted"})
        assert r.status_code == 200, r.text
        return str(r.json()["id"])

    async def budget(self, task_id: str) -> Any:
        """Read from the row: no route returns the budget to the person
        as a plain field, and a read that cannot see it would make every
        "the act did not run" assertion pass."""
        from sqlalchemy import text

        from mycelium_core.db import tenant_session

        async with tenant_session(self.org, self.user_id) as s:
            return (
                await s.execute(
                    text("SELECT budget_tokens FROM tasks WHERE id = :i"), {"i": task_id}
                )
            ).scalar_one()


async def _signup(c: AsyncClient, *, passkey: bool = True) -> _P:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": _PASSWORD, "workspace_name": "STEP-UP"},
    )
    assert r.status_code == 200, r.text
    p = _P(c, r.json(), email)
    if passkey:
        p.key = await register_passkey(c, p.h(), _PASSWORD)
    return p


def _held(r: Response) -> dict[str, Any]:
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["code"] == "step_up.required", body
    return dict(body["params"])


# ----- the acceptance: the terminal's session alone does no reserved act ----


async def test_a_model_reading_the_terminal_does_not_set_a_budget() -> None:
    """Claim: a session read from the terminal's file does not do a reserved
    act on its own. Attack: POST /tasks/budget with it, as the third
    verification did (it answered 200 then)."""
    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        stolen = await p.terminal()
        r = await c.post(
            "/tasks/budget", headers=p.h(stolen), json={"task_id": task_id, "tokens": 999}
        )
        held = _held(r)
        assert held["approve_url"].endswith(f"/step-up/{held['step_up_id']}")
        assert held["options"]["userVerification"] == "required"
        assert await p.budget(task_id) != 999


async def test_the_person_approves_and_the_same_request_runs_once() -> None:
    """Claim: the approved act runs once, and only that act. Attack: run it
    a second time with the same id; send another body with it."""
    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        body = {"task_id": task_id, "tokens": 777}
        r = await stepped_up(c, p.h(), p.key, "POST", "/tasks/budget", json=body)
        assert r.status_code == 200, r.text
        assert await p.budget(task_id) == 777

        held = _held(await c.post("/tasks/budget", headers=p.h(), json=body))
        sid = held["step_up_id"]
        assert p.key is not None
        ok = await c.post(
            f"/step-up/{sid}/approve",
            headers=p.h(),
            json={"assertion": p.key.get(held["options"])},
        )
        assert ok.status_code == 204, ok.text
        # Another body under the approval of this one: not this act.
        other = {"task_id": task_id, "tokens": 1}
        r = await c.post("/tasks/budget", headers={**p.h(), step_up_svc.HEADER: sid}, json=other)
        _held(r)
        assert await p.budget(task_id) == 777
        # Another workspace header under it: not this act either.
        moved = {**p.h(), "X-Workspace-Role": "member", step_up_svc.HEADER: sid}
        _held(await c.post("/tasks/budget", headers=moved, json=body))
        # The act itself: runs, once.
        again = {**p.h(), step_up_svc.HEADER: sid}
        r = await c.post("/tasks/budget", headers=again, json=body)
        assert r.status_code == 200, r.text
        _held(await c.post("/tasks/budget", headers=again, json=body))


async def test_another_persons_approval_does_nothing() -> None:
    """Claim: an approval is the person's, not only the act's. Attack: Bob,
    an owner of Alice's workspace, sends the very act Alice sends (same
    workspace, same role, same body, so the same digest) and approves his
    own; Alice's session presents Bob's approved id. Only who holds the
    row tells the two apart."""
    from mycelium_core.db import tenant_session
    from mycelium_core.models.membership import Membership, Role

    async with _client() as c:
        alice = await _signup(c)
        bob = await _signup(c)
        async with tenant_session(alice.org, alice.user_id) as s:
            s.add(
                Membership(
                    org_id=uuid.UUID(alice.org), user_id=uuid.UUID(bob.user_id), role=Role.owner
                )
            )
            await s.flush()
        bob.org = alice.org
        task_id = await alice.task()
        body = {"task_id": task_id, "tokens": 5}
        held = _held(await c.post("/tasks/budget", headers=bob.h(), json=body))
        assert bob.key is not None
        r = await c.post(
            f"/step-up/{held['step_up_id']}/approve",
            headers=bob.h(),
            json={"assertion": bob.key.get(held["options"])},
        )
        assert r.status_code == 204
        assert alice.h() == {**bob.h(), "Authorization": f"Bearer {alice.token}"}
        r = await c.post(
            "/tasks/budget",
            headers={**alice.h(), step_up_svc.HEADER: held["step_up_id"]},
            json=body,
        )
        _held(r)
        assert await alice.budget(task_id) != 5
        # Alice cannot read or approve Bob's.
        r = await c.get(f"/step-up/{held['step_up_id']}", headers=alice.h())
        assert r.status_code == 404
        # And Bob's own resend is the act, once.
        r = await c.post(
            "/tasks/budget",
            headers={**bob.h(), step_up_svc.HEADER: held["step_up_id"]},
            json=body,
        )
        assert r.status_code == 200, r.text
        assert await alice.budget(task_id) == 5


async def test_an_assertion_for_one_act_does_not_approve_another() -> None:
    """Claim: the signature covers the act. Attack: sign act A, present the
    assertion as the approval of act B."""
    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        a = _held(
            await c.post("/tasks/budget", headers=p.h(), json={"task_id": task_id, "tokens": 1})
        )
        b = _held(
            await c.post("/tasks/budget", headers=p.h(), json={"task_id": task_id, "tokens": 2})
        )
        assert p.key is not None
        r = await c.post(
            f"/step-up/{b['step_up_id']}/approve",
            headers=p.h(),
            json={"assertion": p.key.get(a["options"])},
        )
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "passkey.assertion_refused"


async def test_an_agent_token_neither_reads_nor_approves_a_step_up() -> None:
    from tests_helpers import stdio_agent

    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        held = _held(
            await c.post("/tasks/budget", headers=p.h(), json={"task_id": task_id, "tokens": 3})
        )
        agent = await stdio_agent(p.token, p.org)
        sid = held["step_up_id"]
        for method, url, body in (
            ("GET", f"/step-up/{sid}", None),
            ("POST", f"/step-up/{sid}/approve", {"assertion": {}}),
        ):
            r = await c.request(method, url, headers=p.h(agent), json=body)
            assert r.status_code == 403, r.text
            assert r.json()["code"] == "agent.person_only"


async def test_without_a_passkey_the_refusal_says_where_to_register_one() -> None:
    async with _client() as c:
        p = await _signup(c, passkey=False)
        task_id = await p.task()
        r = await c.post("/tasks/budget", headers=p.h(), json={"task_id": task_id, "tokens": 3})
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "step_up.passkey_none"


async def test_a_model_looping_on_a_refusal_holds_a_bounded_number_of_acts() -> None:
    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        codes = []
        for n in range(step_up_svc.LIVE_MAX + 2):
            r = await c.post("/tasks/budget", headers=p.h(), json={"task_id": task_id, "tokens": n})
            codes.append(r.json()["code"])
        assert codes.count("step_up.required") == step_up_svc.LIVE_MAX
        assert codes[-1] == "step_up.too_many"


async def test_a_second_passkey_is_added_with_one_the_person_holds() -> None:
    """Claim: the password registers the first passkey only. Attack: whoever
    knows the password and reads the session adds a key of their own."""
    async with _client() as c:
        p = await _signup(c)
        r = await c.post("/passkeys/begin", headers=p.h(), json={"password": _PASSWORD})
        _held(r)


async def test_the_page_shows_the_act_as_it_runs() -> None:
    """Claim: what the person reads is what runs: the method, the path, the
    workspace and the body, from the row the signature covers."""
    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        body = {"task_id": task_id, "tokens": 4242}
        held = _held(await c.post("/tasks/budget", headers=p.h(), json=body))
        shown = (await c.get(f"/step-up/{held['step_up_id']}", headers=p.h())).json()
        assert shown["status"] == "waiting"
        assert (shown["method"], shown["path"]) == ("POST", "/tasks/budget")
        assert shown["workspace_id"] == p.org
        assert "4242" in shown["body"] and task_id in shown["body"]
        assert ["x-workspace-role", "owner"] in shown["authority"]


# ----- every route reserved to a person -----------------------------------


def _reserved_writes() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            if route_scopes.step_up_reserved(method, route.path):
                out.append((method, route.path))
    return sorted(set(out))


def test_the_reserved_writes_are_the_person_only_writes_minus_the_named_exemptions() -> None:
    """The set the next test walks is derived, not listed: every HUMAN_ONLY
    write of the live route table, minus the exemptions, each of which is a
    live route with its reason."""
    live = {
        (m, r.path)
        for r in app.routes
        if isinstance(r, APIRoute)
        for m in r.methods - {"HEAD", "OPTIONS"}
    }
    for key, why in route_scopes.STEP_UP_EXEMPT.items():
        assert key in live, f"{key} is exempt but is no route"
        assert why.strip()
    human_writes = {
        k
        for k in live
        if k[0] != "GET" and route_scopes.required_scope(*k) is route_scopes.HUMAN_ONLY
    }
    assert set(_reserved_writes()) == human_writes - set(route_scopes.STEP_UP_EXEMPT)
    assert len(human_writes) > 60


def _fill(path: str) -> str:
    return "/".join(str(uuid.uuid4()) if part.startswith("{") else part for part in path.split("/"))


async def test_no_reserved_route_runs_on_a_session_alone() -> None:
    """Claim: a person's session alone does no reserved act, on any route.
    Attack: every HUMAN_ONLY write, with the terminal's session and nothing
    else; each must be held, not run and not refused for another reason
    first (which would hide whether it would run)."""
    routes = _reserved_writes()
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        not_held = []
        for i, (method, path) in enumerate(routes):
            if i and i % (step_up_svc.LIVE_MAX - 1) == 0:
                # Expire the held ones so the cap does not answer instead.
                await _expire_all(p.user_id)
            r = await c.request(method, _fill(path), headers=p.h(stolen), json={})
            if r.status_code != 403 or r.json().get("code") != "step_up.required":
                not_held.append((method, path, r.status_code, r.text[:120]))
        assert not not_held, not_held
        assert len(routes) > 60


async def _expire_all(user_id: str) -> None:
    from sqlalchemy import text

    from mycelium_core.db import admin_session

    async with admin_session() as s:
        await s.execute(
            text("UPDATE step_ups SET expires_at = now() WHERE user_id = :u"), {"u": user_id}
        )


# ----- every act a service reserves to a person ---------------------------

_CORE = Path(__file__).resolve().parents[2] / "core/src/mycelium_core"

#: Every function that reserves an act to a person through
#: ``require_person_act`` (or ``step_up.require``), and the test of this
#: suite or another that does that act over REST with a session alone and
#: sees it held. A new guard without a line here fails the next test.
SERVICE_GUARDS: dict[str, str] = {
    "services/agent_sessions.py:mark_seen": "test_step_up_services.py::test_mark_seen",
    "services/session_messages.py:_require_person": (
        "test_step_up_services.py::test_message_and_close_request"
    ),
    "services/escalations.py:_require_person": (
        "core/tests/test_step_up_service_guards.py::test_budget_and_threshold_at_the_service"
    ),
    "services/escalations.py:resolve_by_move": "test_step_up_services.py::test_resolve_by_move",
    "services/escalations.py:assert_not_waiting": (
        "core/tests/test_step_up_service_guards.py::test_an_act_on_a_waiting_task_at_the_service"
    ),
    "services/person_decisions.py:decide": (
        "core/tests/test_step_up_service_guards.py::test_decide_and_revoke_at_the_service"
    ),
    "services/person_decisions.py:revoke": (
        "core/tests/test_step_up_service_guards.py::test_decide_and_revoke_at_the_service"
    ),
    "services/tasks.py:set_verifier": "test_step_up_services.py::test_set_verifier",
    "services/task_leases.py:assert_may_close": (
        "core/tests/test_step_up_service_guards.py::test_a_close_no_agent_checked_at_the_service"
    ),
    "services/time_tracking.py:_person_only": "test_step_up_services.py::test_time_entry",
    "services/workflow.py:_require_not_a_model": (
        "core/tests/test_step_up_service_guards.py::test_workflow_edit_at_the_service"
    ),
    "services/annotations.py:_guard_instruction": (
        "test_step_up_services.py::test_instruction_comment"
    ),
    "services/notes.py:_assert_writable_by_this_credential": (
        "test_step_up_services.py::test_protected_note"
    ),
    "services/note_parts.py:_assert_part_writable": (
        "test_step_up_services.py::test_protected_note"
    ),
    "services/passkeys.py:register_begin": (
        "test_step_up.py::test_a_second_passkey_is_added_with_one_the_person_holds"
    ),
}


def _guards() -> set[str]:
    found: set[str] = set()
    for path in _CORE.rglob("*.py"):
        tree = ast.parse(path.read_text())
        # Whatever name the file imports the step-up service under: an alias
        # hid a guard from this map once (task 6568cd4d, round 6).
        aliases = {"step_up"} | {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "mycelium_core.services"
            for alias in node.names
            if alias.name == "step_up"
        }
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if fn.name == "require_person_act":
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                    owner = node.func.value
                    if name == "require_person_act" or (
                        name == "require" and isinstance(owner, ast.Name) and owner.id in aliases
                    ):
                        found.add(f"{path.relative_to(_CORE)}:{fn.name}")
    return found


def test_every_service_guard_names_the_test_that_attacks_it() -> None:
    """The map is complete: every guard a service calls is in it, and each
    names a test that exists. That the named test fails without its guard
    is not shown here; the mutants that remove each guard and run the
    suite without this test show it (task 6568cd4d, round 5)."""
    assert _guards() == set(SERVICE_GUARDS), sorted(_guards() ^ set(SERVICE_GUARDS))
    here = Path(__file__).parent
    for ref in SERVICE_GUARDS.values():
        file, name = ref.split("::")
        path = here.parent.parent / file if "/" in file else here / file
        assert f"def {name}(" in path.read_text(), ref


async def test_an_approval_ends_with_its_request() -> None:
    """Claim: an approval covers the request that spent it and nothing
    after it. Attack: in one task, as the in-process client runs every
    request, an approved act and then another act a service reserves (a
    time entry's correction) on the session alone."""
    import datetime as dt

    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        start = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(hours=2)
        r = await c.post(
            "/time/entries",
            headers=p.h(),
            json={
                "task_id": task_id,
                "started_at": start.isoformat(),
                "ended_at": (start + dt.timedelta(hours=1)).isoformat(),
                "memo": "first",
            },
        )
        assert r.status_code == 200, r.text
        entry = r.json()
        r = await stepped_up(
            c, p.h(), p.key, "POST", "/tasks/budget", json={"task_id": task_id, "tokens": 9}
        )
        assert r.status_code == 200, r.text
        r = await c.patch(
            f"/time/entries/{entry['id']}",
            headers=p.h(),
            json={"expected_version": entry["version"], "memo": "moved"},
        )
        _held(r)


async def test_the_page_shows_every_field_of_a_padded_act_and_no_credential() -> None:
    """Claim: the page shows the whole act, and no credential in it.
    Attack: an agent token whose name and scope sit beside 600 KiB of a
    field the route ignores, and a key-carrying act: the person reads the
    name and the scope; the key is neither shown nor kept, and the row
    loses the body once the act is spent."""
    async with _client() as c:
        p = await _signup(c)
        body = {"aa": "x" * (600 * 1024), "name": "looks-harmless", "scope": "cli"}
        held = _held(await c.post("/agent-tokens", headers=p.h(), json=body))
        r = await c.get(f"/step-up/{held['step_up_id']}", headers=p.h())
        shown = r.json()["body"]
        assert '"name": "looks-harmless"' in shown and '"scope": "cli"' in shown
        assert len(shown) > 600 * 1024

        key = f"sk-placeholder-{uuid.uuid4().hex}"
        provider = {"provider": "openai", "model": "gpt-x", "api_key": key, "client_secret": "s"}
        held = _held(await c.put("/llm-provider", headers=p.h(), json=provider))
        r = await c.get(f"/step-up/{held['step_up_id']}", headers=p.h())
        shown = r.json()["body"]
        assert key not in shown and '"api_key": "[redacted]"' in shown
        assert '"client_secret": "[redacted]"' in shown and '"model": "gpt-x"' in shown
        assert p.key is not None
        r = await c.post(
            f"/step-up/{held['step_up_id']}/approve",
            headers=p.h(),
            json={"assertion": p.key.get(held["options"])},
        )
        assert r.status_code == 204
        r = await c.put(
            "/llm-provider",
            headers={**p.h(), step_up_svc.HEADER: held["step_up_id"]},
            json=provider,
        )
        # Past the gate: the route ran (here it validates the placeholder
        # key with the provider and refuses it, which is the route's own).
        assert r.status_code != 403, r.text
        r = await c.get(f"/step-up/{held['step_up_id']}", headers=p.h())
        assert r.json()["status"] == "used" and r.json()["body"] is None


async def test_the_sweep_deletes_rows_a_day_past_their_expiry() -> None:
    """Claim: no held act is kept for good. Attack: a row is left; the
    sweep at its expiry plus a day deletes it, and not before."""
    import datetime as dt

    from mycelium_core.db import admin_session

    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        held = _held(
            await c.post("/tasks/budget", headers=p.h(), json={"task_id": task_id, "tokens": 3})
        )
        expires = dt.datetime.fromisoformat(held["expires_at"])
        async with admin_session() as s:
            await step_up_svc.sweep(s, now=expires + dt.timedelta(hours=23))
        r = await c.get(f"/step-up/{held['step_up_id']}", headers=p.h())
        assert r.status_code == 200
        async with admin_session() as s:
            await step_up_svc.sweep(s, now=expires + dt.timedelta(days=1, seconds=1))
        r = await c.get(f"/step-up/{held['step_up_id']}", headers=p.h())
        assert r.status_code == 404


async def test_an_act_the_page_cannot_show_whole_is_not_held() -> None:
    """Claim: what the page cannot show whole is not offered to sign.
    Attack: a reserved act one byte over the cap, and one whose body is
    not text: each is refused with step_up.unshown, no row is held, and
    the act does not run."""
    async with _client() as c:
        p = await _signup(c)
        task_id = await p.task()
        pad = "x" * (step_up_svc.body_shown_max() + 1)
        r = await c.post(
            "/tasks/budget", headers=p.h(), json={"task_id": task_id, "tokens": 7, "zz": pad}
        )
        assert r.status_code == 422 and r.json()["code"] == "step_up.unshown", r.text[:300]
        r = await c.post(
            "/tasks/budget",
            headers={**p.h(), "Content-Type": "application/json"},
            content=b'{"task_id": "' + task_id.encode() + b'", "tokens": 7, "zz": "\xff\xfe"}',
        )
        # Refused before the gate when the route parses JSON (400), by the
        # gate when it would hold it (422): either way not held.
        assert r.status_code in (400, 422) and r.json().get("code") != "step_up.required"
        assert await p.budget(task_id) != 7
        from sqlalchemy import text

        from mycelium_core.db import admin_session

        async with admin_session() as s:
            rows = (
                await s.execute(
                    text("SELECT count(*) FROM step_ups WHERE user_id = :u"), {"u": p.user_id}
                )
            ).scalar_one()
        assert rows == 0
