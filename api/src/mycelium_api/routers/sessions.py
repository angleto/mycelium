"""The sessions a person steers, bound to the operation registry
(docs/adr/0078). Every route here exposes one operation of
``mycelium_core.operations.sessions``; the writes are made by an agent
host's hooks through the CLI, the read by the web page and the CLI."""

from __future__ import annotations

from fastapi import APIRouter

from mycelium_api.op_routes import bind_route
from mycelium_api.step_keys import StepKeyRoute

router = APIRouter(route_class=StepKeyRoute, prefix="/sessions", tags=["sessions"])

_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "", "sessions.list", "list_sessions"),
    ("POST", "/open", "sessions.open", "open_session"),
    ("GET", "/start-context", "sessions.start_context", "session_start_context"),
    ("POST", "/report", "sessions.report", "report_session"),
    ("POST", "/reconcile", "sessions.reconcile", "reconcile_sessions"),
    ("POST", "/close", "sessions.close", "close_session"),
    ("POST", "/send", "sessions.send", "send_session_message"),
    ("GET", "/messages", "sessions.messages", "list_session_messages"),
    ("POST", "/messages/claim", "sessions.messages_claim", "claim_session_message"),
    ("POST", "/messages/outcome", "sessions.message_outcome", "record_session_message_outcome"),
    ("POST", "/request-close", "sessions.request_close", "request_session_close"),
    ("POST", "/seen", "sessions.mark_seen", "mark_session_seen"),
    ("POST", "/mute", "sessions.mute", "mute_session"),
    ("POST", "/alerts", "sessions.set_alerts", "set_session_alerts"),
    ("GET", "/reset-projects", "sessions.reset_projects", "list_session_reset_projects"),
    (
        "POST",
        "/reset-projects/authorize",
        "sessions.reset_authorize",
        "authorize_session_reset_project",
    ),
    ("POST", "/reset-projects/revoke", "sessions.reset_revoke", "revoke_session_reset_project"),
    ("POST", "/reset-decision", "sessions.reset_decision", "session_reset_decision"),
    ("POST", "/reset-redeem", "sessions.reset_redeem", "session_reset_redeem"),
)

for _method, _path, _op_id, _name in _ROUTES:
    bind_route(router, _method, _path, _op_id, name=_name)
