"""``GET /notifications`` says why a notification failed (task ee2e7db3).

Before this, a failed email notification showed ``failed`` in the web list
and nothing else: the reason (``[Errno 101] Network is unreachable``, then
SMTP 535) lived only in a column no surface returned.

Observed failing on 2.6 at ad90c50c: the response carried no ``last_error``.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.models.notification import NotificationChannelKind
from mycelium_core.services import notifications as nf


class _RelayDown:
    """The sender seam at the network edge: every send fails as a dead relay."""

    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        raise OSError(101, "Network is unreachable")


async def test_a_failed_notification_carries_its_error_and_a_sent_one_none() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "LE",
            },
        )
        assert r.status_code in (200, 201), r.text
        a = r.json()
        org, user = uuid.UUID(a["workspace_id"]), uuid.UUID(a["user_id"])
        async with tenant_session(str(org), str(user)) as s:
            await nf.set_pref(
                s, org_id=org, actor_id=user, channel=NotificationChannelKind.email, enabled=True
            )
            await nf.enqueue(
                s,
                org_id=org,
                actor_id=user,
                user_id=user,
                channel=NotificationChannelKind.email,
                kind="test",
                title="down",
                body="b",
            )
            await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=_RelayDown())
            await nf.enqueue(
                s,
                org_id=org,
                actor_id=user,
                user_id=user,
                channel=NotificationChannelKind.email,
                kind="test",
                title="queued",
                body="b",
            )

        got = await c.get(
            "/notifications",
            headers={"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": str(org)},
        )
        assert got.status_code == 200, got.text
        by_title = {n["title"]: n for n in got.json()}
        assert by_title["down"]["status"] == "failed"
        assert "Network is unreachable" in by_title["down"]["last_error"]
        assert by_title["queued"]["last_error"] is None
