"""Worker job-registration wiring (tasks 44b4c212 / d8664631).

The garden seasonal-rule loop mutates note maturity on real data, so it
is opt-in: it must appear in the gathered job set iff
``garden_loop_enabled`` is true, and every always-on loop must be present
regardless. This guards against the loop silently dropping out of the
worker entrypoint again (it was never wired before these tasks).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from mycelium_worker import (
    decision_deadlines,
    dispatch,
    email_sync,
    embedding_migration,
    fuel_retention,
    garden,
    ingest_routing,
    main,
    oauth_sweep,
    reminders,
    source_sync,
    task_leases,
    webhooks,
)


def _jobs_with(*, garden_loop_enabled: bool, monkeypatch: pytest.MonkeyPatch) -> list[object]:
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(
            garden_loop_enabled=garden_loop_enabled,
            webhooks_enabled=False,
            payment_connectors_enabled=False,
        ),
    )
    return list(main._enabled_jobs())


def test_garden_loop_excluded_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    assert garden.run_forever not in _jobs_with(garden_loop_enabled=False, monkeypatch=monkeypatch)


def test_garden_loop_included_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    assert garden.run_forever in _jobs_with(garden_loop_enabled=True, monkeypatch=monkeypatch)


def test_always_on_jobs_present_regardless_of_garden(monkeypatch: pytest.MonkeyPatch) -> None:
    always_on = (
        dispatch.run_forever,
        email_sync.run_forever,
        embedding_migration.run_forever,
        reminders.run_forever,
        # ADR-0048: fuel-path retention is hygiene, never gated on the
        # garden loop (the historical hole: the only trace pruner rode
        # the default-off sweep).
        fuel_retention.run_forever,
        # ADR-0063: the reclaim sweep is the ONLY thing that frees a task
        # held by a session that died, and it needs nobody to ask. A
        # lease that expires with no sweep running is a lock that never
        # opens, which is the failure the whole mechanism exists to rule
        # out -- and it would be invisible, because every lease test
        # passes against a service call the worker never makes.
        task_leases.run_forever,
        # ADR-0069: Dynamic Client Registration is open to the internet;
        # the only thing that removes registrations nobody completed, and
        # authorization requests nobody answered, is this sweep.
        oauth_sweep.run_forever,
        # ADR-0090: destinations stored in clear before migration 0047 are
        # sealed at start even where deliveries are off, since the URL can
        # carry a key whether or not anything is sent to it.
        webhooks.seal_legacy_urls,
        # docs/adr/0106: the purge of deleted assistant outputs rides the
        # webhook loop, which therefore runs with deliveries off too.
        webhooks.run_forever,
        # docs/adr/0097: a pull connector and its "Sync now" are served by
        # this loop alone; without it a request waits forever, quietly.
        source_sync.run_forever,
        # docs/adr/0107: a note a routing connector queued is decided by this
        # loop alone; without it the note waits in the fallback for ever.
        ingest_routing.run_forever,
        # Task 1aa26d26: a decision past its deadline and a session waiting
        # for its person reach the person through this loop alone; without
        # it the deadlines exist and nobody is told.
        decision_deadlines.run_forever,
    )
    for enabled in (False, True):
        jobs = _jobs_with(garden_loop_enabled=enabled, monkeypatch=monkeypatch)
        for job in always_on:
            assert job in jobs
