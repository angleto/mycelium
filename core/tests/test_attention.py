"""The attention order Oggi, the sessions page and the badge share (task
dae41bb8): which group a waiting session belongs to, and the key that
orders rows inside a group. Pure functions, so tested without a database."""

from __future__ import annotations

import datetime as dt

import pytest

from mycelium_core.i18n import _CATALOG, MessageCode
from mycelium_core.services.attention import (
    GROUP_ORDER,
    AttentionGroup,
    order_key,
    session_group,
)

T0 = dt.datetime(2026, 12, 13, 9, 0, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("blocked", "successor_waiting", "asks", "group"),
    [
        (True, False, False, AttentionGroup.ASKS_YOU),
        (False, True, False, AttentionGroup.ASKS_YOU),
        (False, False, True, AttentionGroup.ASKS_YOU),
        # A turn that ended without a question waits for nobody: it is not
        # what the badge counts.
        (False, False, False, AttentionGroup.FINISHED_UNSEEN),
    ],
)
def test_a_session_asks_only_when_it_is_blocked_waits_or_ends_on_a_question(
    blocked: bool, successor_waiting: bool, asks: bool, group: AttentionGroup
) -> None:
    assert session_group(blocked=blocked, successor_waiting=successor_waiting, asks=asks) is group


def test_the_groups_come_in_the_order_the_person_acts_on_them() -> None:
    assert [g.value for g in GROUP_ORDER] == [
        "asks_you",
        "addressed_to_you",
        "finished_unseen",
        "agenda",
    ]


def test_inside_a_group_blocked_comes_first_then_who_waited_longest() -> None:
    rows = {
        "recent blocked": order_key(
            AttentionGroup.ASKS_YOU, blocked=True, since=T0 + dt.timedelta(hours=2)
        ),
        "old asking": order_key(AttentionGroup.ASKS_YOU, blocked=False, since=T0),
        "new asking": order_key(
            AttentionGroup.ASKS_YOU, blocked=False, since=T0 + dt.timedelta(hours=1)
        ),
        "older finished": order_key(
            AttentionGroup.FINISHED_UNSEEN, blocked=False, since=T0 - dt.timedelta(days=1)
        ),
    }
    assert sorted(rows, key=rows.__getitem__) == [
        "recent blocked",
        "old asking",
        "new asking",
        "older finished",
    ]


def test_every_word_of_oggi_is_translated() -> None:
    """The Italian catalogue may be partial elsewhere; Oggi's words are not:
    a person who chose Italian reads none of them in English."""
    today = [c for c in MessageCode if c.name.startswith("TODAY_")]
    assert today, "the probe must find the TODAY_ codes it checks"
    assert [c.name for c in today if c not in _CATALOG["it"]] == []
