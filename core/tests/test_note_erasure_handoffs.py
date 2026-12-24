"""The answer kept for a call that carried a key is forgotten when it names
something erased, and the key stays spent (docs/adr/0106)."""

from __future__ import annotations

import uuid

import pytest
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    owner,  # noqa: F401  (fixture)
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import NotFoundError
from mycelium_core.models.api_idempotency import ApiIdempotency
from mycelium_core.services import (
    handoff_form,
    idempotency,
    note_erasure,
)


def _said(words: str) -> handoff_form.HandoffIn:
    return handoff_form.from_model(
        {"done": [{"what": words}], "remaining": "", "decided": "", "doubts": "", "outside": []}
    )


@pytest.mark.parametrize("shown", ["whole", "short"])
async def test_a_kept_answer_naming_what_went_is_forgotten_and_its_key_stays_spent(
    shown: str,
) -> None:
    """The MCP surface shows some ids by their first eight digits."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", "diagnosis")
        kept = str(note.id) if shown == "whole" else str(note.id)[:8]
        claims = {}
        for key, named in (("ours", kept), ("other", str(uuid.uuid4()))):
            got = await idempotency.claim(
                s,
                org_id=org,
                actor_id=user,
                endpoint="POST /notes",
                idempotency_key=key,
                request_hash=idempotency.request_digest({"k": key}),
            )
            await idempotency.store(
                s, row_id=got.row_id, snapshot={"id": named, "title": "diagnosis"}
            )
            claims[key] = got.row_id
        note_id = note.id

    async def again(key: str) -> idempotency.Claim:
        async with tenant_session(str(org), str(user)) as s:
            return await idempotency.claim(
                s,
                org_id=org,
                actor_id=user,
                endpoint="POST /notes",
                idempotency_key=key,
                request_hash=idempotency.request_digest({"k": key}),
            )

    assert (await again("ours")).replay is not None
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    with pytest.raises(NotFoundError) as refused:
        await again("ours")
    assert refused.value.code == "idempotency.answer_erased"
    other_answer = (await again("other")).replay
    assert other_answer is not None and other_answer["title"] == "diagnosis"
    async with tenant_session(str(org), str(user)) as s:
        row = await s.get(ApiIdempotency, claims["ours"])
        assert row is not None and row.request_hash == b""
