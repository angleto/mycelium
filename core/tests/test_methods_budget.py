"""Tests for server-side schema-4 context budget and duplicate refusal (task 7d00549c)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from tests_methods import (
    Who,
    lock_of,
    make_note,
    make_project,
    sha256_of,
    signup,
    upload_of,
)

from mycelium_core.archive import Content
from mycelium_core.config import get_settings
from mycelium_core.errors import ForbiddenError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import agent_tokens, methods, startup_context
from mycelium_core.services import methods_budget as budget_svc


def _schema4_bundle(
    *,
    units: list[dict[str, Any]],
    mutually_exclusive: list[list[str]] | None = None,
    tags: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    bundle_tags = tags or [
        {
            "id": "register:alpha",
            "kind": "register",
            "name": "alpha",
            "label": "Alpha",
            "needs_one_of": [],
        },
        {
            "id": "register:beta",
            "kind": "register",
            "name": "beta",
            "label": "Beta",
            "needs_one_of": [],
        },
    ]
    data: dict[str, Any] = {
        "schema": 4,
        "events": {
            "started": ["start_context"],
            "calls_settled": ["step_context"],
            "prompted": ["step_context"],
        },
        "restarts": {"startup": "anew", "resume": "keep"},
        "facts": {
            "event": ["session", "agent", "startup", "resume"],
            "given": {},
            "worked_out": ["units", "gone"],
        },
        "given": {},
        "tags": bundle_tags,
        "facets": [],
        "groups": [
            {
                "id": "register:alpha",
                "name": "Alpha rules",
                "family": "alpha",
                "heads": {"first": "h_first", "more": "h_more", "again": "h_again"},
                "separator": "\n",
                "units": units,
            }
        ],
        "texts": [
            {"id": "h_first", "on": ["started"], "text": "Rules:", "variables": {}},
            {"id": "h_more", "on": ["calls_settled"], "text": "More:", "variables": {}},
            {"id": "h_again", "on": ["calls_settled"], "text": "Updated:", "variables": {}},
        ],
        "messages": [
            {
                "id": "start_msg",
                "on": ["started"],
                "output": "start_context",
                "alone": False,
                "if": [["session", "startup"]],
                "say": [{"units": True}],
                "next": [],
            },
            {
                "id": "work_msg",
                "on": ["calls_settled"],
                "output": "step_context",
                "alone": False,
                "if": [["units"]],
                "say": [{"units": True}],
                "next": [],
            },
            {
                "id": "prompt_msg",
                "on": ["prompted"],
                "output": "step_context",
                "alone": False,
                "if": [["units"]],
                "say": [{"units": True}],
                "next": [],
            },
        ],
        "joins": {"head": "\n", "groups": "\n\n", "messages": "\n\n", "end": "\n"},
    }
    if mutually_exclusive is not None:
        data["mutually_exclusive"] = mutually_exclusive
    return data


def _v4_upload(
    lock: dict[str, Any],
    bundle_dict: dict[str, Any],
    *,
    version: str = "1.0.0",
) -> dict[str, Content]:
    held = upload_of(lock, version)
    bundle_bytes = json.dumps(bundle_dict, sort_keys=True).encode()
    held["bundle.json"] = Content(bundle_bytes)
    rel = json.loads(held["release.json"].data)
    rel["bundle"] = {"path": "bundle.json", "schema": 4, "sha256": sha256_of(bundle_bytes)}
    held["release.json"] = Content(json.dumps(rel).encode())
    return held


def _unit(
    uid: str,
    text: str,
    *,
    when: list[list[str]] | None = None,
    on: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": uid,
        "name": uid,
        "text": text,
        "wording": sha256_of(text),
        "when": when if when is not None else [["register:alpha"]],
        "on": on if on is not None else ["started", "calls_settled"],
    }


def _human_headers(token: str, org_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Workspace-Id": str(org_id)}


async def _signup_http(c: AsyncClient) -> tuple[Who, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": "pw-strong-123", "workspace_name": "BUDGET"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    return Who(uuid.UUID(body["workspace_id"]), uuid.UUID(body["user_id"])), str(body["token"])


# ---------------------------------------------------------------------------
# Unit tests for measurement, normalization, combinations, duplicates
# ---------------------------------------------------------------------------


def test_sentence_normalization_and_exclusive_vs_codeliverable_duplicates() -> None:
    assert (
        budget_svc.normalize_sentence("- **A-01** `all` Always verify backups before migrating.")
        == "always verify backups before migrating"
    )

    dup_bundle = _schema4_bundle(
        units=[
            _unit("A-01", "Always verify backups before migrating the database."),
            _unit("A-02", "always verify backups before migrating the database!"),
        ]
    )
    with pytest.raises(UnprocessableError) as exc_info:
        budget_svc.validate_bundle_budget(
            json.dumps(dup_bundle).encode(),
            server_startup_text="",
            startup_ceiling_chars=5000,
            event_ceiling_chars=5000,
        )
    assert exc_info.value.code is MessageCode.METHODS_DUPLICATE_SENTENCE
    assert exc_info.value.params["source_a"] == "A-01"
    assert exc_info.value.params["source_b"] == "A-02"

    # Mutually exclusive tags allow identical sentences cleanly.
    excl_bundle = _schema4_bundle(
        units=[
            _unit("A-01", "Always keep a clean backup log.", when=[["register:alpha"]]),
            _unit("B-01", "Always keep a clean backup log.", when=[["register:beta"]]),
        ],
        mutually_exclusive=[["register:alpha", "register:beta"]],
    )
    measured = budget_svc.validate_bundle_budget(
        json.dumps(excl_bundle).encode(),
        server_startup_text="",
        startup_ceiling_chars=5000,
        event_ceiling_chars=5000,
    )
    assert measured.duplicates == []


def test_duplicate_against_server_startup_text_and_unbounded_combinations() -> None:
    bundle = _schema4_bundle(
        units=[_unit("A-01", "Check the deployment health endpoint after every release.")]
    )
    with pytest.raises(UnprocessableError) as exc_info:
        budget_svc.validate_bundle_budget(
            json.dumps(bundle).encode(),
            server_startup_text=(
                "Reminder.\nCheck the deployment health endpoint after every release."
            ),
            startup_ceiling_chars=5000,
            event_ceiling_chars=5000,
        )
    assert exc_info.value.code is MessageCode.METHODS_DUPLICATE_SENTENCE
    assert exc_info.value.params["source_a"] == "server_startup_text"
    assert exc_info.value.params["source_b"] == "A-01"

    # Unbounded combinations refused explicitly.
    many_tags = [
        {
            "id": f"register:r{i}",
            "kind": "register",
            "name": f"r{i}",
            "label": f"R{i}",
            "needs_one_of": [],
        }
        for i in range(10)
    ]
    big = _schema4_bundle(
        units=[_unit("A-01", "Short note text.", when=[["register:r0"]])], tags=many_tags
    )
    with pytest.raises(UnprocessableError) as comb_exc:
        budget_svc.measure_bundle(json.dumps(big).encode(), max_combinations=32)
    assert comb_exc.value.code is MessageCode.METHODS_COMBINATIONS_UNBOUNDED


# ---------------------------------------------------------------------------
# DB + REST integration tests (Assertions 1-5)
# ---------------------------------------------------------------------------


async def test_budget_build_ceiling_human_only_diff_and_stale_activation() -> None:
    from mycelium_api.app import create_app

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        who, human_jwt = await _signup_http(c)
        project = await make_project(who, "BudgetProj")
        note = await make_note(who, project, "Simple rule body.\n")
        lock = await lock_of(who, {"R.md": note}, "BudgetProj")

        async with who.session() as s:
            agent_tok = await agent_tokens.mint(
                s, org_id=who.org, actor_id=who.user, name="budget-agent"
            )

        # Agent is refused changing the ceiling (human-only!).
        denied = await c.put(
            "/methods/budget",
            headers=_human_headers(agent_tok.raw, who.org),
            json={"startup_ceiling_chars": 200, "event_ceiling_chars": 200},
        )
        assert denied.status_code == 403, denied.text

        # Human lowers startup ceiling to 300 chars.
        set_ok = await c.put(
            "/methods/budget",
            headers=_human_headers(human_jwt, who.org),
            json={"startup_ceiling_chars": 300, "event_ceiling_chars": 500},
        )
        assert set_ok.status_code == 200, set_ok.text
        assert set_ok.json()["startup_ceiling_chars"] == 300

        # Release over ceiling is refused at build time with exact figures.
        over_bundle = _schema4_bundle(units=[_unit("A-01", "A" * 400)])
        async with who.session("mcp_token", "t") as s:
            with pytest.raises(UnprocessableError) as over_exc:
                await methods.build(
                    s,
                    org_id=who.org,
                    actor_id=who.user,
                    project_id=project,
                    uploaded=_v4_upload(lock, over_bundle, version="1.0.0"),
                )
        assert over_exc.value.code is MessageCode.METHODS_CONTEXT_CEILING_EXCEEDED
        assert over_exc.value.params["scope"] == "startup"
        assert int(over_exc.value.params["total_chars"]) > 300
        assert int(over_exc.value.params["ceiling_chars"]) == 300

        # Smaller release passes build and exposes context_budget on diff endpoint.
        small_bundle = _schema4_bundle(units=[_unit("A-01", "Keep commits small and focused.")])
        async with who.session("mcp_token", "t") as s:
            rel = await methods.build(
                s,
                org_id=who.org,
                actor_id=who.user,
                project_id=project,
                uploaded=_v4_upload(lock, small_bundle, version="1.0.1"),
            )

        diff_resp = await c.get(
            f"/methods/releases/{rel.id}/diff",
            headers=_human_headers(human_jwt, who.org),
        )
        assert diff_resp.status_code == 200, diff_resp.text
        cb = diff_resp.json()["context_budget"]
        assert cb is not None
        assert cb["startup_ceiling_chars"] == 300
        assert cb["candidate"]["startup_total_chars"] > 0
        assert cb["baseline"] is None
        assert cb["startup_delta_chars"] == cb["candidate"]["startup_total_chars"]
        assert cb["exceeds_ceiling"] is False

        # Human lowers ceiling -> activating the previously built release is rejected as stale.
        lower = await c.put(
            "/methods/budget",
            headers=_human_headers(human_jwt, who.org),
            json={"startup_ceiling_chars": 200, "event_ceiling_chars": 500},
        )
        assert lower.status_code == 200, lower.text
        if cb["candidate"]["startup_total_chars"] <= 200:
            st = await c.put(
                "/methods/startup-text",
                headers=_human_headers(human_jwt, who.org),
                json={"startup_text": "S" * 180},
            )
            assert st.status_code == 200, st.text

    async with who.session() as s:
        with pytest.raises(UnprocessableError) as stale_exc:
            await methods.activate(
                s,
                org_id=who.org,
                actor_id=who.user,
                release_id=rel.id,
                manifest_sha256=rel.manifest_sha256,
                replaces=None,
            )
    assert stale_exc.value.code is MessageCode.METHODS_CONTEXT_CEILING_EXCEEDED


async def test_startup_text_update_validates_active_release_and_renders() -> None:
    from mycelium_api.app import create_app

    get_settings.cache_clear()
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        who, human_jwt = await _signup_http(c)
        project = await make_project(who, "StartupProj")
        note = await make_note(who, project, "Rule.\n")
        lock = await lock_of(who, {"R.md": note}, "StartupProj")
        bundle = _schema4_bundle(
            units=[_unit("A-01", "Always write clear regression tests for every fix.")]
        )

        async with who.session("mcp_token", "t") as s:
            rel = await methods.build(
                s,
                org_id=who.org,
                actor_id=who.user,
                project_id=project,
                uploaded=_v4_upload(lock, bundle, version="1.0.0"),
            )
        async with who.session() as s:
            await methods.activate(
                s,
                org_id=who.org,
                actor_id=who.user,
                release_id=rel.id,
                manifest_sha256=rel.manifest_sha256,
                replaces=None,
            )

        # Duplicate sentence with active release is refused!
        dup = await c.put(
            "/methods/startup-text",
            headers=_human_headers(human_jwt, who.org),
            json={"startup_text": "Always write clear regression tests for every fix."},
        )
        assert dup.status_code == 422, dup.text
        assert dup.json()["code"] == "methods.duplicate_sentence"

        # Clean startup text update succeeds and is reflected in ADR-0127 startup_context.
        ok = await c.put(
            "/methods/startup-text",
            headers=_human_headers(human_jwt, who.org),
            json={"startup_text": "Custom workspace startup guidance."},
        )
        assert ok.status_code == 200, ok.text

    async with who.session() as s:
        sc = await startup_context.for_project(
            s,
            org_id=who.org,
            actor_id=who.user,
            scopes=frozenset({"tasks:read"}),
            project="StartupProj",
            role=startup_context.StartRole.implement,
        )
    assert "Custom workspace startup guidance." in sc.text


async def test_agent_cannot_call_update_budget_service() -> None:
    who = await signup()
    async with who.session("mcp_token", "t") as s:
        with pytest.raises(ForbiddenError) as exc_info:
            await budget_svc.update_budget(
                s,
                org_id=who.org,
                actor_id=who.user,
                startup_ceiling_chars=1000,
                event_ceiling_chars=1000,
            )
    assert exc_info.value.code is MessageCode.AGENT_PERSON_ONLY


async def test_schema_above_4_is_refused() -> None:
    who = await signup()
    project = await make_project(who, "FutureSchema")
    note = await make_note(who, project, "Rule.\n")
    lock = await lock_of(who, {"R.md": note}, "FutureSchema")
    held = upload_of(lock, "1.0.0")
    rel = json.loads(held["release.json"].data)
    rel["bundle"]["schema"] = 99
    held["release.json"] = Content(json.dumps(rel).encode())
    async with who.session("mcp_token", "t") as s:
        with pytest.raises(UnprocessableError) as exc_info:
            await methods.build(
                s,
                org_id=who.org,
                actor_id=who.user,
                project_id=project,
                uploaded=held,
            )
    assert exc_info.value.code is MessageCode.METHODS_FILE_INVALID


def test_wrapped_prose_na_and_distinct_stack_groups_do_not_false_positive() -> None:
    # Hard-wrapped paragraphs join cleanly before splitting; n/a disclaimers
    # and generic lead-in labels are skipped.
    wrapped = "This is a single\nlong sentence wrapped\nacross three lines.\n\nn/a: not used here."
    assert budget_svc.extract_sentences(wrapped) == [
        "this is a single long sentence wrapped across three lines"
    ]
    assert budget_svc.extract_sentences("The binding for the rule. Concrete action follows.") == [
        "concrete action follows"
    ]

    # Distinct stack:* groups sharing a framing sentence are allowed.
    tags = [
        {"id": "register:sw", "kind": "register", "name": "sw", "label": "SW", "needs_one_of": []},
        {
            "id": "stack:py",
            "kind": "stack",
            "name": "py",
            "label": "Python",
            "needs_one_of": ["register:sw"],
        },
        {
            "id": "stack:rs",
            "kind": "stack",
            "name": "rs",
            "label": "Rust",
            "needs_one_of": ["register:sw"],
        },
    ]
    data = _schema4_bundle(units=[], tags=tags)
    data["groups"] = [
        {
            "id": "stack:py",
            "name": "Python",
            "family": "bindings",
            "heads": {"first": "h_first", "more": "h_more", "again": "h_again"},
            "separator": "\n\n",
            "units": [
                _unit(
                    "py/T-1",
                    "The gate is a pytest fixture module and does not carry across. Use pytest.",
                    when=[["register:sw", "stack:py"]],
                    on=["calls_settled"],
                )
            ],
        },
        {
            "id": "stack:rs",
            "name": "Rust",
            "family": "bindings",
            "heads": {"first": "h_first", "more": "h_more", "again": "h_again"},
            "separator": "\n\n",
            "units": [
                _unit(
                    "rs/T-1",
                    "The gate is a pytest fixture module and does not carry across. Use cargo.",
                    when=[["register:sw", "stack:rs"]],
                    on=["calls_settled"],
                )
            ],
        },
    ]
    measured = budget_svc.validate_bundle_budget(
        json.dumps(data).encode(),
        server_startup_text="",
        startup_ceiling_chars=5000,
        event_ceiling_chars=5000,
        max_combinations=1024,
    )
    assert measured.duplicates == []


def test_three_registers_with_many_facets_and_stacks_stay_bounded() -> None:
    tags = [
        {
            "id": f"register:r{i}",
            "kind": "register",
            "name": f"r{i}",
            "label": f"R{i}",
            "needs_one_of": [],
        }
        for i in range(3)
    ]
    tags += [
        {
            "id": f"facet:f{i}",
            "kind": "facet",
            "name": f"f{i}",
            "label": f"F{i}",
            "needs_one_of": ["register:r0"],
        }
        for i in range(19)
    ]
    tags += [
        {
            "id": f"stack:s{i}",
            "kind": "stack",
            "name": f"s{i}",
            "label": f"S{i}",
            "needs_one_of": ["register:r0"],
        }
        for i in range(6)
    ]
    data = _schema4_bundle(
        units=[
            _unit(
                "U-01",
                "Keep modules cohesive and easy to reason about.",
                when=[["register:r0"]],
            )
        ],
        tags=tags,
    )
    data["groups"][0]["id"] = "register:r0"
    measured = budget_svc.measure_bundle(json.dumps(data).encode(), max_combinations=1024)
    assert measured.combinations_checked < 1024
    assert measured.startup_methods_chars > 0
