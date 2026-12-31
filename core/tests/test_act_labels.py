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
from mycelium_core.services import act_words, person_acts


def _acts() -> dict[str, ops.Operation]:
    return {o.id: o for o in ops.load_all().values() if o.access is HUMAN_ONLY}


def _labels() -> set[str]:
    """The label of every act, one per value where an argument picks it."""
    out: set[str] = set()
    for op in _acts().values():
        by = act_words._LABEL_BY.get(op.id)
        values = act_words.closed_values(op.params.model_fields[by].annotation) if by else ()
        assert values or by is None, f"{op.id}: {by} is not a closed set"
        out |= {f"act.{op.id}.{act_words.key(v)}" for v in values} or {f"act.{op.id}"}
    return out


def _needed(table: dict[str, str]) -> tuple[set[str], set[str]]:
    """The codes the arguments of every act read, and what is missing: the
    code under the operation when ``table`` has it, else the field's."""
    used: set[str] = set()
    missing: set[str] = set()

    def need(prefix: str, op_id: str, rest: str) -> None:
        for code in (f"{prefix}.{op_id}.{rest}", f"{prefix}.{rest}"):
            if table.get(code, "").strip():
                used.add(code)
                return
        missing.add(f"{prefix}.{op_id}.{rest}")

    for op in _acts().values():
        for name, fi in op.params.model_fields.items():
            if (op.id, name) in act_words.IGNORED or (op.id, name) in act_words.SAID_WITH:
                continue  # never drawn, each with its reason there
            need("act_arg", op.id, name)
            if (op.id, name) in act_words.RETURNS_TO_OWNER:
                need("act_arg", op.id, f"{name}.owner")
            if (op.id, name) in act_words.ITEMS_SAID:
                need("act_value", op.id, f"{name}.item")
            if ops.null_means(fi) is ops.NullMeans.clears:
                need("act_value", op.id, f"{name}.none")
            for v in act_words.closed_values(fi.annotation):
                if (op.id, name) in person_acts._LINKS:
                    need("act_link", "", str(v))
                else:
                    need("act_value", op.id, f"{name}.{act_words.key(v)}")
    # Said for no value of one argument: in place of one, or for a missing one.
    for rest in (
        "empty",
        "on_the_page",
        "billable.follows",
        "billable.follows_true",
        "billable.follows_false",
        "billable.priced_anew",
        "owner.unnamed",
    ):
        need("act_value", "", rest)
    for rest in (
        "rate",
        "counted_time",
        "was",
        "was_running",
        "no_rate",
        "methods_files",
        "methods_files_count",
        "methods_examples",
        "methods_examples_count",
        "methods_stop",
        "methods_stop_said",
        "methods_withdrawn",
        "methods_withdrawn_count",
    ):
        need("act_effect", "", rest)
    for rest in ("gone", "hypha_of", "related", "supersedes", "contradicts"):
        need("act_link", "", rest)
    return used, missing


def test_every_value_of_a_workflow_state_has_words() -> None:
    """The items of ``states`` are drawn one by one (``act_words.items``)."""
    for op_id in ("workflows.create", "workflows.update"):
        annotation = ops.get(op_id).params.model_fields["states"].annotation
        for model in ops.models_in(annotation):
            for name, fi in model.model_fields.items():
                for v in act_words.closed_values(fi.annotation):
                    state = {"name": "s", name: v}
                    for locale in _CATALOG:
                        assert act_words.items(model, [state], {}, locale)


@pytest.mark.parametrize("locale", sorted(_CATALOG))
def test_every_act_has_a_label_in_every_locale(locale: str) -> None:
    # The registry was read: an empty one would pass everything.
    assert "tasks.release_dependency_hold" in _acts()
    table = {code.value: text for code, text in _CATALOG[locale].items()}
    missing = sorted(a for a in _labels() if not table.get(a, "").strip())
    assert not missing, f"{len(missing)} acts with no label in {locale!r}: {missing}"


@pytest.mark.parametrize("locale", sorted(_CATALOG))
def test_every_argument_and_value_has_words_in_every_locale(locale: str) -> None:
    """The page wrote an argument as its description for the caller with
    "yes" after it: "False lifts it. yes", for the act that silences.
    Observed failing on 05cd6c8d, which had words for none."""
    _, missing = _needed({code.value: text for code, text in _CATALOG[locale].items()})
    assert not missing, sorted(missing)


def test_no_label_or_word_is_left_over() -> None:
    table = {code.value: text for code, text in _CATALOG["en"].items()}
    used, _ = _needed(table)
    stale = {c.value for c in MessageCode if c.value.startswith("act.")} - _labels()
    stale |= {
        c.value
        for c in MessageCode
        if c.value.startswith(("act_arg.", "act_value.", "act_link.", "act_effect."))
    } - used
    assert not stale, sorted(stale)


def test_two_moments_never_read_alike() -> None:
    """In the person's time zone: the seconds are said when there are any,
    and the offset in the hour a clock put back repeats."""
    given = [
        "2026-12-01T09:00:00Z",
        "2026-12-01T09:00:30Z",
        "2026-12-01T09:00:30.5Z",
        "2026-10-25T00:30:00Z",
        "2026-10-25T01:30:00Z",
    ]
    said = [act_words._moment(g, "Europe/Rome") for g in given]
    assert said[0] == "2026-12-01 10:00 (Europe/Rome)"
    assert len(set(said)) == len(said), said
