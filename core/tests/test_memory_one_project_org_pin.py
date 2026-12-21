"""The deferred one-project checks of migration 0081 pin ``app.current_org``
to the row's org for their own reads, and give the caller its value back.
The BEFORE trigger does not pin (it fires before the policy's WITH CHECK):
``test_verify_ba568e20_r4_attacks`` holds that side.

The deferred checks run at COMMIT, after the caller may have moved the
setting; the round-3 attacks in ``test_verify_ba568e20_r3_attacks`` show the
pin closes that. What this file holds is the other half: the pin is local to
the trigger function. A ``set_config(..., true)`` without the function's own
``SET app.current_org`` clause would persist to the end of the caller's
transaction and re-scope every statement after the write, which is a tenancy
defect of its own.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from test_verify_ba568e20_attacks import (  # type: ignore[import-not-found]
    _org,
    _project,
    _token,
    _write,
)
from test_verify_ba568e20_r2_attacks import (  # type: ignore[import-not-found]
    _embedder,
    _generic_tag,
)

from mycelium_core.db import tenant_session

__all__ = ["_embedder"]

_INSERT_TAG = "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :t)"
_ORG = "SELECT current_setting('app.current_org', true)"
_SET_ORG = "SELECT set_config('app.current_org', :o, true)"
_PROJECT = "SELECT current_setting('app.current_project', true)"
_SET_PROJECT = "SELECT set_config('app.current_project', :p, true)"


async def test_the_deferred_checks_give_the_caller_its_org_setting_back(
    _embedder: None,
) -> None:
    """The caller writes a consistent tag and scalar, then points its own
    setting elsewhere and fires the deferred checks inside the transaction.
    The checks pin the row's org for their reads; the caller must read back
    the value it set, not the row's org. A pin without the function's own
    ``SET app.current_org`` clause leaks the row's org here.
    """
    org, user = await _org()
    p = await _project(org, user, "P")
    blob = await _write(org, user, _token(), project=None, tags=[])
    elsewhere = str(uuid.uuid4())
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": p})
        await s.execute(
            text("UPDATE memory_blobs SET project_id = :p WHERE id = :b"), {"p": p, "b": blob}
        )
        await s.execute(text(_SET_ORG), {"o": elsewhere})
        await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        after_checks = (await s.execute(text(_ORG))).scalar_one()
        await s.execute(text(_SET_ORG), {"o": str(org)})
    assert after_checks == elsewhere


async def test_a_tag_write_leaves_the_callers_project_setting_as_it_was(
    _embedder: None,
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    generic = await _generic_tag(org, user)
    blob = await _write(org, user, _token(), project=p, tags=[])
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text(_SET_PROJECT), {"p": str(p)})
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": generic})
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": p})
        await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        project = (await s.execute(text(_PROJECT))).scalar_one()
        org_after = (await s.execute(text(_ORG))).scalar_one()
    assert project == str(p)
    assert org_after == str(org)
