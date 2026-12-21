"""What a person decides, bound to the operation registry (migration 0097,
task 564847f4, docs/adr/0122): the questions that wait for them and the acts
an agent proposed. Every route is the person's, in their own session: no
agent credential reaches one."""

from __future__ import annotations

from fastapi import APIRouter

from mycelium_api.op_routes import bind_route
from mycelium_api.step_keys import StepKeyRoute

router = APIRouter(route_class=StepKeyRoute, prefix="/decisions", tags=["decisions"])

_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "", "decisions.pending", "list_pending_decisions"),
    ("GET", "/{decision_id}", "decisions.show", "show_decision"),
    ("POST", "/answer", "decisions.answer", "answer_decision"),
)

for _method, _path, _op_id, _name in _ROUTES:
    bind_route(router, _method, _path, _op_id, name=_name)
