"""What a session row shows of the agent's last answer: its first line and
the paragraph of its last question (core/src/mycelium_core/session_excerpt).

The three shapes are the answers measured on 2026-12-08, when the first
draft showed the first 1500 characters and cut the question off: 2415, 2415
and 1705 characters long, with the question beginning at 2096, 2096 and
1606. They are rebuilt here with the same lengths and the same positions,
not copied: the originals are a person's working sessions.

Seen failing on 2026-12-08: with the ask replaced by the first draft's
rule, ``reply[:1500]``, the three measured cases fail on the question
(and every other case here fails too, the ask being the whole text).
"""

from __future__ import annotations

import pytest

from mycelium_core.session_excerpt import ASK_CHARS, STATUS_CHARS, excerpt

STATUS = "Stato: consegnato il branch, la CI la lanci tu; aspetto una tua decisione."


def _answer(total: int, question_at: int) -> tuple[str, str]:
    """An answer of ``total`` characters: the status line, one filler
    paragraph, and a final paragraph whose question begins at
    ``question_at``, followed by its numbered options. Returns the answer
    and its question."""
    question = "Procedo con la proposta 1, che raccomando, o preferisci la 2?"
    head = STATUS + "\n\n"
    sentence = "Misurato sul ramo e ripetuto due volte con lo stesso esito. "
    filler_len = question_at - len(head) - 2
    filler = (sentence * (filler_len // len(sentence) + 1))[:filler_len]
    text = head + filler + "\n\n" + question + "\n1. Uno.\n2. Due."
    text += "\n3. " + "x" * (total - len(text) - 4)
    assert len(text) == total and text.index(question) == question_at
    return text, question


@pytest.mark.parametrize(("total", "question_at"), [(2415, 2096), (2415, 2096), (1705, 1606)])
def test_the_measured_answers_show_their_question_past_1500(total: int, question_at: int) -> None:
    reply, question = _answer(total, question_at)
    assert len(reply) == total
    assert question_at > 1500 and question not in reply[:1500]  # what the first draft showed

    ex = excerpt(reply)

    assert ex.status == STATUS
    assert ex.asks is True
    assert ex.ask is not None and question in ex.ask
    # The options written under the question come with it.
    assert "1. Uno." in ex.ask


def test_an_answer_without_a_question_shows_its_first_line_and_last_paragraph() -> None:
    reply = (
        "Stato: fatto, niente aspetta te.\n\n"
        "Ho corretto il difetto e aggiunto il test che lo copre.\n\n"
        "Il branch è pushato; la CI parte quando la lanci."
    )

    ex = excerpt(reply)

    assert ex.status == "Stato: fatto, niente aspetta te."
    assert ex.asks is False
    assert ex.ask == "Il branch è pushato; la CI parte quando la lanci."


def test_a_question_mark_in_a_url_code_or_a_fence_is_not_a_question() -> None:
    reply = (
        "Stato: letto il log.\n\n"
        "Quale versione usi?\n\n"
        "La pagina è https://example.test/x?page=2 e il filtro `a?b`.\n\n"
        "```\nif x? then y\n```\n\n"
        "Fine."
    )

    ex = excerpt(reply)

    assert ex.asks is True
    assert ex.ask == "Quale versione usi?"


def test_a_one_paragraph_answer_does_not_repeat_its_status() -> None:
    assert excerpt("Fatto.").ask is None
    ex = excerpt("Fatto. Procedo?\nCon la due.")
    assert ex.status == "Fatto. Procedo?"
    assert ex.ask == "Con la due."


def test_long_pieces_are_clipped_at_the_end_that_does_not_matter() -> None:
    status = "S" * (STATUS_CHARS + 50)
    ask = "A" * (ASK_CHARS + 50) + " ora?"
    ex = excerpt(status + "\n\n" + ask)
    assert ex.status is not None and len(ex.status) == STATUS_CHARS and ex.status.endswith("…")
    # The question closes the ask, so its end is the part kept.
    assert ex.ask is not None and len(ex.ask) == ASK_CHARS and ex.ask.endswith("ora?")


def test_nothing_to_show() -> None:
    assert excerpt(None).status is None
    assert excerpt("  \n ").ask is None
