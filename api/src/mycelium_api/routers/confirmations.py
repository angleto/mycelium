"""The acts a model proposed and a person confirms, bound to the operation
registry (migration 0077, task 6568cd4d). Every route is the person's, in
their own session: no agent credential reaches one."""

from __future__ import annotations

from fastapi import APIRouter

from mycelium_api.op_routes import bind_route

router = APIRouter(prefix="/confirmations", tags=["confirmations"])

_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "", "confirmations.pending", "list_pending_confirmations"),
    ("GET", "/{confirmation_id}", "confirmations.show", "show_confirmation"),
    ("POST", "/challenge", "confirmations.challenge", "challenge_confirmation"),
    ("POST", "/confirm", "confirmations.confirm", "confirm_confirmation"),
    ("POST", "/decline", "confirmations.decline", "decline_confirmation"),
)

for _method, _path, _op_id, _name in _ROUTES:
    bind_route(router, _method, _path, _op_id, name=_name)
