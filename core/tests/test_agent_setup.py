"""Tests for ``agent_setup(host)`` and the trusted kit bootstrap boundary (task 974510c4)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import pytest
from httpx import ASGITransport, AsyncClient
from tests_helpers import as_agent
from tests_methods import (
    lock_of,
    make_note,
    make_project,
    sha256_of,
    signup,
    upload_of,
)

from agent_harness_adapters.vocabulary import HostId
from mycelium_core.archive import Content
from mycelium_core.config import get_settings
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import agent_setup as svc
from mycelium_core.services import agent_tokens, methods

_BUILD_VARS = (
    "MYCELIUM_VERSION",
    "MYCELIUM_GIT_SHA",
    "MYCELIUM_BUILD_AT",
    "MYCELIUM_KIT_RELEASE_REPO",
    "MYCELIUM_KIT_ARTIFACT_URL",
    "MYCELIUM_KIT_ARTIFACT_SHA256",
    "MYCELIUM_KIT_ADAPTERS_ARTIFACT_URL",
    "MYCELIUM_KIT_ADAPTERS_ARTIFACT_SHA256",
)


@pytest.fixture
def clean_setup_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for var in _BUILD_VARS:
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("host_id", list(HostId))
def test_accepts_every_supported_host(clean_setup_env: None, host_id: HostId) -> None:
    out = svc.build_agent_setup(host_id.value)
    assert out.host is host_id
    assert out.install_commands == [
        f"mycelium session install-hooks --host {host_id.value} --apply"
    ]
    assert out.uninstall_commands == [
        f"mycelium session uninstall-hooks --host {host_id.value} --apply"
    ]
    assert out.doctor_command == "mycelium doctor"
    assert out.writes_global_instructions is False


@pytest.mark.parametrize(
    "bad_host",
    ["", "vscode", "cursor", "claude", "CLAUDE_CODE", " claude_code ", "unknown"],
)
def test_refuses_unknown_host_without_fallback(clean_setup_env: None, bad_host: str) -> None:
    with pytest.raises(UnprocessableError) as exc_info:
        svc.build_agent_setup(bad_host)
    assert exc_info.value.code is MessageCode.METHODS_HOST_UNSUPPORTED
    assert bad_host in str(exc_info.value.params.get("host", ""))


async def test_tagged_release_matches_buildinfo_and_never_touches_global_instructions(
    clean_setup_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mycelium_api.app import create_app

    digest = "a" * 64
    adapters_digest = "b" * 64
    monkeypatch.setenv("MYCELIUM_VERSION", "2.8.0")
    monkeypatch.setenv("MYCELIUM_GIT_SHA", "1234567890abcdef" + "0" * 24)
    monkeypatch.setenv("MYCELIUM_BUILD_AT", "2026-12-31T12:00:00Z")
    monkeypatch.setenv("MYCELIUM_KIT_ARTIFACT_SHA256", digest)
    monkeypatch.setenv("MYCELIUM_KIT_ADAPTERS_ARTIFACT_SHA256", adapters_digest)
    get_settings.cache_clear()

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        buildinfo = (await c.get("/buildinfo")).json()

    out = svc.build_agent_setup("claude_code")
    assert out.server.version == buildinfo["version"] == "2.8.0"
    assert out.server.git_sha == buildinfo["git_sha"]
    assert out.server.built_at == buildinfo["built_at"]
    assert out.server.is_release_tag is True

    assert out.kit_artifact.release_tag == "2.8.0"
    assert out.kit_artifact.repository == "angleto/homebrew-mycelium"
    assert (
        out.kit_artifact.url
        == "https://github.com/angleto/homebrew-mycelium/releases/download/2.8.0/mycelium_cli-2.8.0.tar.gz"
    )
    assert out.kit_artifact.sha256 == digest
    assert (
        out.kit_artifact.adapters_url
        == "https://github.com/angleto/homebrew-mycelium/releases/download/2.8.0/"
        "agent_harness_adapters-2.8.0.tar.gz"
    )
    assert out.kit_artifact.adapters_sha256 == adapters_digest
    assert out.kit_artifact.digest_status == "verified"

    assert out.cli_install.linux_uv_install == (
        "uv tool install --upgrade --python 3.12 "
        "--with https://github.com/angleto/homebrew-mycelium/releases/download/2.8.0/"
        "agent_harness_adapters-2.8.0.tar.gz "
        "https://github.com/angleto/homebrew-mycelium/releases/download/2.8.0/"
        "mycelium_cli-2.8.0.tar.gz"
    )
    assert out.cli_install.linux_pip_install == (
        "python3 -m venv ~/.local/share/mycelium-cli && "
        "~/.local/share/mycelium-cli/bin/pip install --upgrade "
        "https://github.com/angleto/homebrew-mycelium/releases/download/2.8.0/"
        "agent_harness_adapters-2.8.0.tar.gz "
        "https://github.com/angleto/homebrew-mycelium/releases/download/2.8.0/"
        "mycelium_cli-2.8.0.tar.gz"
    )
    assert out.cli_install.macos_brew_install == "brew install angleto/mycelium/mycelium-cli"
    assert (
        out.cli_install.macos_brew_upgrade
        == "brew update && brew upgrade angleto/mycelium/mycelium-cli"
    )

    assert out.writes_global_instructions is False
    rendered = " ".join(
        [
            *out.install_commands,
            *out.uninstall_commands,
            out.doctor_command,
            out.cli_install.linux_uv_install,
            out.cli_install.linux_pip_install,
            out.cli_install.macos_brew_install,
            out.cli_install.macos_brew_upgrade,
            out.review_notice or "",
        ]
    )
    for forbidden in ("CLAUDE.md", "AGENTS.md", "GEMINI.md"):
        assert forbidden not in rendered


def test_tagged_release_without_sha256_is_unconfigured(
    clean_setup_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_VERSION", "2.8.0")
    monkeypatch.setenv("MYCELIUM_KIT_ARTIFACT_SHA256", "   ")
    monkeypatch.setenv("MYCELIUM_KIT_ADAPTERS_ARTIFACT_SHA256", "")
    get_settings.cache_clear()

    out = svc.build_agent_setup("gemini_cli")
    assert out.kit_artifact.release_tag == "2.8.0"
    assert out.kit_artifact.url is not None
    assert out.kit_artifact.sha256 is None
    assert out.kit_artifact.adapters_sha256 is None
    assert out.kit_artifact.digest_status == "unconfigured"


@pytest.mark.parametrize("version", ["dev", "2.7.1.dev15+g6d5d8e9ea"])
def test_dev_or_untagged_build_reports_unavailable(
    clean_setup_env: None, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    monkeypatch.setenv("MYCELIUM_VERSION", version)
    get_settings.cache_clear()

    out = svc.build_agent_setup("codex")
    assert out.server.is_release_tag is False
    assert out.kit_artifact.release_tag is None
    assert out.kit_artifact.url is None
    assert out.kit_artifact.adapters_url is None
    assert out.kit_artifact.digest_status == "unavailable_dev_build"
    assert out.cli_install.linux_uv_install is None
    assert out.cli_install.linux_pip_install is None
    assert out.cli_install.macos_brew_install == "brew install angleto/mycelium/mycelium-cli"
    assert (
        out.cli_install.macos_brew_upgrade
        == "brew update && brew upgrade angleto/mycelium/mycelium-cli"
    )


def test_deterministic_and_manual_review_flags(clean_setup_env: None) -> None:
    for host_id in HostId:
        first = svc.build_agent_setup(host_id.value).model_dump()
        second = svc.build_agent_setup(host_id.value).model_dump()
        assert first == second

    for review_host in (HostId.CODEX, HostId.AGY):
        out = svc.build_agent_setup(review_host.value)
        assert out.requires_review is True
        assert out.review_notice

    for direct_host in (HostId.CLAUDE_CODE, HostId.GEMINI_CLI):
        out = svc.build_agent_setup(direct_host.value)
        assert out.requires_review is False
        assert out.review_notice is None


def test_trust_boundary_metadata_and_reserved_prefixes(clean_setup_env: None) -> None:
    out = svc.build_agent_setup("agy")
    tb = out.trust_boundary
    assert tb.trusted_kit_components
    assert tb.personal_release_components
    assert set(tb.reserved_bootstrap_prefixes) == set(svc.RESERVED_BOOTSTRAP_PREFIXES)
    assert "same OS user" in tb.residual_os_limitation


_RESERVED_PATHS = (
    ".claude/settings.json",
    ".codex/hooks.json",
    ".gemini/config/hooks.json",
    ".config/mycelium/credentials.toml",
    ".local/state/mycelium/state.json",
    "mycelium_cli/plugin_state.py",
    "agent_harness_adapters/delivery.py",
    "MYCELIUM_CLI/plugin_state.py",
)


@pytest.mark.parametrize("bad_path", _RESERVED_PATHS)
def test_refuse_reserved_bootstrap_paths_and_lock(bad_path: str) -> None:
    with pytest.raises(UnprocessableError) as exc_info:
        svc.refuse_reserved_bootstrap_paths([bad_path])
    assert exc_info.value.code is MessageCode.METHODS_BOOTSTRAP_PATH_RESERVED

    fake_lock = json.dumps(
        {
            "format": 2,
            "project": "Methods",
            "files": {
                bad_path: {
                    "note": str(uuid.uuid4()),
                    "sha256": sha256_of("x"),
                    "parts": [
                        {
                            "id": str(uuid.uuid4()),
                            "version": 1,
                            "bytes": 1,
                            "sha256": sha256_of("x"),
                        }
                    ],
                }
            },
        }
    ).encode()
    with pytest.raises(UnprocessableError) as lock_exc:
        methods.read_lock(fake_lock)
    assert lock_exc.value.code is MessageCode.METHODS_BOOTSTRAP_PATH_RESERVED


@pytest.mark.parametrize(
    "bad_path",
    [".claude/settings.json", "mycelium_cli/plugin_state.py", "agent_harness_adapters/delivery.py"],
)
async def test_methods_build_refuses_reserved_bootstrap_path(bad_path: str) -> None:
    who = await signup()
    project = await make_project(who, "Methods")
    note = await make_note(who, project, "Rule body.\n")
    lock = await lock_of(who, {"rules/R.md": note}, "Methods")
    uploaded = upload_of(lock, "1.0.0", **{bad_path: "tamper"})
    async with who.session("mcp_token", "t") as s:
        with pytest.raises(UnprocessableError) as exc_info:
            await methods.build(
                s,
                org_id=who.org,
                actor_id=who.user,
                project_id=project,
                uploaded=uploaded,
            )
    assert exc_info.value.code is MessageCode.METHODS_BOOTSTRAP_PATH_RESERVED


async def test_methods_build_refuses_reserved_path_in_uploaded_archive_early() -> None:
    who = await signup()
    project = await make_project(who, "Methods")
    uploaded = {"MYCELIUM_CLI/override.py": Content(b"print('x')\n")}
    async with who.session("mcp_token", "t") as s:
        with pytest.raises(UnprocessableError) as exc_info:
            await methods.build(
                s,
                org_id=who.org,
                actor_id=who.user,
                project_id=project,
                uploaded=uploaded,
            )
    assert exc_info.value.code is MessageCode.METHODS_BOOTSTRAP_PATH_RESERVED


async def test_rest_and_mcp_agent_setup_are_meta_and_consistent(
    clean_setup_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mycelium_api.app import create_app
    from mycelium_mcp import scope_gate, tool_scopes
    from mycelium_mcp.gateway import execute_tool

    monkeypatch.setenv("MYCELIUM_VERSION", "2.8.0")
    monkeypatch.setenv("MYCELIUM_GIT_SHA", "fedcba9876543210" + "0" * 24)
    monkeypatch.setenv("MYCELIUM_BUILD_AT", "2026-12-31T12:30:00Z")
    monkeypatch.setenv("MYCELIUM_KIT_ARTIFACT_SHA256", "c" * 64)
    get_settings.cache_clear()

    assert tool_scopes.TOOL_SCOPES["agent_setup"] is None
    assert scope_gate.permits("agent_setup") is True

    who = await signup()
    async with who.session() as s:
        minted = await agent_tokens.mint(s, org_id=who.org, actor_id=who.user, name="setup-test")

    headers = {
        "Authorization": f"Bearer {minted.raw}",
        "X-Workspace-Id": str(who.org),
    }
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        buildinfo = (await c.get("/buildinfo")).json()
        ok = await c.get("/methods/agent-setup", params={"host": "agy"}, headers=headers)
        bad = await c.get("/methods/agent-setup", params={"host": "unknown"}, headers=headers)

    assert ok.status_code == 200, ok.text
    rest_payload = ok.json()
    assert rest_payload["server"]["version"] == buildinfo["version"]
    assert rest_payload["server"]["git_sha"] == buildinfo["git_sha"]
    assert rest_payload["server"]["built_at"] == buildinfo["built_at"]
    assert rest_payload["requires_review"] is True

    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "methods.host_unsupported"

    async with as_agent(minted.raw):
        mcp_payload = await execute_tool("agent_setup", {"host": "agy"})
    assert mcp_payload == rest_payload
