"""Another installation reports here over REST (docs/adr/0130 decisions
14-17), end to end against Postgres: the platform administrator registers it
and reads a pairing code, the installation pairs with a key it generated,
files a report signed with that key, and reads the operator's answer from
its feed.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from test_user_reports_api import _configured, _h  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_core import report_wire as wire
from mycelium_core.bootstrap_admin import ensure_admin
from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.models.user_report import UserReport


class _Remote:
    def __init__(self, c: AsyncClient) -> None:
        self.c = c
        self.key = Ed25519PrivateKey.generate()
        self.source_id = ""

    async def send(
        self, endpoint: wire.Endpoint, payload: dict[str, Any] | None = None, **headers: str
    ) -> Any:
        body = b"" if payload is None else json.dumps(payload).encode()
        token = wire.sign(
            self.key, source_id=uuid.UUID(self.source_id), endpoint=endpoint, body=body
        )
        return await self.c.request(
            endpoint.method,
            endpoint.path,
            content=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                **headers,
            },
        )


async def _admin(c: AsyncClient) -> dict[str, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    await ensure_admin(email, "Str0ng-Passw0rd!")
    token = (
        await c.post("/auth/login", json={"email": email, "password": "Str0ng-Passw0rd!"})
    ).json()["token"]
    return {"Authorization": f"Bearer {token}", "X-Admin-Mode": "1"}


async def test_an_installation_pairs_files_and_reads_the_answer() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, _rep, _project = await _configured(c)
        admin = await _admin(c)
        # Only an elevated platform administrator registers a source.
        assert (
            await c.post(
                "/admin/report-sources",
                headers=_h(op["token"], op["workspace_id"]),
                json={"name": "x"},
            )
        ).status_code == 403
        created = await c.post("/admin/report-sources", headers=admin, json={"name": "Elsewhere"})
        assert created.status_code == 200, created.text
        source_id = created.json()["id"]
        code = await c.post(
            "/admin/report-sources/pairing-code", headers=admin, json={"source_id": source_id}
        )
        assert code.status_code == 200, code.text

        remote = _Remote(c)
        paired = await c.post(
            "/report-intake/pair",
            json={
                "pairing_code": code.json()["code"],
                "public_key": wire.encode_public_key(remote.key.public_key()),
            },
        )
        assert paired.status_code == 200, paired.text
        remote.source_id = paired.json()["source_id"]
        assert remote.source_id == source_id
        listed = (await c.get("/admin/report-sources", headers=admin)).json()
        [mine] = [s for s in listed if s["id"] == source_id]
        assert mine["key_fingerprint"] == paired.json()["key_fingerprint"]
        assert mine["status"] == "active" and mine["pairing_pending"] is False

        status = await remote.send(wire.Endpoint.status)
        assert status.status_code == 200, status.text
        assert status.json()["accepting"] is True

        filed = await remote.send(
            wire.Endpoint.reports,
            {
                "idempotency_key": "one",
                "body": "The export drops the last row",
                "reporter": {"name": "Ada", "handle": "ada"},
                "interface": "web",
            },
        )
        assert filed.status_code == 200, filed.text
        report_id = filed.json()["report_id"]

        oh = _h(op["token"], op["workspace_id"])
        async with tenant_session(op["workspace_id"], op["user_id"], actor_kind="human_api") as s:
            task_id = (
                await s.execute(
                    select(UserReport.task_id).where(UserReport.id == uuid.UUID(report_id))
                )
            ).scalar_one()
        answered = await c.post(
            "/reports/answer",
            headers=oh,
            json={"task_id": str(task_id), "body": "Which file?", "asks_answer": True},
        )
        assert answered.status_code == 200, answered.text

        feed = await remote.send(wire.Endpoint.changes, {"after": 0})
        assert feed.status_code == 200, feed.text
        [snap] = feed.json()["reports"]
        assert snap["report_id"] == report_id and snap["phase"] == "awaiting_you"
        assert snap["messages"][0]["body"] == "Which file?"

        suspended = await c.post(
            "/admin/report-sources/suspend",
            headers=admin,
            json={"source_id": source_id, "suspended": True},
        )
        assert suspended.status_code == 200 and suspended.json()["suspended"] is True
        refused = await remote.send(wire.Endpoint.changes, {"after": 0})
        assert refused.status_code == 403
        assert refused.json()["code"] == "report_intake.source_suspended"

        await c.post("/admin/report-sources/revoke", headers=admin, json={"source_id": source_id})
        gone = await remote.send(wire.Endpoint.changes, {"after": 0})
        assert gone.status_code == 401
        assert gone.json()["code"] == "report_intake.source_revoked"


async def test_an_oversized_body_is_refused_before_it_is_read() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        big = b"{" + b" " * (wire.SMALL_BODY_MAX + 1) + b"}"
        r = await c.post(
            "/report-intake/changes",
            content=big,
            headers={"Authorization": "Bearer x", "Content-Type": "application/json"},
        )
        assert r.status_code == 413, r.text
        assert r.json()["code"] == "report_intake.body_too_large"
        # Without a valid token, a small body is refused for the token.
        r = await c.post(
            "/report-intake/changes", content=b"{}", headers={"Authorization": "Bearer x"}
        )
        assert r.status_code == 401
        assert r.json()["code"] == "report_intake.token_invalid"


async def test_a_wrong_pairing_code_is_refused() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        key = Ed25519PrivateKey.generate()
        r = await c.post(
            "/report-intake/pair",
            json={
                "pairing_code": "WRONG-CODE",
                "public_key": wire.encode_public_key(key.public_key()),
            },
        )
        assert r.status_code == 401
        assert r.json()["code"] == "report_intake.pairing_invalid"


async def test_each_intake_route_is_charged_to_its_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past its origin budget a route answers 429 before anything else is
    read: the pairing budget and the signed calls' budget, each on its own."""
    monkeypatch.setattr(get_settings(), "auth_throttle_report_pair_per_origin", 1)
    monkeypatch.setattr(get_settings(), "auth_throttle_report_signed_per_origin", 1)
    origin = {"X-Forwarded-For": f"203.0.113.{uuid.uuid4().int % 200 + 20}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for path in ("/report-intake/pair", "/report-intake/changes"):
            first = await c.post(path, content=b"{}", headers=origin)
            second = await c.post(path, content=b"{}", headers=origin)
            assert first.status_code in (401, 422), (path, first.text)
            assert second.status_code == 429, (path, second.text)
            assert second.json()["code"] == "auth.rate_limited"
