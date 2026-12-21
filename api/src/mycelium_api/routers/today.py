"""Oggi, bound to the operation registry (task dae41bb8): what waits for
the person, in the attention order, as ``mycelium_core.operations.today``
assembles it. The web's home page, the CLI's ``mycelium today`` and the
badge read this one route."""

from __future__ import annotations

from fastapi import APIRouter

from mycelium_api.op_routes import bind_route
from mycelium_api.step_keys import StepKeyRoute

router = APIRouter(route_class=StepKeyRoute, prefix="/today", tags=["today"])

bind_route(router, "GET", "", "attention.today", name="today")
