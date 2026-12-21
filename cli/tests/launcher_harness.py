"""The terminal a launcher test runs ``mycelium claude`` in, and the
stand-in ``claude`` it starts (docs/adr/0119 section 5). Shared by
test_launcher.py and test_reset_boundary.py.

The launcher runs as a real process on a real pty the test owns, the way a
terminal emulator runs it. ``claude`` is the stand-in, put first on PATH: as
the session it echoes the lines it reads into a log and exits on ``quit N``;
as ``claude agents --json`` it prints a registry the test writes
(``agents.json`` beside it), so the launcher's idle check parses what Claude
Code prints. A registry entry whose ``sessionId`` is ``@conversation`` names
the conversation the session is in now (``conversation`` beside it, which a
test writes when it sets up a reset), as Claude Code's registry names the
session's current conversation. ``agents.seq.json``, when a test writes
one, is a list of registries answered one per call before ``agents.json``
is again: what the session became between two questions.
"""

from __future__ import annotations

import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

FAKE_CLAUDE = r"""#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
if sys.argv[1:2] == ["agents"]:
    listed = open(os.path.join(here, "agents.json")).read()
    seq = os.path.join(here, "agents.seq.json")
    if os.path.exists(seq):
        # A script of answers, one per call, then agents.json again.
        answers = json.load(open(seq))
        if answers:
            listed = json.dumps(answers.pop(0))
            json.dump(answers, open(seq, "w"))
    current = os.path.join(here, "conversation")
    if os.path.exists(current):
        listed = listed.replace("@conversation", open(current).read())
    sys.stdout.write(listed)
    sys.exit(0)
open(os.path.join(here, "child.pid"), "w").write(str(os.getpid()))
log = open(os.path.join(here, "child.log"), "a", buffering=1)
log.write("env " + os.environ.get("MYCELIUM_LAUNCHER", "") + "\n")
sys.stdout.write("ready\n"); sys.stdout.flush()
for line in sys.stdin:
    line = line.rstrip("\n")
    log.write("line " + line + "\n")
    if line.startswith("quit"):
        sys.exit(int(line.split()[1]))
"""


class Terminal:
    """The launcher on a pty this test owns: what a terminal emulator does."""

    def __init__(self, world: Path) -> None:
        self.world = world
        #: When the terminal opened: the default start of the turn a test's
        #: reset is decided at, before anything the test types.
        self.started = time.time()
        #: The resets a test set up, by the label it gave them.
        self.resets: dict[str, Any] = {}
        self.master, slave = pty.openpty()
        self.proc = subprocess.Popen(  # this interpreter and this module, literal arguments
            [sys.executable, "-m", "mycelium_cli.launcher"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            env=dict(os.environ),
            cwd=str(world.parent),
        )
        os.close(slave)
        self.seen = b""
        self.wait_for(b"ready")

    def read(self, seconds: float = 0.2) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            r, _, _ = select.select([self.master], [], [], 0.05)
            if r:
                try:
                    self.seen += os.read(self.master, 4096)
                except OSError:
                    return

    def wait_for(self, what: bytes, seconds: float = 10.0) -> None:
        end = time.monotonic() + seconds
        while what not in self.seen and time.monotonic() < end:
            self.read(0.1)
        assert what in self.seen, self.seen[-400:]

    def type(self, data: bytes) -> None:
        os.write(self.master, data)

    @property
    def child_pid(self) -> int:
        return int((self.world / "child.pid").read_text(encoding="utf-8"))

    def log(self) -> str:
        p = self.world / "child.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def launcher_dir(self) -> str:
        for line in self.log().splitlines():
            if line.startswith("env "):
                return line[4:]
        raise AssertionError("the session was not told where its launcher is")

    def close(self) -> None:
        """SIGTERM, which the launcher passes to the session and then exits
        on, removing its directory, as a terminal closing would."""
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc.wait()
        os.close(self.master)
