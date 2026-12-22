"""Check of the signed channel (docs/adr/0130) at 5d713334, against the real
database: every bound of the wire at once, in characters of one to four bytes,
through every write a source makes. All were observed passing there."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text
from test_report_intake import _paired, _world_and_installation  # type: ignore[import-not-found]
from test_verification_record import _embedder  # type: ignore[import-not-found]

from mycelium_core import report_wire as wire
from mycelium_core.db import admin_session, as_report_source, as_tenant
from mycelium_core.models.notification import TITLE_MAX_CHARS
from mycelium_core.services import person_notify

__all__ = ["_embedder"]
pytestmark = pytest.mark.usefixtures("_embedder")


async def _titles(w: Any, rid: uuid.UUID) -> list[tuple[str, int, int]]:
    async with w.operator() as s:
        rows = await s.execute(
            text(
                "select title, char_length(title), octet_length(dedupe_key)"
                " from notifications where dedupe_key like :k"
            ),
            {"k": f"user_report:{rid}%"},
        )
        return [(t, n, d) for t, n, d in rows.all()]


@pytest.mark.parametrize("lang", ["en", "it"])
@pytest.mark.parametrize("ch", ["h", "é", "漢", "🦄", "e\u0301", "`", "ﷺ", "İ"], ids=ascii)
async def test_every_bound_at_once(ch: str, lang: str) -> None:
    def full(n: int) -> str:
        return (ch * n)[:n]

    w, _ = await _world_and_installation()
    async with admin_session() as s:
        await s.execute(
            text("update users set language = :l where id = :u"), {"l": lang, "u": w.op_user}
        )
    inst = await _paired(full(120))
    who = {"name": full(200), "handle": full(120)}
    snap = await inst.file(
        full(10_000),
        key="~" * 200,
        reporter=who,
        context={
            "route": full(500),
            "viewport": "99999x99999",
            "user_agent": full(500),
            "build": full(100),
        },
    )
    rid = snap.report_id
    task = await w.task_of(rid)
    async with w.operator() as s:
        await s.execute(
            text("update tasks set title = :t where id = :i"), {"t": full(300), "i": task.id}
        )
    for action in (None, "confirm", "still_broken", "withdraw"):
        await inst.call(
            wire.Endpoint.messages,
            {
                "idempotency_key": f"{action}".ljust(200, "!"),
                "report_id": str(rid),
                "body": full(5_000),
                "action": action,
                "author": who,
            },
        )
    titles = await _titles(w, rid)
    assert len(titles) == 5
    assert all(n == TITLE_MAX_CHARS and t.endswith("…") for t, n, _ in titles), titles


@pytest.mark.parametrize("n", [299, 300, 301])
async def test_a_title_is_cut_only_past_the_column(n: int) -> None:
    w, _inst = await _world_and_installation()
    async with w.operator() as s:
        await person_notify.tell(
            s,
            org_id=w.op_org,
            person_id=w.op_user,
            kind="user_report_new",
            title="🦄" * n,
            body="b",
            dedupe_key=f"user_report:{n}",
        )
        title = (
            await s.execute(
                text("select title from notifications where dedupe_key like :k"),
                {"k": f"user_report:{n}%"},
            )
        ).scalar_one()
    assert title == ("🦄" * n if n <= 300 else "🦄" * 299 + "…")


async def test_a_message_after_the_task_is_deleted_for_good() -> None:
    w, _ = await _world_and_installation()
    inst = await _paired("S" * 120)
    rid = (await inst.file("t" * 120, reporter={"name": "n", "handle": "h" * 120})).report_id
    task = await w.task_of(rid)
    async with admin_session() as s, as_tenant(s, org_id=w.op_org, user_id=w.op_user):
        await s.execute(text("delete from tasks where id = :i"), {"i": task.id})
    out = await inst.write(rid, "still there", action="still_broken")
    assert out.phase == "wont_do"
    # The notice of the filing went with the task it links to.
    assert len(await _titles(w, rid)) == 1


async def test_a_sources_window_leaves_its_settings_as_they_were() -> None:
    """A source has no person, role or project: the window into the handling
    workspace neither gives it one nor takes its own identity away, also when
    what runs inside fails."""
    w, inst = await _world_and_installation()
    q = text(
        "select "
        + ", ".join(
            f"coalesce(current_setting('app.{k}', true), '')"
            for k in (
                "current_org",
                "current_user",
                "current_project",
                "current_actor_kind",
                "current_actor_subject",
                "current_role",
                "current_worker",
                "task_write_needs_worker",
                "lease_fence",
                "current_report_source",
            )
        )
    )
    async with admin_session(actor_kind="user_report") as s, as_report_source(s, inst.source_id):
        before = tuple((await s.execute(q)).one())
        async with as_tenant(s, org_id=w.op_org, user_id=w.op_user):
            inside = tuple((await s.execute(q)).one())
        with pytest.raises(RuntimeError):
            async with as_tenant(s, org_id=w.op_org, user_id=w.op_user):
                raise RuntimeError
        after = tuple((await s.execute(q)).one())
    assert before == after
    assert before[0] == before[1] == before[5] == ""
    assert inside[:2] == (str(w.op_org), str(w.op_user))
    assert inside[2] == inside[5] == inside[6] == ""
    assert before[9] == str(inst.source_id)
