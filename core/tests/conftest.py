"""Fixtures shared by the core tests.

``_person_acts_approved``: a core test that calls a service in a person's
session is the person's own request after their passkey approved it
(docs/adr/0112). The approval is the REST layer's: the gate that holds an
act, the signature that approves it and its single use are tested over
REST, in ``api/tests/test_step_up.py`` and ``api/tests/test_step_up_services.py``,
and every service guard names its REST test there. The core tests' subject
is the act, so they run with it approved. A model's session is refused
before any approval is read, so this changes nothing for a test of what a
model may not do. A core test about the step-up itself marks itself
``step_up_live`` and runs without it."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from mycelium_core.services import step_up


@pytest.fixture(autouse=True)
async def _person_acts_approved(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    if request.node.get_closest_marker("step_up_live") is not None:
        yield
        return
    token = step_up.approve_this_request(bytes(32))
    try:
        yield
    finally:
        step_up.forget(token)
