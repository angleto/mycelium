"""Policy guard: Mycelium images and manifests must never ship proprietary
Claude Code binaries or ``claude-agent-sdk`` (task c0010da1).

Anthropic's commercial terms direct Claude Agent SDK usage to API keys while
permitting the unmodified ``claude`` binary on the person's own machine with
their subscription, and the ``claude-agent-sdk`` wheel bundles the proprietary
Claude Code binary (139-149 MB). Mycelium therefore never bundles either one
in its container images or Python/JS dependency manifests, nor does it depend
on third-party hook-normalizer packages or LiteLLM.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN_PACKAGES = (
    "claude-agent-sdk",
    "claude_agent_sdk",
    "claude-agent-acp",
    "@anthropic-ai/claude-code",
    "agentseam",
    "openhook",
    "agenthooksprotocol",
    "litellm",
)

FORBIDDEN_DOCKER_PATTERNS = (
    re.compile(r"claude-agent-sdk", re.IGNORECASE),
    re.compile(r"claude-agent-acp", re.IGNORECASE),
    re.compile(r"@anthropic-ai/claude-code", re.IGNORECASE),
    re.compile(r"claude\.ai/install", re.IGNORECASE),
    re.compile(r"\b(?:COPY|ADD)\b[^\n]*\bclaude\b"),
)


def _manifests() -> list[Path]:
    paths: list[Path] = []
    for rel in (
        "pyproject.toml",
        "uv.lock",
        "agent-harness-adapters/pyproject.toml",
        "core/pyproject.toml",
        "api/pyproject.toml",
        "mcp/pyproject.toml",
        "worker/pyproject.toml",
        "cli/pyproject.toml",
        "sdi-inbound/pyproject.toml",
        "web/package.json",
        "extension/package.json",
    ):
        p = ROOT / rel
        if p.exists():
            paths.append(p)
    return paths


def test_no_manifest_or_lockfile_pulls_claude_sdk_or_forbidden_hook_libs() -> None:
    manifests = _manifests()
    assert manifests, "expected repository dependency manifests"
    for path in manifests:
        text = path.read_text(encoding="utf-8")
        for forbidden in FORBIDDEN_PACKAGES:
            assert forbidden not in text, (
                f"{path.relative_to(ROOT)} references forbidden {forbidden!r}"
            )


def test_no_dockerfile_installs_claude_agent_sdk_or_claude_binary() -> None:
    dockerfiles = sorted((ROOT / "docker").glob("*.Dockerfile"))
    assert dockerfiles, "expected Dockerfiles under docker/"
    for df in dockerfiles:
        text = df.read_text(encoding="utf-8")
        for pattern in FORBIDDEN_DOCKER_PATTERNS:
            assert pattern.search(text) is None, (
                f"{df.relative_to(ROOT)} matched forbidden pattern {pattern.pattern!r}"
            )


def test_runtime_environment_does_not_have_claude_agent_sdk_installed() -> None:
    assert importlib.util.find_spec("claude_agent_sdk") is None
