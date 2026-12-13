"""The attention order: what waits for a person, in the order they act on it
(task dae41bb8, design note 72a47a07 part 1 section 5.1).

One implementation, read by every surface that orders what waits for a
person: the sessions page (``sessions.list``), the Oggi view
(``attention.today``) and the badge in the web's top bar, which counts the
first group only. Before it, ``agent_sessions._group`` put "the agent asks
you something" and "the agent finished" in one group, ``needs_you``, and the
badge counted both: measured on 2026-12-13 it said 14 while 4 sessions asked
something and 0 were blocked.

The groups, top to bottom:

1. ``asks_you``: something cannot go on, or asks, until the person answers.
   A session blocked on a prompt (a permission, or a typed question), a
   successor session no prompt has reached yet, a session whose finished
   turn ends with a question; an open escalation; a reserved act waiting for
   confirmation; a round only a person may close.
2. ``addressed_to_you``: put in the person's hands, without anything being
   stuck on it: a comment assigned to them, a handoff or an offer for them,
   a task assigned to them recently, a proposal of the garden.
3. ``finished_unseen``: done, and not read yet: a session whose turn ended
   without asking, the sessions open with no turn at all (one row for all of
   them), a note whose work is all closed.
4. ``agenda``: what today's calendar holds.

Inside a group, blocked first, then whoever has waited longest. The rule
existed for the sessions before this module (``agent_sessions._sort_key``,
with its reason: a blocked session cannot go on at all, a finished one only
waits for more) and is kept, extended to every kind of row.

What "asks" means is a heuristic, not a fact the agent declared: a question
mark that ends a sentence in the last paragraph of the turn
(``session_excerpt``). The person's own standing instructions ask their
agents to close a turn with an explicit question, so the heuristic follows
their practice; it does not tell a rhetorical question from a real one. The
typed decisions of task 42136213 replace it, and nothing else in this module
changes when they do.
"""

from __future__ import annotations

import datetime as dt
import enum


class AttentionGroup(enum.StrEnum):
    """The four groups, declared in the order they are read."""

    ASKS_YOU = "asks_you"
    ADDRESSED_TO_YOU = "addressed_to_you"
    FINISHED_UNSEEN = "finished_unseen"
    AGENDA = "agenda"


#: The groups in reading order: the enum's own order, named so a reader of a
#: sort key does not have to know that enums iterate in declaration order.
GROUP_ORDER: tuple[AttentionGroup, ...] = tuple(AttentionGroup)


def session_group(
    *,
    blocked: bool,
    successor_waiting: bool,
    asks: bool,
) -> AttentionGroup:
    """The group of a session that waits for the person (its attention is
    ``blocked`` or ``your_turn``, and the person has not seen its last turn).

    ``successor_waiting`` is a session started by a reset whose launcher
    could not type its first prompt (docs/adr/0119): like a blocked one, it
    cannot do anything until the person writes to it. ``asks`` is the
    excerpt's heuristic on the last turn's answer; a session with no turn at
    all asks nothing."""
    if blocked or successor_waiting or asks:
        return AttentionGroup.ASKS_YOU
    return AttentionGroup.FINISHED_UNSEEN


def order_key(
    group: AttentionGroup, *, blocked: bool, since: dt.datetime
) -> tuple[int, int, float]:
    """The sort key of a row that waits for the person: its group, then
    blocked before anything else in it, then the oldest wait first."""
    return (GROUP_ORDER.index(group), 0 if blocked else 1, since.timestamp())
