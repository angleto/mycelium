"""What a hook asks of whoever delivers a person's methods (docs/adr/0134,
decision 5): the shape it has to have, and nothing of what it decides.

Who implements it is found by the hook as a module by its name, so a machine
without one observes and nothing else."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from agent_harness_adapters.adapter import DeliveringHost
from agent_harness_adapters.delivery import Event, Output, Reader, ToolKind


class DelivererTimeout(BaseException):
    """Its time is up. Raised inside :meth:`Deliverer.run` wherever it is, and
    no ``Exception``, so that no ``except Exception`` on the way keeps it."""


class Run(Protocol):
    """One process that was asked what it has to say."""

    @property
    def outputs(self) -> Sequence[Output]:
        """At most one text of each kind the event carries."""

    @property
    def unopened(self) -> bool:
        """The copy of this reader's start that opens its session was found
        stopped, and whoever asks now is to make it good with
        :meth:`Deliverer.queue`. Said to one process and not to the next
        ones, until that has had the time of a hook to do it."""

    def written(self) -> None:
        """The host has the outputs. Nothing here may wait: a host that stops
        a process at its time limit drops what it had already printed."""


class Deliverer(Protocol):
    @property
    def refusable(self) -> frozenset[ToolKind]:
        """The kinds of tool a call may be refused for. Asked when hooks are
        installed, with :meth:`delivers`: a kind that is new since then waits
        for the hooks to be installed again."""

    def delivers(self) -> bool:
        """The hooks of this machine are to be delivering ones. Asked when
        they are installed and checked, never at an event: an installed hook
        says by its option that it delivers."""

    def ready(self) -> bool:
        """There may be something to say: methods, or a text somebody left in
        the queue. Asked at every event of a hook that delivers, so it costs a
        look at a file."""

    def run(self, events: tuple[Event, ...], host: DeliveringHost, *, copy: int | None) -> Run:
        """What this process says. ``events`` are of one reader and one
        moment; ``copy`` is the number of one of the processes that empty the
        queue at a start, None at any other event."""

    def opening(self, event: Event) -> Run:
        """The process of a start that opens the session, which says what the
        hub has for it and takes nothing from the queue: an entry in the
        ledger, and no outputs."""

    def queue(self, reader: Reader, text: str, source: str) -> None:
        """Owe a text to a reader, to go with the next event that adds to its
        context. ``source`` names whose it is: a newer one takes the place of
        an older one of the same source still owed."""

    def refresh_due(self) -> bool:
        """It is time to ask the hub what is active. Asked last, once the text
        is out, and whether or not :meth:`ready`."""

    def refresh(self) -> None:
        """Ask it, in a process nobody waits for."""
