"""Asking this machine's deliverer what it has for a moment, and writing it
(docs/adr/0134, decision 5).

Who delivers is a module found by its name. A machine without one observes,
and a fault in one costs its text and never the session: it is logged here,
and whoever asked goes on as if there were none.
"""

from __future__ import annotations

import importlib
import json
import signal
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, NamedTuple

from agent_harness_adapters.adapter import AgentHostAdapter, DeliveringHost
from agent_harness_adapters.deliverer import DelivererTimeout
from agent_harness_adapters.delivery import Output, OutputKind
from agent_harness_adapters.discovery import ADAPTER_FAULTS
from agent_harness_adapters.files import Kept
from mycelium_cli.hook_state import log
from mycelium_cli.paths import state_file

if TYPE_CHECKING:
    from agent_harness_adapters.deliverer import Deliverer
    from agent_harness_adapters.delivery import Event

#: The module a deliverer is, and the name it has there.
MODULE = "mycelium_cli.deliverer"
NAME = "DELIVERER"

#: How long a deliverer may take before its process gives up on it. Chosen, not
#: measured on one (docs/adr/0134, decision 7): of 200 interpreters of 25 to
#: 207 ms of processor, on a machine with a load of 66 to 79 on 8 cores, none
#: took this long (median 1.2 s, longest 6.1). The host's own limit is three
#: times as much, so that it is never the host that stops it.
STOP_AFTER_S = 10.0

#: Whose the start text of an opening that was stopped is, in the queue: a
#: newer one takes its place.
START_SOURCE = "start"


#: What a deliverer costs its text with, and nothing else.
_FAULTS: tuple[type[BaseException], ...] = (*ADAPTER_FAULTS, DelivererTimeout)


class Handed(NamedTuple):
    """What came of asking."""

    #: The turn was told to go on, so it has not ended.
    end_refused: bool = False
    #: The copy that opens the session was stopped before its text arrived.
    unopened: bool = False


def hand_over(payload: dict[str, Any], adapter: AgentHostAdapter, *, copy: int | None) -> Handed:
    """Write what the deliverer has for this moment, first and in one piece.
    On a fault nothing is written and its entry stays open, which is how the
    next run knows."""
    with _logged():
        with _stopped_after(STOP_AFTER_S):
            deliverer, host, events = _asked(payload, adapter)
            if deliverer is None or host is None or not events:
                return Handed()
            run = deliverer.run(events, host, copy=copy)
            outputs = tuple(run.outputs)
        answer = host.answer(events[0], outputs)
        if answer is not None:
            sys.stdout.write(json.dumps(answer))
            sys.stdout.flush()
        run.written()
        return Handed(any(o.kind is OutputKind.REFUSE_END for o in outputs), run.unopened)
    return Handed()


def opening(payload: dict[str, Any], adapter: AgentHostAdapter) -> Callable[[], None] | None:
    """Leave word that this process opens a session, so that the next event
    knows if it was stopped, and return what says it was not; None when there
    is nobody to tell."""
    with _logged(), _stopped_after(STOP_AFTER_S):
        deliverer, _, events = _asked(payload, adapter)
        if deliverer is not None and events:
            return deliverer.opening(events[0]).written
    return None


def owe_start(payload: dict[str, Any], adapter: AgentHostAdapter, text: str) -> None:
    """Owe a session the text its opening did not hand over."""
    deliverer, _, events = _asked(payload, adapter)
    if deliverer is not None and events:
        deliverer.queue(events[0].reader, text, START_SOURCE)


def refuse_end(
    payload: dict[str, Any], adapter: AgentHostAdapter, text: str
) -> dict[str, Any] | None:
    """The answer that keeps a turn going, as the host reads it; None when
    this end is not one that can be refused. For whoever has a reason of its
    own to: no deliverer is asked."""
    if not isinstance(adapter, DeliveringHost):
        return None
    refusable = [e for e in adapter.events(payload) if OutputKind.REFUSE_END in e.carries]
    return (
        adapter.answer(refusable[0], [Output(OutputKind.REFUSE_END, text)]) if refusable else None
    )


def refresh_due() -> bool:
    with _logged():
        deliverer = find()
        return deliverer is not None and deliverer.refresh_due()
    return False


def refresh() -> None:
    if (deliverer := find()) is not None:
        deliverer.refresh()


def find() -> Deliverer | None:
    """This machine's deliverer; None when it has none. One that is there and
    does not load raises what it raises."""
    try:
        module = importlib.import_module(MODULE)
    except ModuleNotFoundError as exc:
        if exc.name != MODULE:
            raise
        return None
    deliverer: Deliverer = getattr(module, NAME)
    return deliverer


def _asked(
    payload: dict[str, Any], adapter: AgentHostAdapter
) -> tuple[Deliverer | None, DeliveringHost | None, tuple[Event, ...]]:
    """Who delivers and to what; no events when there is nothing to deliver
    from, or to."""
    deliverer = find()
    if deliverer is None or not isinstance(adapter, DeliveringHost) or not deliverer.ready():
        return None, None, ()
    keep = Kept(state_file("calls"))
    return deliverer, adapter, adapter.events(payload, keep=keep)


@contextmanager
def _logged() -> Iterator[None]:
    try:
        yield
    except _FAULTS as exc:
        # Deferred import: a silent event has nothing to trace.
        import traceback

        log(f"deliverer: {type(exc).__name__}: {exc}\n{traceback.format_exc(limit=-3)}")


@contextmanager
def _stopped_after(seconds: float) -> Iterator[None]:
    """Raise :class:`DelivererTimeout` in here once the time is up, wherever
    the process is: in a wait for a lock too, which the signal interrupts."""

    def stop(_signal: int, _frame: Any) -> None:
        raise DelivererTimeout(f"stopped after {seconds:g} s")

    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
