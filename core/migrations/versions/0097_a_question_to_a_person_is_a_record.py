"""A question to a person is a record, answered once (task 564847f4,
docs/adr/0122 decisions 1, 4, 8 and 9 as amended on 2026-12-15).

``decision_requests``
    One row per thing a person decides: the person, its subject (a task's
    escalation, a session, or an act an agent proposed), the context, the
    question, the options, the recommended option and why, whether an
    answer outside the options is admitted, the digest of the text as
    shown, its state (open, answered, withdrawn) and the answer.

    An option is one of two kinds. ``answer``: a label and its consequence,
    recorded and carried on by the agents. ``act``: an operation reserved to
    a person, with its arguments, their digest and the state of every object
    it touches, which the server runs as the person's act when the person
    picks it (the executor that ran confirmations, ``person_acts``).

The guarantees are the database's, for every session of the application:

- the proposer and the clock are the inserting session's and the
  database's, never values the caller sends (``decision_requests_stamp``);
  a request about an act expires 30 minutes after it is written, as a
  confirmation did, and an expired request is answered by nobody;
- a request is answered once, by the person it is for, in a session that is
  a person's (``caller_class()`` of migration 0074); answered or withdrawn,
  it never changes again; an answer does not rewrite the question
  (``decision_requests_answered_once``);
- no row is deleted by the application;
- an escalation is never without its request, and closes only once its
  request is answered (``task_escalations_has_request``, and
  ``task_escalations_resolved_once`` replaced): the escalation's own
  ``proposal`` and ``resolution`` are dropped, the request holds both.

``person_confirmations`` is folded in and dropped: each row becomes a
request about an act, under the same id, so a link a person was sent still
opens it. Every escalation, open or resolved, becomes a request: its
proposal is the context, its resolution the answer (``move`` when a
person's move into a closing state resolved it). The question and the
options of a migrated escalation are the frozen English text below, since a
migration cannot follow a catalogue that changes after it; a migrated
escalation offers no act, and its person may still close the task, which
answers it as a move.

What this does not cover: which interface a person's session belongs to
(web, phone, unlocked terminal) is not known to the server, so ``channel``
names the class of the credential (``person_session``). The model-free
Telegram callback adds its own channel (task fd36c6d5). A person's session
is the person (docs/adr/0112): a model that reads the person's session
file answers as the person, which the machine stops, not this table.

Downgrade restores ``person_confirmations`` from the requests about an act
and the escalation's ``proposal`` and ``resolution`` from its request, as
text: the options of a request answered with one are written into the
proposal, and a request still open about an act becomes a pending
confirmation. A request about a session is lost.

Revision ID: 0097
Revises: 0096
Create Date: 2026-12-15
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import secrets
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0097"
down_revision: str | None = "0096"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "decision_requests"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

#: How long a request about an act waits for the person: the TTL of the
#: confirmations it replaces (migration 0077), for the same reason. A
#: question about an escalation or a session never expires: a deadline does
#: not decide (docs/adr/0104, amendment of 2026-12-13).
_ACT_TTL = "30 minutes"

_TEXT_COLUMNS = (
    "context",
    "question",
    "options",
    "recommended_key",
    "recommendation",
    "admits_other",
    "digest",
)
_ANSWER_COLUMNS = (
    "answer_key",
    "answer_text",
    "answer_params",
    "answered_via",
    "channel",
    "answered_at",
    "result",
)


def _distinct(cols: Sequence[str]) -> str:
    return " OR ".join(f"NEW.{c} IS DISTINCT FROM OLD.{c}" for c in cols)


_STAMP = f"""
CREATE FUNCTION decision_requests_stamp() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    subj text := coalesce(current_setting('app.current_actor_subject', true), '');
BEGIN
    NEW.created_by_kind := coalesce(nullif(current_setting('app.current_actor_kind', true), ''),
                                    'system');
    NEW.created_by_subject := CASE WHEN subj ~ '^[0-9a-fA-F-]{{36}}$' THEN subj::uuid END;
    -- The assistant behind the token, read from the token (as 0077 did for
    -- a confirmation's proposer); none for a person's or the system's.
    NEW.created_by_identity_id := CASE
        WHEN NEW.created_by_kind IN ('mcp_token', 'human_api')
             AND NEW.created_by_subject IS NOT NULL
        THEN (SELECT i.id
                FROM agent_tokens t
                JOIN identities i ON i.ai_assistant_id = t.assistant_id
               WHERE t.id = NEW.created_by_subject
                 AND i.org_id = NEW.org_id)
    END;
    NEW.created_at := now();
    NEW.revised_at := NULL;
    NEW.expires_at := CASE WHEN NEW.subject = 'act' THEN now() + interval '{_ACT_TTL}' END;
    NEW.state := 'open';
    NEW.answer_key := NULL;
    NEW.answer_text := NULL;
    NEW.answer_params := NULL;
    NEW.answered_via := NULL;
    NEW.channel := NULL;
    NEW.answered_by_identity_id := NULL;
    NEW.answered_at := NULL;
    NEW.result := NULL;
    NEW.withdrawn_at := NULL;
    RETURN NEW;
END
$fn$
"""

_ANSWERED_ONCE = f"""
CREATE FUNCTION decision_requests_answered_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.org_id IS DISTINCT FROM OLD.org_id
       OR NEW.person_id IS DISTINCT FROM OLD.person_id
       OR NEW.subject IS DISTINCT FROM OLD.subject
       OR NEW.escalation_id IS DISTINCT FROM OLD.escalation_id
       OR NEW.session_id IS DISTINCT FROM OLD.session_id
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
        RAISE EXCEPTION 'a decision request keeps its person, its subject and its clock'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.state <> 'open' THEN
        -- Only a foreign key emptying an identity that is gone.
        IF NEW.state IS DISTINCT FROM OLD.state
           OR {_distinct(_TEXT_COLUMNS)}
           OR {_distinct(_ANSWER_COLUMNS)}
           OR NEW.withdrawn_at IS DISTINCT FROM OLD.withdrawn_at
           OR NEW.revised_at IS DISTINCT FROM OLD.revised_at
           OR (NEW.answered_by_identity_id IS DISTINCT FROM OLD.answered_by_identity_id
               AND NEW.answered_by_identity_id IS NOT NULL) THEN
            RAISE EXCEPTION 'a decision request is answered once, and stays answered'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.state = 'answered' THEN
        IF coalesce(caller_class(), '') <> 'person' THEN
            RAISE EXCEPTION 'a decision request is answered by a person, in their own session'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF OLD.person_id::text <> coalesce(current_setting('app.current_user', true), '') THEN
            RAISE EXCEPTION 'a decision request is answered by the person it asks'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF OLD.expires_at IS NOT NULL AND OLD.expires_at <= now() THEN
            RAISE EXCEPTION 'a decision request past its time is not answered'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF {_distinct(_TEXT_COLUMNS)} THEN
            RAISE EXCEPTION 'an answer does not rewrite the question'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.answered_at := now();
        NEW.revised_at := OLD.revised_at;
        NEW.withdrawn_at := NULL;
        RETURN NEW;
    END IF;
    IF {_distinct(_ANSWER_COLUMNS)}
       OR NEW.answered_by_identity_id IS DISTINCT FROM OLD.answered_by_identity_id THEN
        RAISE EXCEPTION 'only an answer writes the answer'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.state = 'withdrawn' THEN
        IF {_distinct(_TEXT_COLUMNS)} THEN
            RAISE EXCEPTION 'a withdrawal does not rewrite the question'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.withdrawn_at := now();
        RETURN NEW;
    END IF;
    -- Still open: a revision rewrites the text and its digest, dated here,
    -- and only the session that wrote the request revises it. An act a
    -- model proposed is never rewritten: the person confirms what was
    -- proposed or nothing (ADR-0066).
    IF {_distinct(_TEXT_COLUMNS)} THEN
        IF OLD.subject = 'act' THEN
            RAISE EXCEPTION 'a proposed act is not rewritten'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF coalesce(nullif(current_setting('app.current_actor_kind', true), ''), 'system')
               <> OLD.created_by_kind
           OR (CASE WHEN coalesce(current_setting('app.current_actor_subject', true), '')
                         ~ '^[0-9a-fA-F-]{{36}}$'
                    THEN current_setting('app.current_actor_subject', true)::uuid END)
               IS DISTINCT FROM OLD.created_by_subject THEN
            RAISE EXCEPTION 'a decision request is revised by who wrote it'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.digest = OLD.digest THEN
            RAISE EXCEPTION 'a revision changes the digest with the text'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    NEW.withdrawn_at := NULL;
    NEW.revised_at := CASE WHEN {_distinct(_TEXT_COLUMNS)} THEN now() ELSE OLD.revised_at END;
    RETURN NEW;
END
$fn$
"""

# An escalation's question is its request: written in the same transaction
# as the escalation, checked when it commits.
_HAS_REQUEST = """
CREATE FUNCTION task_escalations_has_request() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF EXISTS (SELECT 1 FROM task_escalations e WHERE e.id = NEW.id)
       AND NOT EXISTS (SELECT 1 FROM decision_requests r WHERE r.escalation_id = NEW.id) THEN
        RAISE EXCEPTION 'an escalation is written with the request it asks the person'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$fn$
"""

# The body of 0062, with the resolution's text read from the request: an
# escalation closes once its request is answered, and only then.
_RESOLVED_ONCE = """
CREATE OR REPLACE FUNCTION task_escalations_resolved_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF OLD.resolved_at IS NOT NULL THEN
        IF NEW.resolved_at IS DISTINCT FROM OLD.resolved_at
           OR (NEW.resolved_by_identity_id IS DISTINCT FROM OLD.resolved_by_identity_id
               AND NEW.resolved_by_identity_id IS NOT NULL) THEN
            RAISE EXCEPTION 'an escalation is resolved once, and stays resolved'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.resolved_at IS NULL THEN
        RETURN NEW;
    END IF;
    IF caller_is_model() THEN
        RAISE EXCEPTION 'an escalation is resolved by a person'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.resolved_by_identity_id IS NULL THEN
        RAISE EXCEPTION 'a resolution names who resolved it'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM decision_requests r
                    WHERE r.escalation_id = NEW.id AND r.state = 'answered') THEN
        RAISE EXCEPTION 'an escalation is resolved by the answer to its request'
            USING ERRCODE = 'check_violation';
    END IF;
    NEW.resolved_at := now();
    RETURN NEW;
END
$fn$
"""

# The answer to an escalation's request is the person's decision on it: the
# escalation closes in the same statement, whichever path wrote the answer.
_CLOSES_ESCALATION = """
CREATE FUNCTION decision_requests_closes_escalation() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF NEW.escalation_id IS NOT NULL AND OLD.state = 'open' AND NEW.state = 'answered' THEN
        UPDATE task_escalations
           SET resolved_at = now(), resolved_by_identity_id = NEW.answered_by_identity_id
         WHERE id = NEW.escalation_id AND resolved_at IS NULL;
    END IF;
    RETURN NULL;
END
$fn$
"""

# 0063's stamp of a new escalation, without the resolution's text.
_BORN = (
    "CREATE OR REPLACE FUNCTION task_escalations_born() RETURNS trigger LANGUAGE plpgsql "
    "SET search_path = public, pg_temp AS $fn$ BEGIN {body} RETURN NEW; END $fn$"
)
_BORN_NOW = "NEW.raised_at := now(); NEW.resolved_at := NULL; NEW.resolved_by_identity_id := NULL;"
_BORN_0063 = _BORN_NOW + " NEW.resolution := NULL;"

# --- the frozen text of the backfill -----------------------------------------

_ESC_QUESTION = {
    "rounds": "The work was sent back as many times as its workflow allows. How does it go on?",
    "budget": "The task spent its budget. How does it go on?",
    "spec": "A check found the acceptance ambiguous or contradictory. What do you decide?",
    "scope": "An agent proposes to cut, split or drop the task. What do you decide?",
}
_ESC_NO_PROPOSAL = "The server raised it; no agent wrote a proposal. What it measured: {detail}"
_ACCEPT = ("Accept the proposal", "The agents carry on as the proposal says.")
_REJECT = ("Reject the proposal", "The agents carry on with the task as it is written.")
_ROUND = ("Another round", "The agents take the task again from where the last check left it.")
_GO_ON = (
    "Go on as it is",
    "The agents take the task again; with the budget still spent, the next take "
    "brings it back here.",
)
_ESC_RECOMMENDATION = "Migrated from an escalation written before requests had options."

_ACT_CONTEXT = "An agent proposed this act over MCP; nothing happens unless you confirm it."
_ACT_QUESTION = "Run {operation}?"
_ACT_CONFIRM = ("Confirm", "It runs now, as yours, recorded with who proposed it.")
_ACT_DECLINE = ("Decline", "Nothing runs, and the proposal cannot be confirmed afterwards.")
_ACT_RECOMMENDATION = "The agent that proposed it recommends it."

_MOVED = "moved to "


def _canonical(value: Any) -> str:
    # The spelling ``decision_requests.digest_of`` takes the digest of, frozen.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(
    *,
    context: str,
    question: str,
    options: list[dict[str, Any]],
    recommended_key: str,
    recommendation: str,
    admits_other: bool,
) -> str:
    shown = {
        "context": context,
        "question": question,
        "options": [{k: v for k, v in o.items() if k != "targets"} for o in options],
        "recommended_key": recommended_key,
        "recommendation": recommendation,
        "admits_other": admits_other,
    }
    return hashlib.sha256(_canonical(shown).encode()).hexdigest()


def _answer(label: tuple[str, str]) -> dict[str, Any]:
    return {
        "key": secrets.token_hex(4),
        "kind": "answer",
        "label": label[0],
        "consequence": label[1],
    }


def _create_table() -> None:
    op.create_table(
        _T,
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("person_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("subject", sa.String(16), nullable=False),
        sa.Column("escalation_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("session_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("context", sa.Text(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("options", JSONB(), nullable=False),
        sa.Column("recommended_key", sa.String(16), nullable=False),
        sa.Column("recommendation", sa.Text(), nullable=False),
        sa.Column("admits_other", sa.Boolean(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("answer_key", sa.String(16), nullable=True),
        sa.Column("answer_text", sa.Text(), nullable=True),
        sa.Column("answer_params", JSONB(), nullable=True),
        sa.Column("answered_via", sa.String(16), nullable=True),
        sa.Column("channel", sa.String(32), nullable=True),
        sa.Column("answered_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", JSONB(), nullable=True),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_kind", sa.String(32), nullable=False),
        sa.Column("created_by_subject", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("created_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revised_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=f"pk_{_T}"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=f"fk_{_T}_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["person_id"], ["users.id"], name=f"fk_{_T}_person_id_users", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["escalation_id"],
            ["task_escalations.id"],
            name=f"fk_{_T}_escalation_id_task_escalations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name=f"fk_{_T}_session_id_agent_sessions",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["answered_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_answered_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_created_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "(subject = 'escalation' AND escalation_id IS NOT NULL AND session_id IS NULL)"
            " OR (subject = 'session' AND session_id IS NOT NULL AND escalation_id IS NULL)"
            " OR (subject = 'act' AND escalation_id IS NULL AND session_id IS NULL)",
            name="subject_whole",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(options) = 'array' AND jsonb_array_length(options) > 0",
            name="options_listed",
        ),
        sa.CheckConstraint("state IN ('open', 'answered', 'withdrawn')", name="state_known"),
        sa.CheckConstraint(
            "answered_via IS NULL OR answered_via IN ('option', 'other', 'move')",
            name="via_known",
        ),
        sa.CheckConstraint(
            "channel IS NULL OR channel IN ('person_session')", name="channel_known"
        ),
        # Answered means answered whole: when, how, through what, with what.
        sa.CheckConstraint(
            "(state = 'answered') = (answered_at IS NOT NULL)"
            " AND (state = 'answered') = (answered_via IS NOT NULL)"
            " AND (state = 'answered') = (channel IS NOT NULL)"
            " AND (answered_via IS DISTINCT FROM 'option' OR answer_key IS NOT NULL)"
            " AND (answered_via NOT IN ('other', 'move') OR answer_text IS NOT NULL)"
            " AND (answered_via IS DISTINCT FROM 'other' OR admits_other)"
            " AND (state = 'withdrawn') = (withdrawn_at IS NOT NULL)",
            name="answer_whole",
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(f"uq_{_T}_escalation_id", _T, ["escalation_id"], unique=True)
    op.create_index(f"ix_{_T}_session_id", _T, ["session_id"])
    op.create_index(
        f"ix_{_T}_person_open",
        _T,
        ["person_id", "created_at"],
        postgresql_where=sa.text("state = 'open'"),
    )


def _identity_of(conn: sa.Connection, org_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID | None:
    return conn.execute(
        sa.text("SELECT id FROM identities WHERE org_id = :o AND user_id = :u"),
        {"o": org_id, "u": user_id},
    ).scalar_one_or_none()


_INSERT = sa.text(
    f"""
    INSERT INTO {_T} (id, org_id, person_id, subject, escalation_id, context, question,
        options, recommended_key, recommendation, admits_other, digest, state, answer_key,
        answer_text, answered_via, channel, answered_by_identity_id, answered_at, result,
        created_by_kind, created_by_subject, created_by_identity_id, created_at, expires_at)
    VALUES (:id, :org_id, :person_id, :subject, :escalation_id, :context, :question,
        CAST(:options AS jsonb), :recommended_key, :recommendation, :admits_other, :digest,
        :state, :answer_key, :answer_text, :answered_via, :channel, :answered_by,
        :answered_at, CAST(:result AS jsonb), :created_by_kind, :created_by_subject,
        :created_by_identity_id, :created_at, :expires_at)
    """
)


def _backfill_confirmations(conn: sa.Connection) -> None:
    rows = conn.execute(
        sa.text(
            "SELECT id, org_id, person_id, operation, params, params_digest, targets, "
            "proposed_by_kind, proposed_by_subject, proposed_by_identity_id, created_at, "
            "expires_at, decided_at, outcome, result FROM person_confirmations"
        )
    ).mappings()
    for r in rows:
        act = {
            "key": secrets.token_hex(4),
            "kind": "act",
            "label": _ACT_CONFIRM[0],
            "consequence": _ACT_CONFIRM[1],
            "operation": r["operation"],
            "params": r["params"],
            "params_digest": r["params_digest"],
            "editable": [],
            "targets": r["targets"],
        }
        decline = _answer(_ACT_DECLINE)
        options = [act, decline]
        context, question = _ACT_CONTEXT, _ACT_QUESTION.format(operation=r["operation"])
        decided = r["outcome"] is not None
        conn.execute(
            _INSERT,
            {
                "id": r["id"],
                "org_id": r["org_id"],
                "person_id": r["person_id"],
                "subject": "act",
                "escalation_id": None,
                "context": context,
                "question": question,
                "options": json.dumps(options),
                "recommended_key": act["key"],
                "recommendation": _ACT_RECOMMENDATION,
                "admits_other": False,
                "digest": _digest(
                    context=context,
                    question=question,
                    options=options,
                    recommended_key=act["key"],
                    recommendation=_ACT_RECOMMENDATION,
                    admits_other=False,
                ),
                "state": "answered" if decided else "open",
                "answer_key": (
                    (act if r["outcome"] == "confirmed" else decline)["key"] if decided else None
                ),
                "answer_text": None,
                "answered_via": "option" if decided else None,
                "channel": "person_session" if decided else None,
                "answered_by": (
                    _identity_of(conn, r["org_id"], r["person_id"]) if decided else None
                ),
                "answered_at": r["decided_at"],
                "result": json.dumps(r["result"]) if r["result"] is not None else None,
                "created_by_kind": r["proposed_by_kind"],
                "created_by_subject": r["proposed_by_subject"],
                "created_by_identity_id": r["proposed_by_identity_id"],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
            },
        )


def _backfill_escalations(conn: sa.Connection) -> None:
    rows = conn.execute(
        sa.text(
            "SELECT e.id, e.org_id, e.reason, e.proposal, e.detail, e.raised_by_identity_id, "
            "e.raised_at, e.resolved_at, e.resolved_by_identity_id, e.resolution, t.owner_id "
            "FROM task_escalations e JOIN tasks t ON t.id = e.task_id"
        )
    ).mappings()
    for r in rows:
        proposal = (r["proposal"] or "").strip()
        if proposal:
            context = proposal
            options = [_answer(_ACCEPT), _answer(_REJECT)]
        else:
            context = _ESC_NO_PROPOSAL.format(detail=_canonical(r["detail"] or {}))
            options = [_answer(_GO_ON if r["reason"] == "budget" else _ROUND)]
        question = _ESC_QUESTION[r["reason"]]
        recommended = options[0]["key"]
        resolution = r["resolution"]
        moved = resolution is not None and resolution.startswith(_MOVED)
        conn.execute(
            _INSERT,
            {
                "id": uuid.uuid4(),
                "org_id": r["org_id"],
                "person_id": r["owner_id"],
                "subject": "escalation",
                "escalation_id": r["id"],
                "context": context,
                "question": question,
                "options": json.dumps(options),
                "recommended_key": recommended,
                "recommendation": _ESC_RECOMMENDATION,
                "admits_other": True,
                "digest": _digest(
                    context=context,
                    question=question,
                    options=options,
                    recommended_key=recommended,
                    recommendation=_ESC_RECOMMENDATION,
                    admits_other=True,
                ),
                "state": "answered" if resolution is not None else "open",
                "answer_key": None,
                "answer_text": (resolution[len(_MOVED) :] if moved and resolution else resolution),
                "answered_via": None if resolution is None else ("move" if moved else "other"),
                "channel": None if resolution is None else "person_session",
                "answered_by": r["resolved_by_identity_id"],
                "answered_at": r["resolved_at"],
                "result": None,
                "created_by_kind": "system",
                "created_by_subject": None,
                "created_by_identity_id": r["raised_by_identity_id"],
                "created_at": r["raised_at"],
                "expires_at": None,
            },
        )


_ESC = "task_escalations"


def upgrade() -> None:
    conn = op.get_bind()
    _create_table()
    _backfill_confirmations(conn)
    _backfill_escalations(conn)

    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(conn, _T)
    # The privilege is the guarantee: no DELETE, and UPDATE of the text, the
    # state and the answer only; the triggers say which, when and by whom.
    updatable = ", ".join(
        (
            *_TEXT_COLUMNS,
            *_ANSWER_COLUMNS,
            "state",
            "answered_by_identity_id",
            "withdrawn_at",
            "revised_at",
        )
    )
    op.execute(f"GRANT SELECT, INSERT ON TABLE {_T} TO mycelium_app")
    op.execute(f"GRANT UPDATE ({updatable}) ON TABLE {_T} TO mycelium_app")
    op.execute(_STAMP)
    op.execute(
        f"CREATE TRIGGER {_T}_stamp BEFORE INSERT ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION decision_requests_stamp()"
    )
    op.execute(_ANSWERED_ONCE)
    op.execute(
        f"CREATE TRIGGER {_T}_answered_once BEFORE UPDATE ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION decision_requests_answered_once()"
    )

    # The escalation keeps its mark; its words are the request's.
    op.execute(f"ALTER TABLE {_ESC} DROP CONSTRAINT ck_{_ESC}_ck_{_ESC}_resolution_whole")
    op.drop_column(_ESC, "proposal")
    op.drop_column(_ESC, "resolution")
    op.create_check_constraint(
        "resolver_whole", _ESC, "resolved_at IS NOT NULL OR resolved_by_identity_id IS NULL"
    )
    op.execute(_RESOLVED_ONCE)
    op.execute(_BORN.format(body=_BORN_NOW))
    op.execute(_HAS_REQUEST)
    op.execute(
        f"CREATE CONSTRAINT TRIGGER {_ESC}_has_request AFTER INSERT ON {_ESC} "
        "DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION task_escalations_has_request()"
    )

    op.execute(_CLOSES_ESCALATION)
    op.execute(
        f"CREATE TRIGGER {_T}_closes_escalation AFTER UPDATE ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION decision_requests_closes_escalation()"
    )

    op.drop_table("person_confirmations")
    op.execute("DROP FUNCTION person_confirmations_decided_once()")
    op.execute("DROP FUNCTION person_confirmations_stamp()")


def _version(name: str) -> Any:
    """A migration of this directory, loaded by file: downgrade restores what
    0062 and 0077 wrote with their own text rather than a copy."""
    path = next(Path(__file__).parent.glob(f"{name}_*.py"))
    spec = importlib.util.spec_from_file_location(f"_mycelium_migration_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"migration {name} cannot be loaded from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _as_text(options: list[dict[str, Any]], key: str | None) -> str | None:
    return next((o["label"] for o in options if o["key"] == key), None)


def downgrade() -> None:
    conn = op.get_bind()
    m0062, m0077 = _version("0062"), _version("0077")

    # person_confirmations, as 0077 made it, refilled from the requests about
    # an act before its triggers stamp them.
    _upgrade_0077_table_only(m0077)
    acts = conn.execute(
        sa.text(
            f"SELECT id, org_id, person_id, options, answer_key, answered_at, result, "
            f"created_by_kind, created_by_subject, created_by_identity_id, created_at, "
            f"expires_at, state FROM {_T} WHERE subject = 'act'"
        )
    ).mappings()
    for r in acts:
        act = next(o for o in r["options"] if o["kind"] == "act")
        outcome = None
        if r["state"] == "answered":
            outcome = "confirmed" if r["answer_key"] == act["key"] else "declined"
        conn.execute(
            sa.text(
                "INSERT INTO person_confirmations (id, org_id, person_id, operation, params, "
                "params_digest, targets, proposed_by_kind, proposed_by_subject, "
                "proposed_by_identity_id, created_at, expires_at, decided_at, outcome, result) "
                "VALUES (:id, :org_id, :person_id, :operation, CAST(:params AS jsonb), :digest, "
                "CAST(:targets AS jsonb), :kind, :subject, :identity, :created_at, :expires_at, "
                ":decided_at, :outcome, CAST(:result AS jsonb))"
            ),
            {
                "id": r["id"],
                "org_id": r["org_id"],
                "person_id": r["person_id"],
                "operation": act["operation"],
                "params": json.dumps(act["params"]),
                "digest": act["params_digest"],
                "targets": json.dumps(act["targets"]),
                "kind": r["created_by_kind"],
                "subject": r["created_by_subject"],
                "identity": r["created_by_identity_id"],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
                "decided_at": r["answered_at"] if outcome else None,
                "outcome": outcome,
                "result": json.dumps(r["result"]) if r["result"] is not None else None,
            },
        )
    _upgrade_0077_rest(m0077)

    # The escalation's words, back as text.
    op.execute(f"DROP TRIGGER {_ESC}_has_request ON {_ESC}")
    op.execute("DROP FUNCTION task_escalations_has_request()")
    op.execute(f"ALTER TABLE {_ESC} DROP CONSTRAINT ck_{_ESC}_resolver_whole")
    op.add_column(_ESC, sa.Column("proposal", sa.Text(), nullable=True))
    op.add_column(_ESC, sa.Column("resolution", sa.Text(), nullable=True))
    requests = conn.execute(
        sa.text(
            f"SELECT escalation_id, context, question, options, answer_key, answer_text, "
            f"answered_via, state FROM {_T} WHERE subject = 'escalation'"
        )
    ).mappings()
    for r in requests:
        lines = [r["context"], r["question"]]
        lines += [f"- {o['label']}: {o['consequence']}" for o in r["options"]]
        resolution = None
        if r["state"] == "answered":
            if r["answered_via"] == "move":
                resolution = _MOVED + (r["answer_text"] or "")
            else:
                resolution = r["answer_text"] or _as_text(r["options"], r["answer_key"])
        conn.execute(
            sa.text(f"UPDATE {_ESC} SET proposal = :p, resolution = :res WHERE id = :id"),
            {"p": "\n".join(lines), "res": resolution, "id": r["escalation_id"]},
        )
    op.execute(
        f"ALTER TABLE {_ESC} ADD CONSTRAINT ck_{_ESC}_ck_{_ESC}_resolution_whole CHECK ("
        "(resolved_at IS NULL) = (resolution IS NULL) "
        "AND (resolved_at IS NOT NULL OR resolved_by_identity_id IS NULL))"
    )
    op.execute(f"GRANT UPDATE (resolution) ON TABLE {_ESC} TO mycelium_app")
    op.execute(m0062._RESOLVED_ONCE.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    op.execute(_BORN.format(body=_BORN_0063))

    op.drop_table(_T)
    op.execute("DROP FUNCTION decision_requests_answered_once()")
    op.execute("DROP FUNCTION decision_requests_closes_escalation()")
    op.execute("DROP FUNCTION decision_requests_stamp()")


def _upgrade_0077_table_only(m0077: Any) -> None:
    """0077's ``upgrade`` up to its grants: the table and its indexes, with
    no trigger yet, so the rows written next keep their own proposer and
    clock."""
    m0077.op = _NoTriggers(op)
    try:
        m0077.upgrade()
    finally:
        m0077.op = op


def _upgrade_0077_rest(m0077: Any) -> None:
    op.execute(m0077._STAMP)
    op.execute(
        "CREATE TRIGGER person_confirmations_stamp BEFORE INSERT ON person_confirmations "
        "FOR EACH ROW EXECUTE FUNCTION person_confirmations_stamp()"
    )
    op.execute(m0077._DECIDED_ONCE)
    op.execute(
        "CREATE TRIGGER person_confirmations_decided_once BEFORE UPDATE ON person_confirmations "
        "FOR EACH ROW EXECUTE FUNCTION person_confirmations_decided_once()"
    )


class _NoTriggers:
    """Alembic's ``op`` with the trigger and function statements of 0077 held
    back for :func:`_upgrade_0077_rest`."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def execute(self, sql: str) -> None:
        if "person_confirmations_stamp" in sql or "person_confirmations_decided_once" in sql:
            return
        self._inner.execute(sql)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
