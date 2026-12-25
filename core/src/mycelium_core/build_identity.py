"""Which build of Mycelium this process is.

The release build bakes the identity into every image as environment variables
(``MYCELIUM_VERSION``, ``MYCELIUM_GIT_SHA``, ``MYCELIUM_BUILD_AT``: build-args of
the Dockerfiles). This is the one place that reads them: ``/api/buildinfo`` and
the MCP ``ping`` both answer what it says, so they cannot name two versions of
one build. No package carries a version constant to answer instead: one was
``0.0.0`` in every release, and that is what ``ping`` said (task b847a6e8).
"""

from __future__ import annotations

import os
from dataclasses import dataclass

#: What an image built without an identity calls itself (the default of the
#: Dockerfiles' build-arg), and what a process outside an image does.
UNVERSIONED = "dev"


@dataclass(frozen=True, slots=True)
class BuildIdentity:
    """As the build was given it, verbatim: a tree with uncommitted changes
    says so in its version, where ``git describe --dirty`` puts it."""

    version: str
    git_sha: str
    built_at: str

    @property
    def known(self) -> bool:
        return self.version != UNVERSIONED or bool(self.git_sha)

    def sentence(self) -> str:
        """The identity in one line, for a caller that reads text."""
        if not self.known:
            return "mycelium, unknown build: no version or commit was given to it"
        return (
            f"mycelium {self.version}, commit {self.git_sha or 'unknown'}, "
            f"built {self.built_at or 'at an unknown time'}"
        )


def build_identity() -> BuildIdentity:
    """Read at the call and not at import, so it is what the process was
    started with whatever imported this first."""
    return BuildIdentity(
        version=os.environ.get("MYCELIUM_VERSION") or UNVERSIONED,
        git_sha=os.environ.get("MYCELIUM_GIT_SHA") or "",
        built_at=os.environ.get("MYCELIUM_BUILD_AT") or "",
    )
