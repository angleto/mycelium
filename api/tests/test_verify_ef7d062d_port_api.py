"""Independent verification of task ef7d062d as brought onto 2.6 at e712dd8a
(docs/adr/0106): the answer a step key keeps (docs/adr/0121,
``api_idempotency.response_snapshot``) is a copy of what the call wrote."""

from __future__ import annotations

import os
import uuid

import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_rest_step_keys import _executor, _key  # type: ignore[import-not-found]

from mycelium_api.main import app


async def test_the_answer_kept_for_a_step_goes_with_the_note() -> None:
    m = f"zq{uuid.uuid4().hex[:12]}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ex, tid, _org, _user = await _executor(c)
        step = {**ex, "Idempotency-Key": _key(tid, "note")}
        body = {"kind": "text", "title": f"diagnosis {m}"}
        r = await c.post("/notes", headers=step, json=body)
        assert r.status_code < 300, r.text
        assert m in r.text
        erased = await c.post(f"/notes/{r.json()['id']}/erase", headers=h, json={})
        assert erased.status_code == 200, erased.text
        again = await c.post("/notes", headers=step, json=body)
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    with engine.connect() as conn:
        kept = conn.execute(
            text("SELECT endpoint FROM api_idempotency WHERE response_snapshot::text LIKE :m"),
            {"m": f"%{m}%"},
        ).all()
    engine.dispose()
    assert kept == [], (kept, again.status_code, again.text)
