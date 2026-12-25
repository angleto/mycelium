"""F4 API end-to-end (DB-backed): timer lifecycle (single running
timer), manual entry, list/patch/delete, report + CSV export,
cross-org isolation."""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from mycelium_api.main import app
from mycelium_core.db import tenant_session


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def test_f4_api_flow() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        a = (
            await c.post(
                "/auth/signup",
                json={"email": _email(), "password": "pw-strong-123", "workspace_name": "A"},
            )
        ).json()
        b = (
            await c.post(
                "/auth/signup",
                json={"email": _email(), "password": "pw-strong-123", "workspace_name": "B"},
            )
        ).json()
        # Owner with full entitlement: taxonomy writes need the
        # effective role admin, which is X-Workspace-Role clamped to
        # the membership (absent header => member, least privilege).
        h = {
            "Authorization": f"Bearer {a['token']}",
            "X-Workspace-Id": a["workspace_id"],
            "X-Workspace-Role": "owner",
        }

        # Rate is a client-level relationship now.
        cli = (
            await c.post(
                "/clients",
                headers=h,
                json={
                    "name": "C",
                    "legal_name": "C",
                    "hourly_rate": "120",
                    "default_billable": True,
                },
            )
        ).json()
        proj = (
            await c.post(
                "/projects",
                headers=h,
                json={"name": "P", "client_tag_id": cli["id"]},
            )
        ).json()
        t = (await c.post("/tasks", headers=h, json={"title": "T", "tag_ids": [proj["id"]]})).json()

        t2 = (await c.post("/tasks", headers=h, json={"title": "T2"})).json()

        started = await c.post("/time/start", headers=h, json={"task_id": t["id"]})
        assert started.status_code == 200 and started.json()["ended_at"] is None
        # A timer that has been running for a while: the report below has to
        # count it, and the machine's speed must not decide whether it does.
        async with tenant_session(a["workspace_id"], a["user_id"]) as s:
            await s.execute(
                text(
                    "UPDATE time_entries SET started_at = started_at - interval '90 seconds', "
                    "resumed_at = resumed_at - interval '90 seconds' WHERE id = :id"
                ),
                {"id": started.json()["id"]},
            )
        assert started.json()["parallel"] is False
        # Same task can't be double-tracked simultaneously.
        dup = await c.post("/time/start", headers=h, json={"task_id": t["id"], "parallel": True})
        assert dup.status_code == 400
        assert dup.json()["code"] == "time.timer_already_running"
        run = (await c.get("/time/running", headers=h)).json()
        assert [r["id"] for r in run] == [started.json()["id"]]

        # Serial start on another task stops the previous serial one.
        s2 = await c.post("/time/start", headers=h, json={"task_id": t2["id"]})
        assert s2.status_code == 200
        run = (await c.get("/time/running", headers=h)).json()
        assert [r["id"] for r in run] == [s2.json()["id"]]

        # Parallel timer runs alongside the serial one.
        par = await c.post("/time/start", headers=h, json={"task_id": t["id"], "parallel": True})
        assert par.status_code == 200 and par.json()["parallel"] is True
        assert len((await c.get("/time/running", headers=h)).json()) == 2

        # Stop a specific row by task; the serial one keeps running.
        st = await c.post("/time/stop", headers=h, json={"task_id": t["id"]})
        assert st.status_code == 200 and st.json()["ended_at"] is not None
        run = (await c.get("/time/running", headers=h)).json()
        assert [r["id"] for r in run] == [s2.json()["id"]]

        # No task -> stop the serial one; nothing left running.
        stopped = await c.post("/time/stop", headers=h, json={})
        assert stopped.status_code == 200 and stopped.json()["ended_at"] is not None
        assert (await c.get("/time/running", headers=h)).json() == []

        manual = await c.post(
            "/time/entries",
            headers=h,
            json={
                "task_id": t["id"],
                "started_at": "2026-01-12T09:00:00+00:00",
                "duration_seconds": 3600,
                "billable": True,
            },
        )
        assert manual.status_code == 200
        me = manual.json()
        assert me["rate_snapshot"] == "120.00" and me["duration_seconds"] == 3600

        # e1 (auto-stopped), s2, par (stopped) + the manual entry.
        entries = (await c.get("/time/entries", headers=h)).json()
        assert len(entries) == 4
        # What the timers on the project's task recorded. Taken to be zero until
        # 2026-12-25, when on a loaded machine one ran for a second (3601).
        on_t = [e for e in entries if e["task_id"] == t["id"] and e["id"] != me["id"]]
        timed = [e["duration_seconds"] for e in on_t]
        assert len(timed) == 2 and max(timed) >= 90

        patched = await c.patch(
            f"/time/entries/{me['id']}",
            headers=h,
            json={"expected_version": me["version"], "billable": False},
        )
        assert patched.status_code == 200 and patched.json()["version"] == me["version"] + 1

        # Label the manual entry so it surfaces as a (task, memo) row below.
        memoed = await c.patch(
            f"/time/entries/{me['id']}",
            headers=h,
            json={"expected_version": patched.json()["version"], "memo": "design"},
        )
        assert memoed.status_code == 200, memoed.text

        rep = (await c.get("/time/report?group_by=project", headers=h)).json()
        prow = next(r for r in rep if r["key"] == proj["id"])
        assert prow["seconds"] == 3600 + sum(timed)
        assert prow["billable_seconds"] == sum(timed)  # the manual entry no longer is

        # group_by=task_memo is accepted end-to-end (guards the report()
        # branch ordering) and the memoed entry is its own (task, memo)
        # row keyed "<task_id>\x1f<memo>", labelled "<title> · <memo>".
        tm = (await c.get("/time/report?group_by=task_memo", headers=h)).json()
        tmrow = next(r for r in tm if r["key"] == f"{t['id']}\x1fdesign")
        assert tmrow["seconds"] == 3600
        assert tmrow["label"].endswith("· design")

        csv_resp = await c.get("/time/report.csv?group_by=project", headers=h)
        assert csv_resp.status_code == 200
        assert csv_resp.headers["content-type"].startswith("text/csv")
        assert "key,label,seconds,billable_seconds,amount,currency" in csv_resp.text

        assert (await c.delete(f"/time/entries/{me['id']}", headers=h)).status_code == 204
        assert len((await c.get("/time/entries", headers=h)).json()) == 3

        cross = await c.get(
            "/time/entries",
            headers={"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": b["workspace_id"]},
        )
        assert cross.status_code == 403
