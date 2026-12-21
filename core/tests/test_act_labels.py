"""Every act a person can be asked to run has a short label in every locale
(task 5f5e8241).

The question, the message and the page name an act by its label, in the
person's language. They read the first line of the operation's docstring
before: English whatever the language, and cut where the source line ends
("A person decides about a set of tasks, with the reason: wontfix, they?").

``render`` falls back to English for a code a locale lacks, so a missing
translation is invisible at run time: the tables are read directly here.
The acts are the registry's, all those ``person_acts.write_down`` admits: a
new one with no label fails this test. Observed failing on cce9e146, which
had none, for all of them in both locales.
"""

from __future__ import annotations

import pytest

from mycelium_core import operations as ops
from mycelium_core.i18n import _CATALOG, MessageCode
from mycelium_core.mcp_scopes import HUMAN_ONLY

PREFIX = "act."


def _acts() -> set[str]:
    return {o.id for o in ops.load_all().values() if o.access is HUMAN_ONLY}


@pytest.mark.parametrize("locale", sorted(_CATALOG))
def test_every_act_has_a_label_in_every_locale(locale: str) -> None:
    acts = _acts()
    # The registry was read: an empty one would pass everything.
    assert "tasks.release_dependency_hold" in acts
    table = {code.value: text for code, text in _CATALOG[locale].items()}
    missing = sorted(a for a in acts if not table.get(PREFIX + a, "").strip())
    assert not missing, f"{len(missing)} acts with no label in {locale!r}: {missing}"


def test_every_label_names_an_act() -> None:
    stale = sorted(
        c.value
        for c in MessageCode
        if c.value.startswith(PREFIX) and c.value.removeprefix(PREFIX) not in _acts()
    )
    assert not stale, stale
