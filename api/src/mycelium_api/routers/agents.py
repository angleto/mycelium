"""Machines that start agents, the orders to start one, and stops, bound to
the operation registry (docs/adr/0121, amendment of 2026-12-22)."""

from __future__ import annotations

from fastapi import APIRouter

from mycelium_api.op_routes import bind_route
from mycelium_api.step_keys import StepKeyRoute

router = APIRouter(route_class=StepKeyRoute, prefix="/agents", tags=["agents"])

_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "/machines", "agents.machines", "list_agent_machines"),
    ("POST", "/machines/register", "agents.machine_register", "register_agent_machine"),
    ("POST", "/machines/poll", "agents.machine_poll", "poll_agent_machine"),
    ("POST", "/machines/stop", "agents.machine_stop", "stop_agent_machine"),
    ("POST", "/machines/forget", "agents.machine_forget", "forget_agent_machine"),
    ("GET", "/orders", "agents.orders", "list_agent_orders"),
    ("POST", "/orders", "agents.order_write", "write_agent_order"),
    ("GET", "/orders/{order_id}/instruction", "agents.order_instruction", "agent_order_words"),
    ("POST", "/orders/withdraw", "agents.order_withdraw", "withdraw_agent_order"),
    ("POST", "/orders/report", "agents.order_report", "report_agent_order"),
    ("GET", "/stops", "agents.stops", "list_agent_stops"),
    ("POST", "/stops", "agents.stop_all", "stop_all_agents"),
)

for _method, _path, _op_id, _name in _ROUTES:
    bind_route(router, _method, _path, _op_id, name=_name)
