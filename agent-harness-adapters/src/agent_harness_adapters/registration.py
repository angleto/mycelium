"""Which entries make a host's hooks deliver (docs/adr/0134, decisions 4 and
5): one process for an event, and at a start as many as its texts need.

What is decided here is the same on every host, and is read from what the
host's adapter declares. The adapter puts each entry in its host's form, with
the entries that only observe beside them."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from typing import NamedTuple

from agent_harness_adapters.delivery import EventKind, HostDelivery, OutputKind, ToolKind

#: How long the host lets a delivering hook run. Chosen, not measured: three
#: times what the process gives its deliverer, so that a slow one is stopped by
#: its own clock and can still report.
DELIVERING_S = 30
#: And the one that opens the session, which asks the server twice.
OPENING_S = 10


class Delivering(NamedTuple):
    """That hooks deliver, and how an entry is asked to in the caller's own
    spelling."""

    #: The option that asks an entry to deliver; the other processes of a start
    #: have a number after it.
    option: str
    #: The option that tells an entry its event, with the event after it, for a
    #: host whose payload may not name it.
    event_option: str
    #: The kinds of tool a call may be refused for.
    refusable: Collection[ToolKind] = ()


class Entry(NamedTuple):
    """One entry the session waits for."""

    event: str
    options: tuple[str, ...]
    timeout_s: int
    #: The tools it runs for; None at an event that has none, or for all.
    tools: tuple[str, ...] | None = None
    #: It opens the session, as the entry of a host that only observes does.
    opens: bool = False


def entries(delivery: HostDelivery, delivering: Delivering, *, opening: str) -> Iterator[Entry]:
    """The entries of a host whose session begins at its event ``opening``.

    A call that is asked has one only for the tools it may be refused for and
    for the shell, whose files are looked at before the command runs: one for
    every tool would be a process more at each call, and a session waits for
    each."""
    for name, event in delivery.events.items():
        if OutputKind.START_CONTEXT in event.carries:
            copies = delivery.start_copies
            count = copies.session if name == opening else copies.subagent
            if name == opening:
                yield Entry(name, (delivering.option,), OPENING_S, opens=True)
            for n in range(1, count + 1):
                yield Entry(name, (delivering.option, str(n)), DELIVERING_S)
        elif EventKind.CALL_ASKED in event.kinds:
            tools = delivery.tools_of({ToolKind.SHELL, *delivering.refusable})
            yield Entry(name, (delivering.option,), DELIVERING_S, tools=tuple(sorted(tools)))
        else:
            yield Entry(name, (delivering.option,), DELIVERING_S)
