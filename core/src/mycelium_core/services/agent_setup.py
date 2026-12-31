"""Server-side setup plan for bootstrapping the public methods kit per host.

Returns the authoritative server build identity (the same source as
``/api/buildinfo``), the matching release archive reference and SHA-256 when
configured, host-specific idempotent plugin install/uninstall commands, and the
trusted bootstrap boundary separating the public kit from a personal methods
release. Never writes to global user instruction files and never falls back
silently from an unknown host to another host.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field

from agent_harness_adapters.vocabulary import HostId
from mycelium_core.build_identity import build_identity
from mycelium_core.config import get_settings
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode

_RELEASE_TAG_RE = re.compile(r"^\d+\.\d+\.\d+$")

#: Path prefixes reserved for the trusted public kit bootstrap, verifier,
#: credentials, and host hook configuration. A personal methods release archive
#: (or lock) must never contain a file under any of these prefixes.
RESERVED_BOOTSTRAP_PREFIXES: tuple[str, ...] = (
    ".claude/",
    ".codex/",
    ".gemini/",
    ".config/mycelium/",
    ".local/state/mycelium/",
    "mycelium_cli/",
    "agent_harness_adapters/",
)

TRUSTED_KIT_COMPONENTS: tuple[str, ...] = (
    "mycelium CLI (mycelium_cli) installed from the matching release tag",
    "agent-harness-adapters package installed alongside mycelium_cli",
    "host hook registration and reconciliation (mycelium_cli.plugin_state)",
    "integrity diagnostics (mycelium doctor)",
    "server build identity, release approval gate, and bootstrap boundary checks",
)

PERSONAL_RELEASE_COMPONENTS: tuple[str, ...] = (
    "method rule bundle, test cases, and lock file approved by digest",
    "files composed from the person's project notes referenced by the lock",
    "optional non-bootstrap helper files declared in the release manifest",
)

RESIDUAL_OS_LIMITATION: str = (
    "The kit verifier and any personal methods release execute under the same "
    "OS user account and therefore share filesystem authority. Server-side path "
    "reservations prevent a methods archive from directly overwriting kit "
    "bootstrap or host configuration paths, but cannot isolate a compromised "
    "executable running as the same OS user."
)


DigestStatus = Literal["verified", "unconfigured", "unavailable_dev_build"]


class HostSetupMeta(BaseModel):
    display_name: str
    settings_path: str
    requires_review: bool
    review_notice: str | None


HOST_SETUP_META: dict[HostId, HostSetupMeta] = {
    HostId.CLAUDE_CODE: HostSetupMeta(
        display_name="Claude Code",
        settings_path="~/.claude/settings.json",
        requires_review=False,
        review_notice=None,
    ),
    HostId.CODEX: HostSetupMeta(
        display_name="Codex",
        settings_path="~/.codex/hooks.json",
        requires_review=True,
        review_notice=(
            "Codex requires manual review before newly installed or updated hooks execute. "
            "Approve the registered hooks in Codex after running the install command."
        ),
    ),
    HostId.GEMINI_CLI: HostSetupMeta(
        display_name="Gemini CLI",
        settings_path="~/.gemini/settings.json",
        requires_review=False,
        review_notice=None,
    ),
    HostId.AGY: HostSetupMeta(
        display_name="Antigravity",
        settings_path="~/.gemini/config/hooks.json",
        requires_review=True,
        review_notice=(
            "Antigravity requires manual review before newly installed or updated hooks "
            "execute. Hooks remain installed-but-unreviewed until approved or enabled."
        ),
    ),
}


class ServerIdentityOut(BaseModel):
    version: str
    git_sha: str
    git_sha_short: str
    built_at: str
    is_release_tag: bool


class KitArtifactOut(BaseModel):
    release_tag: str | None
    repository: str
    url: str | None
    sha256: str | None
    adapters_url: str | None
    adapters_sha256: str | None
    digest_status: DigestStatus


class TrustBoundaryOut(BaseModel):
    trusted_kit_components: list[str]
    personal_release_components: list[str]
    reserved_bootstrap_prefixes: list[str]
    residual_os_limitation: str


class CliInstallCommandsOut(BaseModel):
    linux_uv_install: str | None
    linux_pip_install: str | None
    macos_brew_install: str
    macos_brew_upgrade: str


class AgentSetupOut(BaseModel):
    host: HostId
    display_name: str
    settings_path: str
    server: ServerIdentityOut
    kit_artifact: KitArtifactOut
    cli_install: CliInstallCommandsOut
    install_commands: list[str]
    uninstall_commands: list[str]
    doctor_command: str
    requires_review: bool
    review_notice: str | None
    writes_global_instructions: bool = Field(
        default=False,
        description="Always false: kit setup never modifies CLAUDE.md, AGENTS.md, or GEMINI.md.",
    )
    trust_boundary: TrustBoundaryOut


def resolve_host(host: str) -> HostId:
    """Validate ``host`` strictly against the closed :class:`HostId` enum.

    Never falls back to another host on unknown, empty, or wrongly cased input.
    """
    try:
        return HostId(host)
    except ValueError as exc:
        supported = ", ".join(h.value for h in HostId)
        raise UnprocessableError(
            MessageCode.METHODS_HOST_UNSUPPORTED,
            host=host,
            supported=supported,
        ) from exc


def refuse_reserved_bootstrap_paths(paths: Iterable[str]) -> None:
    """Refuse any path targeting the trusted public kit bootstrap boundary."""
    for path in sorted(paths):
        lower = path.lower()
        for prefix in RESERVED_BOOTSTRAP_PREFIXES:
            if lower.startswith(prefix) or lower == prefix.rstrip("/"):
                raise UnprocessableError(
                    MessageCode.METHODS_BOOTSTRAP_PATH_RESERVED,
                    path=path,
                )


def build_agent_setup(host: str) -> AgentSetupOut:
    """Build the deterministic setup plan for ``host``."""
    host_id = resolve_host(host)
    meta = HOST_SETUP_META[host_id]
    ident = build_identity()
    settings = get_settings()

    is_release_tag = bool(_RELEASE_TAG_RE.match(ident.version))
    release_tag = ident.version if is_release_tag else None
    repo = settings.kit_release_repo

    if settings.kit_artifact_url is not None:
        url: str | None = settings.kit_artifact_url
    elif release_tag is not None:
        url = f"https://github.com/{repo}/releases/download/{release_tag}/mycelium_cli-{release_tag}.tar.gz"
    else:
        url = None

    if settings.kit_adapters_artifact_url is not None:
        adapters_url: str | None = settings.kit_adapters_artifact_url
    elif release_tag is not None:
        adapters_url = (
            f"https://github.com/{repo}/releases/download/{release_tag}/"
            f"agent_harness_adapters-{release_tag}.tar.gz"
        )
    else:
        adapters_url = None

    sha256 = (settings.kit_artifact_sha256 or "").strip() or None
    adapters_sha256 = (settings.kit_adapters_artifact_sha256 or "").strip() or None
    if url is not None and sha256:
        digest_status: DigestStatus = "verified"
    elif not is_release_tag:
        digest_status = "unavailable_dev_build"
    else:
        digest_status = "unconfigured"

    if url is not None and adapters_url is not None:
        linux_uv_install: str | None = (
            f"uv tool install --upgrade --python 3.12 --with {adapters_url} {url}"
        )
        linux_pip_install: str | None = (
            "python3 -m venv ~/.local/share/mycelium-cli && "
            f"~/.local/share/mycelium-cli/bin/pip install --upgrade {adapters_url} {url}"
        )
    else:
        linux_uv_install = None
        linux_pip_install = None

    return AgentSetupOut(
        host=host_id,
        display_name=meta.display_name,
        settings_path=meta.settings_path,
        server=ServerIdentityOut(
            version=ident.version,
            git_sha=ident.git_sha,
            git_sha_short=ident.git_sha[:9] if ident.git_sha else "",
            built_at=ident.built_at,
            is_release_tag=is_release_tag,
        ),
        kit_artifact=KitArtifactOut(
            release_tag=release_tag,
            repository=repo,
            url=url,
            sha256=sha256,
            adapters_url=adapters_url,
            adapters_sha256=adapters_sha256,
            digest_status=digest_status,
        ),
        cli_install=CliInstallCommandsOut(
            linux_uv_install=linux_uv_install,
            linux_pip_install=linux_pip_install,
            macos_brew_install="brew install angleto/mycelium/mycelium-cli",
            macos_brew_upgrade="brew update && brew upgrade angleto/mycelium/mycelium-cli",
        ),
        install_commands=[f"mycelium session install-hooks --host {host_id.value} --apply"],
        uninstall_commands=[f"mycelium session uninstall-hooks --host {host_id.value} --apply"],
        doctor_command="mycelium doctor",
        requires_review=meta.requires_review,
        review_notice=meta.review_notice,
        writes_global_instructions=False,
        trust_boundary=TrustBoundaryOut(
            trusted_kit_components=list(TRUSTED_KIT_COMPONENTS),
            personal_release_components=list(PERSONAL_RELEASE_COMPONENTS),
            reserved_bootstrap_prefixes=list(RESERVED_BOOTSTRAP_PREFIXES),
            residual_os_limitation=RESIDUAL_OS_LIMITATION,
        ),
    )


__all__ = [
    "HOST_SETUP_META",
    "PERSONAL_RELEASE_COMPONENTS",
    "RESERVED_BOOTSTRAP_PREFIXES",
    "RESIDUAL_OS_LIMITATION",
    "TRUSTED_KIT_COMPONENTS",
    "AgentSetupOut",
    "CliInstallCommandsOut",
    "DigestStatus",
    "HostSetupMeta",
    "KitArtifactOut",
    "ServerIdentityOut",
    "TrustBoundaryOut",
    "build_agent_setup",
    "refuse_reserved_bootstrap_paths",
    "resolve_host",
]
