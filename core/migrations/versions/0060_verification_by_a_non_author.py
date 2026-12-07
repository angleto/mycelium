"""Work in a checking station is closed by a worker that is not an author of
it, and a person checks it only when named as its verifier.

The close guard (``task_leases.assert_may_close``, docs/adr/0102) used to
ask that ANOTHER WORKER had handed the task into the station. A task a person
moved there had no such worker, so no agent could close it, and the person
became the only way out of ``verify`` for every task they had touched.
Measured on 2.6.3: three tasks that passed their verification on 2026-12-06
were refused for a missing handoff. The guard now asks who the AUTHORS of the
work of this round are, and refuses only them. That needs two things the
schema did not have.

``tasks.work_round`` / ``task_leases.work_round``
    A task's round goes up by one each time it is reopened, that is moved out
    of a state that ends the work into one that does not; a lease records the
    round it was taken in. An author of the round is a worker that held the
    task in a state that is not a checking station during the current round,
    or that handed it into the station it is in. A counter, not a time: the
    move that reopens a task and the lease taken after it are then compared
    without reading the application's clock against the database's (the same
    reason 0029 gave for ``handed_over_by_worker_id`` being a position).
    Backfill: 0 everywhere, so every lease on record counts in the current
    round. That is the safe reading: a worker that held a task in an earlier
    round, before this migration, is refused as its checker, never the
    reverse.

``task_leases.in_station``
    Whether the lease was taken in a checking station, as it was then: a
    state flagged later does not turn work into a check (the reason 0030
    reads the station when a task enters it). Backfilled from the flags now,
    the only record there is: a lease taken before its state was flagged is
    read as taken in a station. Reading every old lease as outside one
    instead would make each checker that ever held a task in ``verify`` its
    author, and stop the very closes this migration is for.

``tasks.verifier_id``
    Who checks the work, distinct from ``assignee_id``, who does it. Measured
    on 2026-12-07 in the workspace in use: of the 24 tasks in ``verify``, 4
    had the person as assignee, inherited from the work, and the person had
    not asked to verify any of them; reading the assignee would have stopped
    those four again, silently. NULL: any worker that is not an author checks
    it. A person: the person asked to check it, and a model does not close it.

``task_moves``
    One row per change of a task's state: the round it was made in, whether
    the state it left was a checking station at that moment, and who made
    it, by class (``services.caller``), worker and principal. A model can
    move a task it does not hold (a dispatched run, a Telegram turn), and
    the leases alone made nobody the author of that work (fifth
    verification of task b871a510). The activity log has the caller's kind
    and subject, not the principal, the round, nor the station flag as it
    was then. Nothing is backfilled: the moves before this revision are not
    known by principal. The leases taken are recorded too (``kind``
    ``take``, migration 0063), and so is a handoff (``handoff``): the
    authors of a round are read from this table alone. The application may
    insert and read it, never update or delete it.

``workflow_states.close_evidence``
    What a model names, beyond the check, to enter a closing state
    (``CloseEvidence``): nothing (``check``), the task this one duplicates
    (``duplicate_of``) or a person's written decision (``person_decision``).
    An attribute of the state and not a name, for the reason ``closes_work``
    is one. Backfill, by name and in a workspace's DEFAULT workflow only, as
    0030 did for the station: ``duplicated`` asks for the duplicate,
    ``wontfix`` for the decision, when each closes the work.

The default workflow of the workspaces in use gains ``verify -> wontfix`` and
``verify -> duplicated``: a checker could only close as ``done`` or send the
task back, so a duplicate found in verification left as ``done``, which is
false. Added where the three states exist under those names and ``verify``
is a station; nothing is added anywhere else.

The descriptions of ``verify``, ``done``, ``wontfix`` and ``duplicated`` in
those workflows say the new rule, because a workflow that describes one rule
while the server applies another is read by every agent that moves a task.
Each is rewritten only while it still opens with the text this migration was
written against, so a workspace that wrote its own is left alone. The
downgrade does not restore them: it cannot know whether a person edited them
since, and the text it would restore described a rule the downgrade does not
bring back either.

Revision ID: 0060
Revises: 0059
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0060"
down_revision: str | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Exported for the test, which runs these exact statements against real rows.
# The default workflow, by name, where ``verify`` is a station and the two
# closing states exist: the one place the three are known.
ADD_ARCS = """
INSERT INTO workflow_transitions (org_id, workflow_id, from_state_id, to_state_id)
SELECT v.org_id, v.workflow_id, v.id, t.id
  FROM workflow_states v
  JOIN workflow_defs d ON d.id = v.workflow_id AND d.is_default
  JOIN workflow_states t ON t.workflow_id = v.workflow_id
                        AND t.name IN ('wontfix', 'duplicated')
 WHERE v.name = 'verify' AND v.checks_work
ON CONFLICT (workflow_id, from_state_id, to_state_id) DO NOTHING
"""

# A lease records whether it was held in a station when it was taken. For
# the leases on record that is read from the state's flag now: the flags were
# set by 0030 and by people since, and reading them as false would make every
# checker that ever held a task in ``verify`` its author.
BACKFILL_IN_STATION = (
    "UPDATE task_leases l SET in_station = true "
    "FROM workflow_states s WHERE s.id = l.state_id AND s.checks_work"
)

SET_EVIDENCE: tuple[str, ...] = (
    "UPDATE workflow_states s SET close_evidence = 'duplicate_of' "
    "FROM workflow_defs d WHERE d.id = s.workflow_id AND d.is_default "
    "AND s.name = 'duplicated' AND s.closes_work",
    "UPDATE workflow_states s SET close_evidence = 'person_decision' "
    "FROM workflow_defs d WHERE d.id = s.workflow_id AND d.is_default "
    "AND s.name = 'wontfix' AND s.closes_work",
)

# (state name, the opening of the description it replaces, the new text).
# The workspace in use writes its workflow in Italian, so the text is
# Italian: it is that workspace's data, not a string of the product.
_DESCRIPTIONS: tuple[tuple[str, str, str], ...] = (
    (
        "verify",
        "Il lavoro e' finito e resta da controllare che la richiesta sia stata soddisfatta.",
        "Il lavoro e' finito e resta da controllare che la richiesta sia stata soddisfatta. "
        "CONDIZIONE DI INGRESSO: lo scope e' interamente consegnato. Un task con punti aperti "
        "non entra qui: si spezza, nominando nel task originale i task nuovi, oppure si "
        "ridimensiona scrivendo il motivo. Il task in verify porta il piano di test con cui si "
        "esegue il controllo e, dove applicabile, il tag su cui eseguirlo. "
        "CHI VERIFICA: di norma un agente che non e' autore del lavoro di questo giro, cioe' "
        "che non ha tenuto il task fuori da verify dall'ultima riapertura e non ce l'ha "
        "consegnato; il server rifiuta la chiusura di un autore. Una persona verifica solo "
        "quando lo chiede, e allora e' il verificatore del task: finche' il verificatore e' una "
        "persona, un agente non chiude il task. "
        "LE USCITE: done se il controllo passa; duplicated nominando il task che questo "
        "duplica; wontfix citando la decisione scritta di una persona (un suo commento), "
        "perche' abbandonare lo scope intero lo decide la persona che guida il lavoro; todo "
        "se il controllo fallisce. In ogni caso chi sposta scrive nel task cosa ha misurato. "
        "SE IL CONTROLLO FALLISCE il task torna in todo, non in in_progress: l'arco verso "
        "in_progress e' stato tolto il 2026-09-17 perche' era un bivio senza criterio. Si "
        "sposta nello stesso passo in cui il difetto viene scritto nel task: cosa e' stato "
        "misurato, cosa ha risposto lo strumento, in quali condizioni e su quale revisione. I "
        "test scritti apposta per la verifica restano nel repository, non nella sessione che "
        "li ha scritti, e sono quelli che il giro dopo le modifiche riesegue. Chi verifica non "
        "chiede se sistemare il difetto o andare avanti: e' deciso qui. Quello che si riporta "
        "alla persona che guida il lavoro e' il ridimensionamento dello scope o lo split in "
        "task nuovi, non la riparazione.",
    ),
    (
        "done",
        "Non c'e' altro da fare. Si entra qui in due modi soltanto:",
        "Non c'e' altro da fare. Si entra qui in due modi soltanto: la verifica e' stata "
        "eseguita ed e' passata, oppure la persona che guida il lavoro ha deciso esplicitamente "
        "che questo task non aveva niente da verificare. La verifica la chiude un worker che "
        "non e' autore del lavoro di questo giro, o la persona che ne e' il verificatore quando "
        "il task ne nomina una. Un agente non prende da solo la decisione di saltare la "
        "verifica. Stato terminale con una sola via di ritorno, verso todo, aggiunta il "
        "2026-09-16 per rimediare a una chiusura sbagliata; riaprire comincia un giro nuovo. "
        "Non e' una rete di sicurezza che autorizza a chiudere prima di controllare: il "
        "controllo si fa comunque prima di entrare, perche' finche' un task sta qui nessuno lo "
        "guarda, e riaprirlo restituisce il task ma non l'attenzione che ha perso.",
    ),
    (
        "wontfix",
        "Task non risolto o deliberatamente non eseguito",
        "Task non risolto o deliberatamente non eseguito, con il motivo scritto nel task. "
        "Abbandonare lo scope intero lo decide la persona che guida il lavoro: un agente porta "
        "qui un task da verify solo citando un commento in cui una persona lo ha deciso, "
        "scritto da lei, e il server lo controlla; la persona ci porta un task liberamente. "
        "Terminale ma riapribile verso todo. Non e' il posto dove far finire un lavoro "
        "parziale: la parte non fatta di un task consegnato a meta' diventa un task suo, che "
        "l'originale nomina.",
    ),
    (
        "duplicated",
        "Task che duplica un task gia' esistente",
        "Task che duplica un task gia' esistente. Chi lo porta qui nomina il task che questo "
        "duplica: un agente lo nomina nella transizione e il server controlla che sia un altro "
        "task di questo workspace, e il nome si scrive anche qui dentro. Un agente ci arriva da "
        "verify, come verificatore che non e' autore del lavoro. Terminale ma riapribile verso "
        "todo.",
    ),
)


DESCRIBE = (
    "UPDATE workflow_states s SET description = :text "
    "FROM workflow_defs d WHERE d.id = s.workflow_id AND d.is_default "
    "AND s.name = :name AND starts_with(s.description, :opening)"
)


def describe_params() -> list[dict[str, str]]:
    """The parameters of ``DESCRIBE``, one set per state, for the test too."""
    return [
        {"name": name, "opening": opening, "text": text} for name, opening, text in _DESCRIPTIONS
    ]


def _describe() -> None:
    for params in describe_params():
        op.execute(sa.text(DESCRIBE).bindparams(**params))


_MOVES = "task_moves"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def _create_moves() -> None:
    t = _MOVES
    op.create_table(
        t,
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("work_round", sa.Integer(), nullable=False),
        sa.Column("from_state_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("into_state_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("from_station", sa.Boolean(), nullable=False),
        sa.Column("mover_class", sa.String(16), nullable=False),
        sa.Column("worker_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("principal_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("principal_named", sa.Boolean(), nullable=False),
        sa.Column(
            "moved_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        # ``move``: a change of state. ``take``: a possession taken (a lease
        # inserted). ``handoff``: the holder passing the work into a
        # checking station, in the round the task enters. Recorded here so
        # the authors of a round are read from one record no application
        # session rewrites (tenth verification).
        sa.Column("kind", sa.String(8), nullable=False, server_default=sa.text("'move'")),
        sa.CheckConstraint("kind IN ('move', 'take', 'handoff')", name=f"ck_{t}_kind_known"),
        sa.PrimaryKeyConstraint("id", name=f"pk_{t}"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=f"fk_{t}_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=f"fk_{t}_task_id_tasks", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["from_state_id"],
            ["workflow_states.id"],
            name=f"fk_{t}_from_state_id_workflow_states",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["into_state_id"],
            ["workflow_states.id"],
            name=f"fk_{t}_into_state_id_workflow_states",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id"],
            ["agent_workers.id"],
            name=f"fk_{t}_worker_id_agent_workers",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["principal_identity_id"],
            ["identities.id"],
            name=f"fk_{t}_principal_identity_id_identities",
            ondelete="SET NULL",
        ),
    )
    op.create_index(f"ix_{t}_org_id", t, ["org_id"])
    op.create_index(f"ix_{t}_task_id_work_round", t, ["task_id", "work_round"])
    op.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{t} ON {t} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), t)
    # A record, appended and never rewritten nor deleted by the application:
    # the grant is the guarantee, whoever the session says it is. The
    # foreign keys still empty or remove its rows (the delete of a task, of
    # a worker, of a state, the purge of a workspace): their actions run as
    # the table's owner.
    op.execute(f"GRANT SELECT, INSERT ON TABLE {t} TO mycelium_app")


def upgrade() -> None:
    # Adding a column with a constant default is a catalog change, but it
    # queues behind any open reader of the table: same budget as 0029.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "tasks",
        sa.Column("work_round", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "task_leases",
        sa.Column("work_round", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "task_leases",
        sa.Column("in_station", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute(BACKFILL_IN_STATION)
    op.add_column(
        "tasks",
        sa.Column(
            "verifier_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "identities.id",
                ondelete="SET NULL",
                name="fk_tasks_verifier_id_identities",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "workflow_states",
        sa.Column(
            "close_evidence",
            sa.String(32),
            nullable=False,
            server_default=sa.text("'check'"),
        ),
    )
    op.create_check_constraint(
        op.f("ck_workflow_states_close_evidence_known"),
        "workflow_states",
        "close_evidence IN ('check', 'duplicate_of', 'person_decision')",
    )
    op.execute(ADD_ARCS)
    for stmt in SET_EVIDENCE:
        op.execute(stmt)
    _describe()
    _create_moves()


def downgrade() -> None:
    # The two arcs out of the station stay: the guard the downgrade restores
    # asks the same check of every state that closes the work, so they open
    # nothing to a model that ``verify -> done`` did not.
    # Dropping a column takes the same exclusive lock adding one does, so it
    # waits behind the same readers, on the same budget.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(
        op.f("ck_workflow_states_close_evidence_known"), "workflow_states", type_="check"
    )
    op.drop_table(_MOVES)
    op.drop_column("workflow_states", "close_evidence")
    op.drop_column("tasks", "verifier_id")
    op.drop_column("task_leases", "in_station")
    op.drop_column("task_leases", "work_round")
    op.drop_column("tasks", "work_round")
