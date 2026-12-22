"""An act whose arguments contradict each other is refused where it is
proposed, over MCP, and with the same code where a person calls it over REST
(task 5f5e8241). The check runs while the arguments are read, so what is
asked here is that its code reaches the caller, and not a server error."""

from __future__ import annotations

import uuid

from test_held_back_surfaces import (  # type: ignore[import-not-found]
    _client,
    _code,
    _ws,
)
from tests_helpers import as_agent

from mycelium_core.i18n import MessageCode
from mycelium_mcp.tools_person_acts import TOOLS


async def test_a_contradiction_reaches_the_caller_as_its_code() -> None:
    """On b7c931a8 the MCP calls answered with a request for a person, whose
    row said both the work note linked and the one unlinked."""
    async with _client() as c:
        ws = await _ws(c)
        async with as_agent(ws.agent):
            note = await _code(
                TOOLS["update_time_entry"],
                token="",
                org_id="",
                entry_id=str(uuid.uuid4()),
                expected_version=1,
                note_id=str(uuid.uuid4()),
                clear_note_id=True,
            )
            deadlines = await _code(
                TOOLS["set_escalation_deadlines"],
                token="",
                org_id="",
                workflow_id=str(uuid.uuid4()),
                at_risk_hours=9,
                overdue_hours=5,
            )
        assert note == MessageCode.TIME_ENTRY_NOTE_CONTRADICTION.value
        assert deadlines == MessageCode.TASK_ESCALATION_INVALID.value
        shown = (await c.get("/decisions", headers=ws.h)).json()
        assert shown["decisions"] == [], shown

        wf = (await c.get("/workflows", headers=ws.h)).json()[0]["id"]
        sent = await c.post(
            "/tasks/escalation-deadlines",
            headers=ws.h,
            json={"workflow_id": wf, "at_risk_hours": 9, "overdue_hours": 5},
        )
        assert sent.status_code == 400, sent.text
        assert sent.json()["code"] == MessageCode.TASK_ESCALATION_INVALID.value
