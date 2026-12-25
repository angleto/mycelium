"""The acts reserved to a person, as MCP tools that propose them (task
6568cd4d, docs/adr/0066 amendment of 2026-12-08).

An MCP caller may be a person asking through a model or an agent on its
own, and the server cannot tell which. Each tool here keeps the name and the
arguments of the act, and ``bind_tool`` binds it as a proposal: the call
writes the act down for the person as a decision request
(``decision_requests.propose_act``) and answers ``pending`` with the link
where the person confirms it in their own session; it runs then, as the
person's. ``decision_status`` reads where a request stands, and
``decision_revise`` rewrites one the caller asked.

Imported at the end of ``server.py``, like the other generated tools.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

#: tool name -> the act it proposes.
_ACTS: tuple[tuple[str, str], ...] = (
    # tasks (docs/adr/0102, docs/adr/0104)
    ("task_decide", "tasks.decide"),
    ("task_decide_and_close", "tasks.decide_and_close"),
    ("task_revoke_decision", "tasks.revoke_decision"),
    ("set_task_budget", "tasks.set_budget"),
    ("set_escalation_threshold", "tasks.set_escalation_threshold"),
    ("set_escalation_deadlines", "tasks.set_escalation_deadlines"),
    ("mute_session", "sessions.mute"),
    ("set_session_alerts", "sessions.set_alerts"),
    # ending a dependency that holds a task back (docs/adr/0113)
    ("release_dependency_hold", "tasks.release_dependency_hold"),
    # generated text and facts (ADR-0043, ADR-0071, ADR-0075)
    ("garden_review_approve", "garden.review.approve"),
    ("garden_review_reject", "garden.review.reject"),
    ("garden_review_remove", "garden.review.remove"),
    ("garden_proposal_decide", "garden.proposals.decide"),
    ("garden_proposal_reopen", "garden.proposals.reopen"),
    ("garden_delegated_revert", "garden.delegation.revert"),
    ("choose_reference_target", "garden.references.choose"),
    ("record_link_proposals_shown", "garden.link_proposals.shown"),
    ("accept_link_proposal", "garden.link_proposals.accept"),
    ("reject_link_proposal", "garden.link_proposals.reject"),
    ("kg_review_approve", "kg.review.approve"),
    ("kg_review_reject", "kg.review.reject"),
    # suggestions (docs/adr/0066)
    ("accept_suggestion", "annotations.suggestion.accept"),
    ("reject_suggestion", "annotations.suggestion.reject"),
    # the person's time (docs/adr/0083)
    ("update_time_entry", "time.entry.update"),
    ("delete_time_entry", "time.entry.delete"),
    # workflows (docs/adr/0072)
    ("create_workflow", "workflows.create"),
    ("update_workflow", "workflows.update"),
    ("delete_workflow", "workflows.delete"),
    ("set_default_workflow", "workflows.set_default"),
    ("set_project_workflow", "workflows.set_project"),
    # erasure
    ("gdpr_erase_note", "notes.gdpr_erase"),
    # which release of the methods the person's sessions receive
    ("methods_activate", "methods.activate"),
    ("methods_stop", "methods.stop"),
)

TOOLS: dict[str, Any] = {name: bind_tool(mcp, op_ctx, op_id, name=name) for name, op_id in _ACTS}
TOOLS["decision_status"] = bind_tool(mcp, op_ctx, "decisions.status", name="decision_status")
TOOLS["decision_revise"] = bind_tool(mcp, op_ctx, "decisions.revise", name="decision_revise")
