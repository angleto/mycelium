"""The garden's MCP tools, bound to the operation registry (ADR-0068).

Imported at the end of ``server.py`` so the tools land on the same registry
the gateway dispatches. Each line names the tool, the operation it exposes,
and, where existing readers expect one, the envelope around the answer.

A person's acts on the garden (approving, rejecting or removing generated
text, deciding or reopening a proposal, accepting, rejecting or recording the
showing of a link proposal, choosing a reference's target, reverting a
delegated decision) are proposed over MCP for the person to confirm
(``tools_person_acts``). An agent carries out a person's decision on
generated text with ``garden_review_approve_on_decision`` and
``garden_review_reject_on_decision``, citing the comment the person wrote.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp import read_budget
from mycelium_mcp.op_context import op_ctx as _op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp


def _under(key: str) -> Any:
    """Wrap a list answer in ``{key: [...]}``, the shape these tools have
    always returned: a bare list gives a client nowhere to add a field later."""
    return lambda data: {key: data}


def _suggestions(data: dict[str, Any]) -> Any:
    # suggest_note_links has always answered the bare list of suggestions.
    return data["suggestions"]


def _by_cluster(data: dict[str, Any]) -> Any:
    """The community of each node as rows, not as an object whose keys are
    the nodes: one of 1,000 is past the read budget, and only a list can be
    cut and read on (``row_pages``)."""
    rows = sorted(data["clusters"].items(), key=lambda c: (c[1], c[0]))
    return {**data, "clusters": [{"node_id": n, "cluster": c} for n, c in rows]}


_BINDINGS: tuple[tuple[str, str, Any], ...] = (
    # sensors
    ("garden_health", "garden.health", None),
    ("garden_health_timeseries", "garden.health.timeseries", _under("snapshots")),
    ("garden_health_events", "garden.health.events", _under("events")),
    ("list_events", "garden.events", _under("events")),
    # structure
    ("garden_clusters", "garden.clusters", _by_cluster),
    ("graph_walk", "garden.walk.reading_set", None),
    ("suggest_note_links", "garden.link_suggestions", _suggestions),
    ("list_written_backlinks", "garden.references.backlinks", None),
    ("propose_note_link", "garden.link_proposals.submit", None),
    ("list_link_proposals", "garden.link_proposals.queue", None),
    ("garden_link_proposer_precision", "garden.link_proposals.precision", None),
    # proposals
    ("garden_classify", "garden.classify", None),
    ("garden_apply", "garden.apply", None),
    ("list_distillation_candidates", "garden.candidates", None),
    # review of generated text
    ("garden_review_pending", "garden.review.pending", _under("pending")),
    ("garden_review_rejected", "garden.review.rejected", _under("rejected")),
    ("garden_review_approve_on_decision", "garden.review.approve_on_decision", None),
    ("garden_review_reject_on_decision", "garden.review.reject_on_decision", None),
    ("note_restore_source", "garden.review.restore_source", None),
    ("garden_review_accept_ratio", "garden.review.accept_ratio", _under("models")),
    # Windowed in the operation, within a budget of its own shared among the
    # proposal, the original and the sources, each with its next_cursor.
    ("garden_review_read", "garden.review.read", read_budget.Composed),
    ("garden_review_read_source", "garden.review.read_source", read_budget.Composed),
    ("garden_review_for_source", "garden.review.for_source", _under("proposals")),
    ("garden_review_reopen", "garden.review.reopen", None),
    ("garden_review_check", "garden.review.check", None),
    ("garden_review_revise", "garden.review.revise", None),
    # one listing and the same verbs for every kind of proposal (ADR-0075)
    ("garden_proposals", "garden.proposals.list", None),
    ("note_history", "garden.note_history", None),
    # the names the hand-written tools had, now registry operations
    ("extract_cluster_pattern", "garden.synthesize.pattern", None),
    ("synthesize_season", "garden.synthesize.season", None),
    ("garden_delegation_policy", "garden.delegation.policy", None),
    ("garden_delegated_decide", "garden.delegation.decide", None),
    ("garden_delegated_decisions", "garden.delegation.decisions", _under("decisions")),
    ("garden_delegation_stats", "garden.delegation.stats", _under("kinds")),
    # what the classifier learned
    ("garden_learning_telemetry", "garden.learning.telemetry", None),
    ("garden_learning_rollback", "garden.learning.rollback", None),
)

#: The generated tool functions by name, for Python callers that used to
#: import the hand-written ones from ``server``.
#: Arguments a garden tool does not offer on this surface. A reading's whole
#: text is the person's, in the app: no MCP client takes it in one result, and
#: the windows of garden_review_read_source reach all of it.
_FIXED: dict[str, dict[str, Any]] = {"garden_review_read": {"full_text": False}}

TOOLS: dict[str, Any] = {
    name: bind_tool(mcp, _op_ctx, op_id, name=name, present=present, fixed=_FIXED.get(name))
    for name, op_id, present in _BINDINGS
}
