"""A real Mycelium server for the tests in which the launcher redeems a
reset's order (docs/adr/0119 section 5), and the person whose sessions it
decides resets for.

The launcher runs in a process of its own and reaches the server only over
HTTP, with the CLI's configuration, as it does on a person's machine. The
server is the API on uvicorn (``tests_helpers.live_api``) against the test
database, on an event loop in a thread of its own, because the launcher's
tests are synchronous. Everything the tests set up on the server is done
through the core services on that same loop: the database engine belongs to
one loop.

A reset is set up as a session makes one: a session opened with the CLI's
token in an authorized project, in arm B (written, because the server draws
it at random), whose agent holds a task; a turn; the boundary; the handoff
on the task's work note by the session's worker; and the decision at the
end of the turn, which answers with the order's token.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import threading
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import update

T = TypeVar("T")

PROJECT = "humus"


@dataclass(frozen=True, slots=True)
class Reset:
    """A reset the server decided: what the ``Stop`` hook hands the
    launcher."""

    session_id: str
    prompt_id: str
    token: str
    host_ref: str


@dataclass(slots=True)
class Person:
    org: uuid.UUID
    user: uuid.UUID
    token_id: str
    raw: str


class LiveServer:
    """The API on a loop in a thread; :meth:`run` runs a coroutine there."""

    def __init__(self) -> None:
        self.origin = ""
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._loop = asyncio.new_event_loop()
        self._stop: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        if not self._ready.wait(60):
            raise RuntimeError("the test server did not start")
        if self._error is not None:
            raise self._error

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main())
        except BaseException as exc:  # reported to the test that started it
            self._error = exc
            self._ready.set()
        finally:
            self._loop.close()

    async def _main(self) -> None:
        from tests_helpers import (
            live_api,  # type: ignore[import-not-found]  # the repository's shared test helpers, on the path pytest sets
        )

        self._stop = asyncio.Event()
        async with live_api() as origin:
            self.origin = origin
            self._ready.set()
            await self._stop.wait()
        # The engine's connections belong to this loop: closed before it is.
        from mycelium_core import db

        if db._engine is not None:
            await db._engine.dispose()
            db._engine = None

    def run(self, coro: Coroutine[Any, Any, T], timeout: float = 60.0) -> T:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def close(self) -> None:
        if self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(30)

    # ------------------------------------------------------------------
    # What the tests set up
    # ------------------------------------------------------------------

    def person(self, config_dir: Path) -> Person:
        """A person who authorized :data:`PROJECT`, with a CLI token, and
        the CLI's configuration for it written in ``config_dir``."""
        p = self.run(_person())
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.toml").write_text(
            f'current_profile = "default"\n[profiles.default]\nbase_url = "{self.origin}"\n'
            f'workspace_id = "{p.org}"\n',
            encoding="utf-8",
        )
        fd = os.open(config_dir / "credentials.toml", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f'[credentials.default]\ntoken = "{p.raw}"\nworkspace_id = "{p.org}"\n')
        return p

    def boundary(self, p: Person, host_ref: str, prompt_id: str) -> str:
        """A session of ``p`` at a boundary whose handoff is written: the
        next decision at the end of the turn ``prompt_id`` is a reset."""
        return str(self.run(_boundary(p, host_ref, prompt_id)))

    def reset(
        self, p: Person, *, host_ref: str, prompt_id: str, turn_started: dt.datetime
    ) -> Reset:
        """A reset decided for a fresh session of ``p``."""
        sid = self.run(_boundary(p, host_ref, prompt_id))
        token = self.run(_decide(p, sid, prompt_id, turn_started))
        return Reset(str(sid), prompt_id, token, host_ref)

    def revoke(self, p: Person) -> None:
        self.run(_revoke(p))


async def _person() -> Person:
    from mycelium_core.db import admin_session, tenant_session
    from mycelium_core.services import agent_tokens
    from mycelium_core.services import session_resets as svc
    from mycelium_core.services.auth import signup

    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="LAUNCHER",
        )
    org, user = r.org_id, r.user_id
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        minted = await agent_tokens.mint(s, org_id=org, actor_id=user, name="cli", scope="cli")
        await svc.authorize(s, org_id=org, actor_id=user, project=PROJECT)
    return Person(org, user, str(minted.token.id), minted.raw)


async def _boundary(p: Person, host_ref: str, prompt_id: str) -> uuid.UUID:
    from mycelium_core.db import tenant_session
    from mycelium_core.models.agent_session import AgentSession, Attention, SessionAgent
    from mycelium_core.services import agent_sessions as sessions_svc
    from mycelium_core.services import agent_workers as workers_svc
    from mycelium_core.services import note_parts as parts_svc
    from mycelium_core.services import notes as notes_svc
    from mycelium_core.services import session_resets as svc
    from mycelium_core.services import task_leases as leases_svc
    from mycelium_core.services import tasks as tasks_svc

    org, user = p.org, p.user
    agent = str(uuid.uuid4())

    def hooks():  # type: ignore[no-untyped-def]  # an async context manager, typed by tenant_session
        return tenant_session(
            str(org), str(user), actor_kind="mcp_token", actor_subject_id=p.token_id
        )

    async with hooks() as s:
        row, key, _ = await svc.open_session(
            s,
            org_id=org,
            actor_id=user,
            agent=SessionAgent.CLAUDE_CODE,
            host_ref=host_ref,
            project=PROJECT,
            machine="lab",
            accepts_messages=True,
        )
        sid = row.id
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(update(AgentSession).where(AgentSession.id == sid).values(reset_arm="B"))
        task_id = (await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Sweep")).id
    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=agent
    ) as s:
        worker = (
            await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
        ).id
    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=agent, worker_id=worker
    ) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker)
    async with hooks() as s:
        await sessions_svc.report(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            attention=Attention.WORKING,
            prompt="sweep",
            turn=prompt_id,
        )
    async with hooks() as s:
        first = await svc.decide(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            prompt_id=prompt_id,
            head_moved=True,
            failed=False,
        )
        assert first.action == "write_handoff", first
    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=agent, worker_id=worker
    ) as s:
        note = await notes_svc.get_or_create_work_note(
            s, org_id=org, actor_id=user, task_id=task_id
        )
        await parts_svc.create_part(
            s, org_id=org, actor_id=user, note_id=note.id, body="Handoff: swept; next, merge."
        )
    return sid


async def _decide(p: Person, sid: uuid.UUID, prompt_id: str, turn_started: dt.datetime) -> str:
    from mycelium_core.db import tenant_session
    from mycelium_core.services import session_resets as svc

    async with tenant_session(
        str(p.org), str(p.user), actor_kind="mcp_token", actor_subject_id=p.token_id
    ) as s:
        decided = await svc.decide(
            s,
            org_id=p.org,
            actor_id=p.user,
            session_id=sid,
            prompt_id=prompt_id,
            head_moved=True,
            failed=False,
            turn_started=turn_started,
        )
    assert decided.action == "reset" and decided.order_token, decided
    return decided.order_token


async def _revoke(p: Person) -> None:
    from mycelium_core.db import tenant_session
    from mycelium_core.services import session_resets as svc

    async with tenant_session(str(p.org), str(p.user), actor_kind="human_api") as s:
        await svc.revoke(s, org_id=p.org, actor_id=p.user, project=PROJECT)
