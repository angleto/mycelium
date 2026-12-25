"""The method tables under an owner that is not a superuser (task b2b4f38b).

In production the tables' owner is held by the row policies like everybody
(docs/adr/0015); in CI and on a laptop it is a superuser, whom they do not
hold. A write the policies hide touches no row and raises nothing, so five
writes that reach rows of another person would be green here and do nothing
there. Every test below gives the tables and their functions to a plain role,
inside one transaction that is rolled back, and speaks as the application.

Observed with policies keyed by person alone, on the same data (25 December
2026): an erasure reached 0 of 2 releases, the sweep 0 of 1, a member removed
left both releases and the open activation, a release of another workspace
could not be closed, and a machine's credential was not found.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from mycelium_core.models.methods import (
    MethodActivation,
    MethodBlob,
    MethodCredential,
    MethodRelease,
    MethodReleaseFile,
)

TABLES = tuple(
    m.__tablename__
    for m in (MethodRelease, MethodBlob, MethodReleaseFile, MethodActivation, MethodCredential)
)
OWNER = "methods_plain_owner"
APP = "mycelium_app"
LIVE, EXPIRED, REVOKED = "aa", "bb", "cc"


@dataclass
class _World:
    """Two workspaces. ``person`` is a member of ``here`` and owns ``there``;
    ``other`` owns ``here``. The active release of ``person`` is of ``here`` and
    holds ``note``."""

    c: sa.Connection
    here: uuid.UUID = field(default_factory=uuid.uuid4)
    there: uuid.UUID = field(default_factory=uuid.uuid4)
    person: uuid.UUID = field(default_factory=uuid.uuid4)
    other: uuid.UUID = field(default_factory=uuid.uuid4)
    note: uuid.UUID = field(default_factory=uuid.uuid4)
    active: uuid.UUID = field(default_factory=uuid.uuid4)

    def run(self, sql: str, **kw: Any) -> Any:
        return self.c.execute(sa.text(sql), kw)

    def one(self, sql: str, **kw: Any) -> Any:
        return self.run(sql, **kw).scalar_one()

    def superuser(self) -> None:
        self.run("RESET SESSION AUTHORIZATION")

    def session(
        self,
        org: uuid.UUID | None = None,
        user: uuid.UUID | None = None,
        *,
        kind: str = "human_api",
        subject: str = "",
        token: str = "",
    ) -> None:
        """Speak as the application, for this caller."""
        self.superuser()
        self.run(f"SET LOCAL SESSION AUTHORIZATION {APP}")
        for name, value in (
            ("app.current_org", org or ""),
            ("app.current_user", user or ""),
            ("app.current_actor_kind", kind),
            ("app.current_actor_subject", subject),
            ("app.current_method_token", token),
        ):
            self.run("SELECT set_config(:n, :v, true)", n=name, v=str(value))

    def release(self, org: uuid.UUID, person: uuid.UUID, *, note: uuid.UUID | None, age: int = 0):
        """A release of two files, one from ``note``, ``age`` days old."""
        rid, sha = uuid.uuid4(), uuid.uuid4().hex * 2
        self.run(
            "INSERT INTO method_releases (id, org_id, person_id, project_id, declared_version,"
            " declared_commit, manifest, manifest_sha256, file_count, byte_count, created_at)"
            " VALUES (:r, :o, :p, :o, '1', repeat('a', 40), 'm', :s, 1, 1,"
            " now() - make_interval(days => :age))",
            r=rid,
            o=org,
            p=person,
            s=sha,
            age=age,
        )
        self.run(
            "INSERT INTO method_blobs (org_id, person_id, sha256, data) VALUES (:o, :p, :s, 'x')",
            o=org,
            p=person,
            s=sha,
        )
        self.run(
            "INSERT INTO method_release_files (release_id, org_id, person_id, path, sha256, size,"
            " executable, secret_example, note_id)"
            " VALUES (:r, :o, :p, 'a', :s, 1, false, false, :n)",
            r=rid,
            o=org,
            p=person,
            s=sha,
            n=note,
        )
        return rid

    def open(self, release: uuid.UUID, org: uuid.UUID, person: uuid.UUID) -> None:
        self.run(
            "INSERT INTO method_activations (id, release_id, org_id, person_id)"
            " VALUES (:i, :r, :o, :p)",
            i=uuid.uuid4(),
            r=release,
            o=org,
            p=person,
        )

    def was_active(self, release: uuid.UUID, *, days: int) -> None:
        """An activation of it that ended so many days ago, written past the
        trigger, which says when one opens and ends."""
        self.superuser()
        self.run("SET LOCAL session_replication_role = replica")
        self.run(
            "INSERT INTO method_activations"
            " (id, release_id, org_id, person_id, opened_at, ended_at, end_reason)"
            " VALUES (:i, :r, :o, :p, now() - make_interval(days => :d + 1),"
            " now() - make_interval(days => :d), 'replaced')",
            i=uuid.uuid4(),
            r=release,
            o=self.here,
            p=self.person,
            d=days,
        )
        self.run("SET LOCAL session_replication_role = origin")

    def counts(self) -> dict[str, int]:
        """What there is, read past every policy."""
        self.superuser()
        return {
            t: self.one(f"SELECT count(*) FROM {t} WHERE person_id = :p", p=self.person)  # noqa: S608 (the tables above)
            for t in TABLES
        }

    def refused(self, sql: str, **kw: Any) -> str:
        """What the database answers to a statement it refuses."""
        with pytest.raises(DBAPIError) as raised, self.c.begin_nested():
            self.run(sql, **kw)
        return str(raised.value.orig)


@pytest.fixture
def world() -> Iterator[_World]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        with engine.connect() as c, c.begin() as tx:
            w = _World(c)
            w.run(f"CREATE ROLE {OWNER} NOLOGIN NOSUPERUSER NOBYPASSRLS")
            w.run(f"GRANT CREATE, USAGE ON SCHEMA public TO {OWNER}")
            w.run(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {OWNER}")
            w.run(f"GRANT UPDATE ON organizations TO {OWNER}")
            functions = c.execute(
                sa.text(
                    "SELECT p.oid::regprocedure::text FROM pg_proc p"
                    " WHERE p.prosrc LIKE '%method\\_%' AND p.prokind = 'f'"
                )
            ).scalars()
            for fn in list(functions):
                w.run(f"ALTER FUNCTION {fn} OWNER TO {OWNER}")
            for table in TABLES:
                w.run(f"ALTER TABLE {table} OWNER TO {OWNER}")
            for table, policy in c.execute(
                sa.text(
                    "SELECT tablename, policyname FROM pg_policies"
                    " WHERE policyname ~ '^method_.*_upkeep$'"
                )
            ).all():
                w.run(f"ALTER POLICY {policy} ON {table} TO {OWNER}")
            w.run("SET LOCAL session_replication_role = replica")
            for user in (w.person, w.other):
                w.run(
                    "INSERT INTO users (id, email, password_hash, handle, authority_since)"
                    " VALUES (:u, :e, 'x', :h, now())",
                    u=user,
                    e=f"{user.hex}@example.test",
                    h=f"h{user.hex[:12]}",
                )
            for org in (w.here, w.there):
                w.run("INSERT INTO organizations (id, name) VALUES (:o, 'methods')", o=org)
            for org, user, role in (
                (w.here, w.person, "member"),
                (w.there, w.person, "owner"),
                (w.here, w.other, "owner"),
            ):
                w.run(
                    "INSERT INTO memberships (org_id, user_id, role, authority_since)"
                    " VALUES (:o, :u, :r, now())",
                    o=org,
                    u=user,
                    r=role,
                )
            w.active = w.release(w.here, w.person, note=w.note)
            w.open(w.active, w.here, w.person)
            for token, days, gone in ((LIVE, 1, False), (EXPIRED, -1, False), (REVOKED, 1, True)):
                w.run(
                    "INSERT INTO method_credentials"
                    " (id, person_id, machine, token_sha256, expires_at, revoked_at)"
                    " VALUES (:i, :p, 'm', decode(:t, 'hex'), now() + make_interval(days => :d),"
                    " CASE WHEN :g THEN now() END)",
                    i=uuid.uuid4(),
                    p=w.person,
                    t=token,
                    d=days,
                    g=gone,
                )
            w.run("SET LOCAL session_replication_role = origin")
            yield w
            tx.rollback()
    finally:
        engine.dispose()


def _declare_erased(w: _World, note: uuid.UUID) -> None:
    """As an erasure does before it deletes (``activity_log_open_erasure``)."""
    w.superuser()
    w.run(
        "INSERT INTO activity_log_erasure_pending (org_id, kind, entity_id)"
        " VALUES (:o, 'note', :n)",
        o=w.here,
        n=note,
    )


def test_the_owner_here_is_held_by_the_policies(world: _World) -> None:
    """The instrument: as a superuser every test below would be green whatever
    the policies say."""
    world.run(f"SET LOCAL SESSION AUTHORIZATION {OWNER}")
    assert world.one("SELECT count(*) FROM method_releases") == 0
    world.superuser()
    assert world.one("SELECT count(*) FROM method_releases WHERE org_id = :o", o=world.here) == 1


def test_an_erasure_reaches_the_release_of_another_person(world: _World) -> None:
    w = world
    kept = w.release(w.here, w.person, note=uuid.uuid4())
    _declare_erased(w, w.note)
    w.session(w.here, w.other)
    held = w.run(
        "SELECT releases, active, of_others FROM method_releases_holding(ARRAY[:n]::uuid[])",
        n=w.note,
    ).one()
    assert tuple(held) == (1, 1, 1)
    assert w.one("SELECT method_releases_withdraw()") == 1
    left = w.counts()
    assert (left["method_releases"], left["method_release_files"], left["method_blobs"]) == (
        2,
        1,
        1,
    )
    row = w.run("SELECT manifest, emptied_why FROM method_releases WHERE id = :r", r=w.active)
    assert tuple(row.one()) == (None, "withdrawn")
    assert (
        w.one("SELECT end_reason FROM method_activations WHERE release_id = :r", r=w.active)
        == "withdrawn"
    )
    assert w.one("SELECT manifest FROM method_releases WHERE id = :r", r=kept) is not None


def test_the_same_bytes_elsewhere_are_not_withdrawn(world: _World) -> None:
    """A member who erases a note of theirs holding the text of a short,
    well-known file would withdraw everybody else's active release."""
    w = world
    theirs = uuid.uuid4()
    mine = w.release(w.here, w.other, note=theirs)
    w.run(
        "INSERT INTO method_blobs (org_id, person_id, sha256, data)"
        " SELECT org_id, :p, sha256, data FROM method_blobs WHERE person_id = :q",
        p=w.other,
        q=w.person,
    )
    w.run(
        "INSERT INTO method_release_files (release_id, org_id, person_id, path, sha256, size,"
        " executable, secret_example, note_id)"
        " SELECT :r, org_id, :q, 'same', sha256, 1, false, false, :n"
        "   FROM method_release_files WHERE release_id = :a",
        r=mine,
        q=w.other,
        n=theirs,
        a=w.active,
    )
    _declare_erased(w, theirs)
    w.session(w.here, w.other)
    assert w.one("SELECT method_releases_withdraw()") == 1
    w.superuser()
    assert w.one("SELECT emptied_at FROM method_releases WHERE id = :r", r=w.active) is None


def test_nothing_is_withdrawn_for_a_note_that_is_not_being_erased(world: _World) -> None:
    w = world
    w.session(w.here, w.other)
    assert "declared and deleted" in w.refused("SELECT method_releases_withdraw()")
    w.superuser()
    w.run("SET LOCAL session_replication_role = replica")
    w.run(
        "INSERT INTO notes (id, org_id, kind) VALUES (:n, :o, 'text')",
        n=w.note,
        o=w.here,
    )
    w.run("SET LOCAL session_replication_role = origin")
    _declare_erased(w, w.note)
    w.session(w.here, w.other)
    assert "declared and deleted" in w.refused("SELECT method_releases_withdraw()")


def test_who_leaves_takes_their_releases_along(world: _World) -> None:
    w = world
    elsewhere = w.release(w.there, w.person, note=None)
    w.superuser()
    w.run("DELETE FROM memberships WHERE org_id = :o AND user_id = :p", o=w.here, p=w.person)
    left = w.counts()
    assert left == {
        "method_releases": 1,
        "method_blobs": 1,
        "method_release_files": 1,
        "method_activations": 0,
        "method_credentials": 3,
    }
    assert w.one("SELECT id FROM method_releases WHERE person_id = :p", p=w.person) == elsewhere


def test_a_role_that_changes_takes_nothing_along(world: _World) -> None:
    w = world
    w.superuser()
    w.run(
        "UPDATE memberships SET role = 'admin' WHERE org_id = :o AND user_id = :p",
        o=w.here,
        p=w.person,
    )
    assert w.counts()["method_releases"] == 1


def test_the_sweep_run_by_the_owner_reaches_everybodys(world: _World) -> None:
    w = world
    old = w.release(w.here, w.person, note=None, age=40)
    young = w.release(w.here, w.person, note=None, age=20)
    w.session(w.here, w.other, kind="system")
    assert w.one("SELECT method_releases_expire(30, 90)") == 1
    w.superuser()
    left = set(w.run("SELECT id FROM method_releases WHERE org_id = :o", o=w.here).scalars())
    assert left == {w.active, young} and old not in left
    w.session(w.here, w.other, kind="system")
    for unused, ended in ((6, 90), (30, 29), (None, 90)):
        said = w.refused("SELECT method_releases_expire(:a, :b)", a=unused, b=ended)
        assert "is kept 7 days at least" in said


def test_a_release_past_its_days_keeps_its_row_and_its_history(world: _World) -> None:
    """What a person's sessions received on a day is told years later, by a row
    that holds no text. The days start from the last end, and one in use has
    none, however long ago it was in use the time before."""
    w = world
    past, kept, back = (w.release(w.here, w.person, note=uuid.uuid4(), age=300) for _ in range(3))
    for release, days in ((past, 200), (past, 91), (kept, 89), (back, 200), (back, 10)):
        w.was_active(release, days=days)
    w.was_active(w.active, days=200)
    shared = w.one("SELECT sha256 FROM method_release_files WHERE release_id = :r", r=kept)
    w.run(
        "INSERT INTO method_release_files (release_id, org_id, person_id, path, sha256, size,"
        " executable, secret_example) VALUES (:r, :o, :p, 'b', :s, 1, false, false)",
        r=past,
        o=w.here,
        p=w.person,
        s=shared,
    )
    note = w.one(
        "SELECT note_id FROM method_release_files WHERE release_id = :r AND path = 'a'", r=past
    )
    w.session(w.here, w.other, kind="system")
    assert w.one("SELECT method_releases_expire(30, 90)") == 1
    assert w.one("SELECT method_releases_expire(30, 90)") == 0
    assert w.counts() == {
        "method_releases": 4,
        "method_blobs": 3,
        "method_release_files": 3,
        "method_activations": 7,
        "method_credentials": 3,
    }
    row = w.run("SELECT id, manifest FROM method_releases WHERE emptied_why = 'expired'").one()
    assert tuple(row) == (past, None)
    assert w.one("SELECT count(*) FROM method_blobs WHERE sha256 = :s", s=shared) == 1

    # It holds no note any more: an erasure neither counts it nor changes why it is empty.
    _declare_erased(w, note)
    w.session(w.here, w.other)
    held = w.run(
        "SELECT releases, active, of_others FROM method_releases_holding(ARRAY[:n]::uuid[])",
        n=note,
    )
    assert tuple(held.one()) == (0, 0, 0)
    assert w.one("SELECT method_releases_withdraw()") == 0
    w.superuser()
    assert w.one("SELECT emptied_why FROM method_releases WHERE id = :r", r=past) == "expired"


def test_a_release_of_another_workspace_takes_the_place_of_the_active_one(world: _World) -> None:
    w = world
    there = w.release(w.there, w.person, note=None)
    w.session(w.there, w.person)
    ended = w.run(
        "UPDATE method_activations SET ended_at = now(), end_reason = 'replaced'"
        " WHERE person_id = :p AND ended_at IS NULL",
        p=w.person,
    )
    assert ended.rowcount == 1
    w.open(there, w.there, w.person)
    assert w.one("SELECT release_id FROM method_activations WHERE ended_at IS NULL") == there


def test_a_machine_is_found_from_its_digest_and_reads_the_active_release(world: _World) -> None:
    w = world
    w.release(w.here, w.person, note=None)
    seen = {}
    for token in (LIVE, EXPIRED, REVOKED, "dd"):
        w.session(kind="method_machine", token=token)
        seen[token] = (
            w.one("SELECT method_person()"),
            *(w.one(f"SELECT count(*) FROM {t}") for t in TABLES[:4]),  # noqa: S608 (the tables above)
        )
    assert seen[LIVE] == (w.person, 1, 1, 1, 1)
    assert {seen[t] for t in (EXPIRED, REVOKED, "dd")} == {(None, 0, 0, 0, 0)}


@pytest.mark.parametrize("upkeep", [False, True], ids=["as it is", "opening the upkeep by hand"])
def test_the_owner_of_the_workspace_reads_and_writes_nothing_of_a_member(
    world: _World, upkeep: bool
) -> None:
    w = world
    w.session(w.here, w.other)
    if upkeep:
        w.run("SELECT set_config('app.methods_upkeep', :o, true)", o=str(w.here))
    for table in TABLES:
        assert w.one(f"SELECT count(*) FROM {table}") == 0  # noqa: S608 (the tables above)
    assert "row-level security" in w.refused(
        "INSERT INTO method_blobs (org_id, person_id, sha256, data) VALUES (:o, :p, 'z', 'x')",
        o=w.here,
        p=w.person,
    )


@pytest.mark.parametrize(
    ("kind", "subject"),
    [("mcp_token", "t"), ("human_api", "t"), ("human_stdio", ""), ("system", "")],
)
def test_only_the_person_opens_or_ends_an_activation(
    world: _World, kind: str, subject: str
) -> None:
    """Also with the upkeep opened by hand: an agent would end the activation
    of its own person as an erasure does."""
    w = world
    w.session(w.here, w.person, kind=kind, subject=subject)
    w.run("SELECT set_config('app.methods_upkeep', :o, true)", o=str(w.here))
    for reason in ("stopped", "replaced", "withdrawn"):
        said = w.refused(
            "UPDATE method_activations SET ended_at = now(), end_reason = :r"
            " WHERE ended_at IS NULL",
            r=reason,
        )
        assert "by its person" in said or "only an erasure" in said
    w.session(w.here, w.person)
    w.run("UPDATE method_activations SET ended_at = now(), end_reason = 'stopped'")
    w.session(w.here, w.person, kind=kind, subject=subject)
    assert "by its person" in w.refused(
        "INSERT INTO method_activations (id, release_id, org_id, person_id)"
        " VALUES (:i, :r, :o, :p)",
        i=uuid.uuid4(),
        r=w.active,
        o=w.here,
        p=w.person,
    )


def test_a_release_is_neither_rewritten_nor_deleted_by_the_application(world: _World) -> None:
    w = world
    w.session(w.here, w.person)
    for sql in (
        "UPDATE method_blobs SET data = 'y'",
        "UPDATE method_release_files SET path = 'b'",
        "UPDATE method_releases SET declared_version = '2'",
        *(f"DELETE FROM {t}" for t in TABLES),  # noqa: S608 (the tables above)
    ):
        assert "permission denied" in w.refused(sql), sql
    # The grants are one hand; the triggers hold whoever has them.
    w.superuser()
    w.run(f"SET LOCAL SESSION AUTHORIZATION {OWNER}")
    w.run("SELECT set_config('app.methods_upkeep', :o, true)", o=str(w.here))
    for sql in (
        "UPDATE method_blobs SET data = 'y'",
        "UPDATE method_release_files SET path = 'b'",
        "UPDATE method_releases SET declared_version = '2'",
    ):
        assert "written once" in w.refused(sql), sql


def test_a_personal_workspace_has_no_active_release_from_either_side(world: _World) -> None:
    """docs/adr/0101. The two triggers take locks that conflict on the
    workspace's row, so of two writers at once one sees the other."""
    w = world
    there = w.release(w.there, w.person, note=None)
    end = "UPDATE method_activations SET ended_at = now(), end_reason = 'stopped'"
    mark = "UPDATE organizations SET personal_owner_id = :p WHERE id = :o"
    w.session(w.there, w.person)
    w.run(f"{end} WHERE ended_at IS NULL")
    w.open(there, w.there, w.person)
    w.superuser()
    assert "workspace.personal_methods_active" in w.refused(mark, p=w.person, o=w.there)
    w.session(w.there, w.person)
    w.run(f"{end} WHERE ended_at IS NULL")
    w.superuser()
    w.run(mark, p=w.person, o=w.there)
    w.session(w.there, w.person)
    said = w.refused(
        "INSERT INTO method_activations (id, release_id, org_id, person_id)"
        " VALUES (:i, :r, :o, :p)",
        i=uuid.uuid4(),
        r=there,
        o=w.there,
        p=w.person,
    )
    assert "methods.personal_workspace" in said


def test_the_functions_of_the_owner_are_closed_to_everybody_else(world: _World) -> None:
    rows = world.run(
        "SELECT proname, prosecdef, proconfig, proacl::text FROM pg_proc"
        " WHERE proname IN ('method_releases_holding', 'method_releases_withdraw',"
        " 'method_releases_expire')"
    ).all()
    assert len(rows) == 3
    for name, definer, config, acl in rows:
        assert definer, name
        assert any(x.startswith("search_path=") for x in config), name
        granted = {g.split("=")[0] for g in acl.strip("{}").split(",")}
        assert "" not in granted and APP in granted, (name, acl)
