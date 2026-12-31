"""The releases of a person's methods: what one is built from, who receives it,
and what takes it away (task b2b4f38b).

The rows a writer reaches that are not its own are in
``test_method_release_tables.py``, under an owner that is not a superuser.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tests_methods import (
    INVENTED,
    Who,
    files_in,
    invented_release,
    lock_of,
    make_note,
    make_project,
    sha256_of,
    signup,
    upload_of,
)

from mycelium_core.archive import Content
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, method_machine_session
from mycelium_core.errors import (
    ConflictError,
    DomainError,
    ForbiddenError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.base import Base
from mycelium_core.models.methods import MethodRelease
from mycelium_core.services import auth as auth_svc
from mycelium_core.services import (
    memberships,
    method_machines,
    methods,
    note_erasure,
    note_parts,
    trash,
)
from mycelium_core.services import notes as notes_svc

#: What a recogniser takes for a secret, and no secret: written in two pieces,
#: so that this file does not hold one.
LOOKS_SECRET = "api_key = " + "a1b2c3d4e5f6a7b8c9d0"


async def _build(
    who: Who,
    project: uuid.UUID,
    uploaded: Mapping[str, Content],
) -> MethodRelease:
    async with who.session("mcp_token", "t") as s:
        return await methods.build(
            s,
            org_id=who.org,
            actor_id=who.user,
            project_id=project,
            uploaded=uploaded,
        )


async def _activate(who: Who, release: MethodRelease) -> None:
    async with who.session() as s:
        now = await methods.bundle_for(s)
        await methods.activate(
            s,
            org_id=who.org,
            actor_id=who.user,
            release_id=release.id,
            manifest_sha256=release.manifest_sha256,
            replaces=now.activation.id if now.release and now.activation else None,
        )


async def _made(who: Who, version: str = "1.0.0", **files: str) -> MethodRelease:
    """A release of one note and ``files``, in a project of its own."""
    name = f"Methods {version}"
    project = await make_project(who, name)
    note = await make_note(who, project, "# Rules\n", "One.\n")
    lock = await lock_of(who, {"R.md": note}, name)
    return await _build(who, project, upload_of(lock, version, **files))


async def _received(who: Who, kind: str = "human_api", subject: str | None = None) -> Any:
    async with who.session(kind, subject) as s:
        found = await methods.bundle_for(s)
    return found.release.id if found.release is not None else found.why_none


async def _code(work: Any) -> MessageCode:
    with pytest.raises(DomainError) as refused:
        await work
    return refused.value.code


# --- building -----------------------------------------------------------------


async def test_a_release_holds_the_files_byte_for_byte() -> None:
    """A file from a note is its parts in the lock's order with nothing between
    them, and a file of the repository is what was sent, whatever is in it:
    the bundle here is no JSON and its cases no text."""
    who = await signup()
    project = await make_project(who)
    bodies = ("# Rules\n\n", "a title of 400 characters is text\n", "è\n")
    note = await make_note(who, project, *bodies)
    sent = upload_of(await lock_of(who, {"docs/R.md": note}), **{"run.sh": "#!/bin/sh\n"})
    release = await _build(who, project, sent)
    async with who.session() as s:
        packed = await methods.pack(s, await methods.get(s, release_id=release.id))
        manifest = await methods.manifest_bytes(s, release)
    held = files_in(packed)
    assert held.pop("manifest.json").data == manifest
    assert hashlib.sha256(manifest).hexdigest() == release.manifest_sha256
    whole = "".join(bodies).encode()
    assert held == {**sent, "docs/R.md": Content(whole)}
    listed = {f["path"]: f for f in json.loads(manifest)["files"]}
    assert {p: f["sha256"] for p, f in listed.items()} == {p: c.sha256 for p, c in held.items()}
    assert listed["run.sh"]["executable"] is True
    assert release.byte_count == sum(len(c.data) for c in held.values())


async def test_a_part_whose_bytes_are_not_the_locks_stops_the_build() -> None:
    """Seen failing with the comparison taken out of ``compose``: the release
    is built with the other text."""
    who = await signup()
    project = await make_project(who)
    note = await make_note(who, project, "One.\n", "Two.\n")
    lock = await lock_of(who, {"R.md": note})
    part = lock["files"]["R.md"]["parts"][1]
    part["sha256"] = sha256_of("Three.\n")
    async with who.session("mcp_token", "t") as s:
        with pytest.raises(UnprocessableError) as refused:
            await methods.build(
                s,
                org_id=who.org,
                actor_id=who.user,
                project_id=project,
                uploaded=upload_of(lock),
            )
    assert refused.value.code is MessageCode.METHODS_PART_DIFFERS
    said = refused.value.params
    assert (said["path"], said["note"], said["part"]) == ("R.md", str(note), part["id"])


async def test_the_version_the_lock_names_is_served_though_the_note_changed() -> None:
    who = await signup()
    project = await make_project(who)
    note = await make_note(who, project, "As approved.\n", "Then binned.\n")
    lock = await lock_of(who, {"R.md": note})
    async with who.session() as s:
        first, second = await note_parts.list_parts(s, org_id=who.org, note_id=note)
        await note_parts.update_part(
            s,
            org_id=who.org,
            actor_id=who.user,
            part_id=first.id,
            expected_version=first.version,
            body="Changed since.\n",
        )
        await note_parts.trash_part(s, org_id=who.org, actor_id=who.user, part_id=second.id)
    async with who.session() as s:
        packed = await methods.export_notes(
            s,
            org_id=who.org,
            actor_id=who.user,
            project_id=project,
            lock=json.dumps(lock).encode(),
        )
        held = files_in(packed)
        assert held["R.md"].data == b"As approved.\nThen binned.\n"

    # A version that nothing holds any more stops it, and is named: the current
    # one never takes its place.
    lock["files"]["R.md"]["parts"][0]["version"] = 41
    code = await _code(_build(who, project, upload_of(lock)))
    assert code is MessageCode.METHODS_PART_GONE


@pytest.mark.parametrize("where", ["another project", "no project", "the bin", "nowhere"])
async def test_a_note_that_is_not_in_the_project_is_refused(where: str) -> None:
    """A lock holds free ids: anyone's note could be named."""
    who = await signup()
    project = await make_project(who)
    other = await make_project(who, "Other") if where == "another project" else None
    note = await make_note(who, project if where in ("the bin", "nowhere") else other, "Private.\n")
    lock = await lock_of(who, {"R.md": note})
    if where == "the bin":
        async with who.session() as s:
            await notes_svc.soft_delete_note(
                s, org_id=who.org, actor_id=who.user, note_id=note, expected_version=1
            )
    if where == "nowhere":
        lock["files"]["R.md"]["note"] = str(uuid.uuid4())
    code = await _code(_build(who, project, upload_of(lock)))
    assert code is MessageCode.METHODS_NOTE_NOT_THERE


async def test_what_the_two_files_say_is_checked() -> None:
    who = await signup()
    project = await make_project(who)
    lock = await lock_of(who, {"R.md": await make_note(who, project, "One.\n")})
    whole = upload_of(lock)

    async def refusal(uploaded: Mapping[str, Content]) -> MessageCode:
        return await _code(_build(who, project, uploaded))

    def said(**change: Any) -> dict[str, Content]:
        body = json.loads(whole["release.json"].data) | change
        return whole | {"release.json": Content(json.dumps(body).encode())}

    without = {p: c for p, c in whole.items() if p != "bundle.json"}
    assert await refusal(without) is MessageCode.METHODS_FILE_MISSING
    swapped = whole | {"bundle.json": Content(b"another")}
    assert await refusal(swapped) is MessageCode.METHODS_FILE_DIFFERS
    assert await refusal(whole | {"R.md": Content(b"x")}) is MessageCode.METHODS_PATH_IN_BOTH
    for wrong in (said(format=2), said(commit="short"), said(summary="unread")):
        assert await refusal(wrong) is MessageCode.METHODS_FILE_INVALID
    elsewhere = upload_of(lock | {"project": "Another"})
    assert await refusal(elsewhere) is MessageCode.METHODS_LOCK_PROJECT


async def test_the_same_content_is_the_same_release() -> None:
    who = await signup()
    project = await make_project(who)
    sent = upload_of(await lock_of(who, {"R.md": await make_note(who, project, "One.\n")}))
    first = await _build(who, project, sent)
    assert (await _build(who, project, sent)).id == first.id


async def test_a_day_of_new_bytes_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    who = await signup()
    project = await make_project(who)
    sent = upload_of(
        await lock_of(who, {"R.md": await make_note(who, project, "One.\n")}), blob="x" * 9000
    )
    monkeypatch.setattr(get_settings(), "method_release_daily_bytes", 15_000)
    await _build(who, project, sent)
    # The bytes already stored are not counted again.
    lock = json.loads(sent["methods.lock.json"].data)
    await _build(who, project, upload_of(lock, "1.0.1", blob="x" * 9000))
    with pytest.raises(QuotaExceededError):
        await _build(who, project, upload_of(lock, "1.0.2", blob="y" * 9000))


# --- a release made by the program that makes them -----------------------------


async def test_a_release_of_the_real_builder_comes_back_byte_for_byte() -> None:
    who = await signup()
    project, sent, tree = await invented_release(who)
    release = await _build(who, project, sent)
    async with who.session() as s:
        held = files_in(await methods.pack(s, release))
        shown = await methods.diff(s, release, None)
    del held["manifest.json"]
    assert held == sent | tree
    assert release.declared_version == json.loads(sent["release.json"].data)["version"]
    declared = json.loads(sent["release.json"].data)["secret_examples"]
    assert shown.new_examples == {e["path"] for e in declared} != set()


async def test_the_uploads_a_server_must_refuse_are_refused_by_name() -> None:
    """Changed after somebody read it, never read by anybody, and sent beside
    the note it comes from. The second is stopped by this server alone: the
    scanner of the release's own script passes it."""
    who = await signup()
    project, sent, _tree = await invented_release(who)
    lines = (INVENTED / "out" / "refused.jsonl").read_text(encoding="utf-8").splitlines()
    seen = []
    for line in map(json.loads, lines):
        changed = sent | {line["path"]: Content(line["text"].encode())}
        with pytest.raises(UnprocessableError) as refused:
            await _build(who, project, changed)
        assert refused.value.params.get("path") == line["path"], (line["about"], refused.value)
        seen.append(refused.value.code)
    assert seen == [
        MessageCode.METHODS_FILE_DIFFERS,
        MessageCode.METHODS_SECRET_FOUND,
        MessageCode.METHODS_PATH_IN_BOTH,
    ]


# --- secrets --------------------------------------------------------------------


async def test_what_looks_like_a_secret_is_refused_unless_those_bytes_are_declared() -> None:
    """What is declared is a path and a digest. By the path alone a real
    secret, added later to a file already declared, would go unseen."""
    who = await signup()
    project = await make_project(who)
    lock = await lock_of(who, {"R.md": await make_note(who, project, "One.\n")})
    text_ = f"# an example\n{LOOKS_SECRET}\n"
    path, pair = "tests/x.toml", {"tests/x.toml": sha256_of(text_)}

    async def refused(sent: Mapping[str, Content]) -> tuple[MessageCode, dict[str, Any]]:
        with pytest.raises(UnprocessableError) as found:
            await _build(who, project, sent)
        return found.value.code, found.value.params

    code, said = await refused(upload_of(lock, **{path: text_}))
    assert (code, said["path"], said["line"]) == (MessageCode.METHODS_SECRET_FOUND, path, 2)
    assert "a1b2c3" not in str(said)

    first = await _build(who, project, upload_of(lock, examples=pair, **{path: text_}))
    async with who.session() as s:
        (told,) = [f for f in await methods.files_of(s, first.id) if f.secret_example]
        assert told.path == path
        found = await methods.diff(s, first, None)
        assert (found.examples, found.new_examples) == (1, {path})

    # The bytes are stored by now: under another path they are read again, and
    # so they are where the release no longer declares them.
    for sent, where, why in (
        (upload_of(lock, "2", **{path: text_}), path, MessageCode.METHODS_SECRET_FOUND),
        (
            upload_of(lock, "3", examples=pair, **{path: text_, "src/x.toml": text_}),
            "src/x.toml",
            MessageCode.METHODS_SECRET_FOUND,
        ),
        (upload_of(lock, "4", examples=pair), path, MessageCode.METHODS_FILE_MISSING),
    ):
        code, said = await refused(sent)
        assert (code, said["path"]) == (why, where)

    # Declared by the active release too, it is not new to the person.
    await _activate(who, first)
    second = await _build(who, project, upload_of(lock, "5", examples=pair, **{path: text_}))
    async with who.session() as s:
        found = await methods.diff(s, second, await methods.active_release(s))
        assert (found.examples, found.new_examples) == (1, frozenset())


def test_a_long_text_is_read_whole_in_pieces() -> None:
    """The recogniser holds the interpreter while it reads, so a text is given
    to it in pieces: one across a cut is found, and its line is the text's."""
    line = "a line of a file with nothing in it\n"
    for at in (0, 1_700, 1_819, 1_820, 3_700):
        body = line * at + LOOKS_SECRET + "\n" + line * 200
        found = methods.secrets_in(body.encode())
        assert [f.line for f in found] == [at + 1], at
    assert methods.secrets_in(b"\xff\xfe" + LOOKS_SECRET.encode()) == []
    assert methods.secrets_in((line * 2_000).encode()) == []


# --- who receives which -----------------------------------------------------------


async def test_the_bundle_answers_the_person_and_not_the_workspace() -> None:
    """The seven who may ask. Another member is given nothing of theirs, the
    owner of the workspace and an administrator of the platform included."""
    owner, member, guest = await signup(), await signup(), await signup()
    async with owner.session() as s:
        for who, role in ((member, "member"), (guest, "guest")):
            email = (
                await s.execute(text("SELECT email FROM users WHERE id = :u"), {"u": who.user})
            ).scalar_one()
            await memberships.add_member(
                s, org_id=owner.org, actor_id=owner.user, email=email, role=role
            )
    release = await _made(owner)
    await _activate(owner, release)
    never = methods.NoBundle.never_activated

    assert await _received(owner) == release.id
    assert await _received(owner, "mcp_token", "t") == release.id  # an agent of theirs
    assert await _received(owner.at(member.org)) == release.id  # wherever it is
    assert await _received(member.at(owner.org)) is never
    assert await _received(guest.at(owner.org)) is never
    async with admin_session() as s:
        await s.execute(text("UPDATE users SET is_admin = true WHERE id = :u"), {"u": member.user})
    assert await _received(member.at(owner.org)) is never
    async with owner.session() as s:
        machine = await method_machines.register(s, person_id=owner.user, machine="laptop")
    async with method_machine_session(method_machines.digest(machine.raw)) as s:
        found = await methods.bundle_for(s)
        assert found.release is not None and found.release.id == release.id
    async with owner.session("payment_connector", "p") as s:
        with pytest.raises(ForbiddenError):
            await methods.bundle_for(s)


async def test_a_machine_reads_the_methods_and_no_other_table() -> None:
    """Every table of the catalogue, not a list written here: what a table
    with no policy, or one always true, gives to anybody is named below, so
    that a new one is a decision."""
    who = await signup()
    project = await make_project(who)
    note = await make_note(who, project, "Private.\n")
    release = await _build(who, project, upload_of(await lock_of(who, {"R.md": note})))
    await _activate(who, release)
    async with who.session() as s:
        machine = await method_machines.register(s, person_id=who.user, machine="laptop")
    read: dict[str, int] = {}
    async with method_machine_session(method_machines.digest(machine.raw)) as s:
        for table in Base.metadata.tables:
            try:
                async with s.begin_nested():
                    rows = await s.execute(text(f"SELECT count(*) FROM {table}"))  # noqa: S608 (a table of the schema)
                    read[table] = int(rows.scalar_one())
            except DBAPIError as exc:
                # No grant, or a policy that casts a workspace this caller has not.
                refusals = ("permission denied", 'invalid input syntax for type uuid: ""')
                assert any(r in str(exc) for r in refusals), (table, exc)
    held = {t for t, n in read.items() if n}
    assert {t for t in held if t.startswith("method_")} == {
        "method_releases",
        "method_release_files",
        "method_blobs",
        "method_activations",
        "method_credentials",
    }
    open_to_all = await _open_to_everybody()
    assert {t for t in held if not t.startswith("method_")} <= open_to_all
    assert "notes" not in open_to_all and "note_part" not in open_to_all

    async with who.session() as s:
        await method_machines.revoke(s, machine_id=machine.credential.id)
    async with method_machine_session(method_machines.digest(machine.raw)) as s:
        with pytest.raises(DomainError):
            await method_machines.person_of(s)


async def _open_to_everybody() -> set[str]:
    """The tables whose rows any session of the application reads: the ones
    with no row policies, and the ones with a policy always true (c964361f).
    The credential of a machine gives nothing more than being connected does."""
    async with admin_session() as s:
        return set(
            (
                await s.execute(
                    text(
                        "SELECT c.relname FROM pg_class c JOIN pg_namespace n"
                        " ON n.oid = c.relnamespace AND n.nspname = 'public'"
                        " WHERE c.relkind = 'r' AND (NOT c.relrowsecurity OR EXISTS"
                        " (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid"
                        "  AND pg_get_expr(p.polqual, p.polrelid) = 'true'))"
                    )
                )
            ).scalars()
        )


# --- activating ---------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "subject"), [("mcp_token", "t"), ("human_api", "t")])
async def test_an_agent_gives_nobody_a_release(kind: str, subject: str) -> None:
    who = await signup()
    release = await _made(who)
    async with who.session(kind, subject) as s:
        with pytest.raises(ForbiddenError):
            await methods.activate(
                s,
                org_id=who.org,
                actor_id=who.user,
                release_id=release.id,
                manifest_sha256=release.manifest_sha256,
                replaces=None,
            )
    assert await _received(who) is methods.NoBundle.never_activated


async def test_an_activation_names_what_was_read_and_what_it_replaces() -> None:
    who = await signup()
    first, second = await _made(who), await _made(who, "1.1.0")

    async def tried(release: MethodRelease, sha: str, replaces: uuid.UUID | None) -> MessageCode:
        async with who.session() as s:
            return await _code(
                methods.activate(
                    s,
                    org_id=who.org,
                    actor_id=who.user,
                    release_id=release.id,
                    manifest_sha256=sha,
                    replaces=replaces,
                )
            )

    assert await tried(first, "0" * 64, None) is MessageCode.METHODS_DIGEST_DIFFERS
    await _activate(who, first)
    changed = MessageCode.METHODS_ACTIVE_CHANGED
    assert await tried(second, second.manifest_sha256, None) is changed
    assert await tried(second, second.manifest_sha256, uuid.uuid4()) is changed
    async with who.session() as s:
        now = (await methods.bundle_for(s)).activation
    assert now is not None
    already = MessageCode.METHODS_ALREADY_ACTIVE
    assert await tried(first, first.manifest_sha256, now.id) is already
    await _activate(who, second)
    assert await _received(who) == second.id

    async with who.session() as s:
        now = (await methods.bundle_for(s)).activation
        assert now is not None
        await methods.stop(s, org_id=who.org, actor_id=who.user, activation_id=now.id)
    assert await _received(who) is methods.NoBundle.stopped


async def test_a_release_whose_stored_bytes_changed_is_not_activated() -> None:
    """The manifest a person approves names bytes. The database refuses to
    change them; here a superuser did, as a restore or a hand could."""
    who = await signup()
    release = await _made(who)
    from sqlalchemy import create_engine

    engine = create_engine(__import__("os").environ["MYCELIUM_DATABASE_URL_SYNC"])
    with engine.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))
        c.execute(
            text("UPDATE method_blobs SET data = 'other' WHERE person_id = :p AND data = 'One.\n'"),
            {"p": who.user},
        )
        changed = c.execute(
            text(
                "UPDATE method_blobs SET data = 'other' WHERE person_id = :p AND sha256 ="
                " (SELECT sha256 FROM method_release_files WHERE release_id = :r AND path = 'R.md')"
            ),
            {"p": who.user, "r": release.id},
        )
        assert changed.rowcount == 1
    engine.dispose()
    assert await _code(_activate(who, release)) is MessageCode.METHODS_CONTENT_DIFFERS


async def test_of_two_answers_at_once_one_opens_and_the_other_is_told() -> None:
    """From two workspaces, with none active: neither sees the other's row,
    and the lock of a workspace is not the other's. The index decides."""
    who, elsewhere = await signup(), await signup()
    async with elsewhere.session() as s:
        email = (
            await s.execute(text("SELECT email FROM users WHERE id = :u"), {"u": who.user})
        ).scalar_one()
        await memberships.add_member(
            s, org_id=elsewhere.org, actor_id=elsewhere.user, email=email, role="admin"
        )
    there = who.at(elsewhere.org)
    one, two = await _made(who), await _made(there)
    both = await asyncio.gather(_activate(who, one), _activate(there, two), return_exceptions=True)
    (lost,) = [r for r in both if r is not None]
    assert isinstance(lost, ConflictError), lost
    assert lost.code is MessageCode.METHODS_ACTIVE_CHANGED
    assert await _received(who) in (one.id, two.id)


# --- going away -------------------------------------------------------------------------


async def test_the_erasure_of_a_note_empties_the_releases_made_from_it() -> None:
    who = await signup()
    project = await make_project(who)
    erased, kept = (
        await make_note(who, project, "Paolo.\n"),
        await make_note(who, project, "Rules.\n"),
    )
    lock = await lock_of(who, {"P.md": erased, "R.md": kept})
    release = await _build(who, project, upload_of(lock))
    without = await _build(who, project, upload_of(await lock_of(who, {"R.md": kept}), "1.1.0"))
    await _activate(who, release)
    async with who.session() as s:
        held = await methods.holding(s, [erased])
        assert (held.releases, held.active, held.of_others) == (1, 1, 0)
        done = await note_erasure.gdpr_erase_note(
            s, org_id=who.org, actor_id=who.user, note_id=erased
        )
        assert done.method_releases_withdrawn == 1
    assert await _received(who) is methods.NoBundle.withdrawn
    async with who.session() as s:
        left = (
            await s.execute(text("SELECT string_agg(data, ''::bytea) FROM method_blobs"))
        ).scalar_one()
        assert b"Paolo" not in left and b"Rules" in left
        assert (
            await _code(methods.manifest_bytes(s, await methods.get(s, release_id=release.id)))
            is MessageCode.METHODS_WITHDRAWN
        )
    await _activate(who, without)
    assert await _received(who) == without.id


async def test_only_leaving_a_workspace_takes_the_releases_made_there() -> None:
    """Every writer of a membership: added again and given another role, the
    row stays and so do they; removed, they go."""
    who, elsewhere = await signup(), await signup()
    async with elsewhere.session() as s:
        email = (
            await s.execute(text("SELECT email FROM users WHERE id = :u"), {"u": who.user})
        ).scalar_one()
    there = who.at(elsewhere.org)

    async def add(role: str) -> None:
        async with elsewhere.session() as s:
            await memberships.add_member(
                s, org_id=elsewhere.org, actor_id=elsewhere.user, email=email, role=role
            )

    async def left() -> int:
        async with there.session() as s:
            return (await s.execute(text("SELECT count(*) FROM method_releases"))).scalar_one()

    await add("admin")
    await _activate(there, await _made(there))
    await add("member")
    assert await left() == 1
    async with elsewhere.session() as s:
        await memberships.set_member_role(
            s, org_id=elsewhere.org, actor_id=elsewhere.user, target_user_id=who.user, role="admin"
        )
    assert await left() == 1
    async with elsewhere.session() as s:
        await memberships.remove_member(
            s, org_id=elsewhere.org, actor_id=elsewhere.user, target_user_id=who.user
        )
    assert await left() == 0
    assert await _received(who) is methods.NoBundle.never_activated
    await add("admin")
    assert await left() == 0


async def test_a_note_emptied_from_the_bin_leaves_the_release_as_it_was_approved() -> None:
    who = await signup()
    project = await make_project(who)
    note = await make_note(who, project, "One.\n")
    release = await _build(who, project, upload_of(await lock_of(who, {"R.md": note})))
    await _activate(who, release)
    async with who.session() as s:
        await notes_svc.soft_delete_note(
            s, org_id=who.org, actor_id=who.user, note_id=note, expected_version=1
        )
        await trash.purge_rows(s, task_ids=[], note_ids=[note])
    assert await _received(who) == release.id


async def test_a_build_and_an_erasure_at_once_leave_no_text_behind() -> None:
    """Either the build waits and finds the note gone, or the erasure waits and
    finds the release. Without the hold on the notes a release committed after
    the erasure looked for one keeps the text."""
    who = await signup()
    project = await make_project(who)
    for _ in range(4):
        note = await make_note(who, project, f"zq{uuid.uuid4().hex}\n")
        sent = upload_of(await lock_of(who, {"R.md": note}), uuid.uuid4().hex)

        async def erase(note_id: uuid.UUID = note) -> None:
            async with who.session() as s:
                await note_erasure.gdpr_erase_note(
                    s, org_id=who.org, actor_id=who.user, note_id=note_id
                )

        built, _done = await asyncio.gather(
            _build(who, project, sent), erase(), return_exceptions=True
        )
        assert _done is None, _done
        async with who.session() as s:
            kept = await s.execute(
                text("SELECT count(*) FROM method_release_files WHERE note_id = :n"), {"n": note}
            )
            assert kept.scalar_one() == 0
        if isinstance(built, DomainError):
            assert built.code is MessageCode.METHODS_NOTE_NOT_THERE


async def test_a_personal_workspace_makes_no_release_and_is_not_made_of_an_active_one() -> None:
    who = await signup()
    release = await _made(who)
    await _activate(who, release)

    async def mark(personal: bool) -> None:
        async with admin_session() as s:
            await auth_svc.set_workspace_personal(
                s, user_id=who.user, org_id=who.org, personal=personal
            )

    with pytest.raises(DomainError) as refused:
        await mark(True)
    assert refused.value.code is MessageCode.WORKSPACE_PERSONAL_METHODS_ACTIVE
    assert refused.value.params == {"version": "1.0.0"}
    async with who.session() as s:
        now = (await methods.bundle_for(s)).activation
        assert now is not None
        await methods.stop(s, org_id=who.org, actor_id=who.user, activation_id=now.id)
    await mark(True)
    assert await _code(_activate(who, release)) is MessageCode.METHODS_PERSONAL_WORKSPACE
    assert await _code(_made(who, "2.0.0")) is MessageCode.METHODS_PERSONAL_WORKSPACE


async def test_lock_format_3_is_accepted() -> None:
    who = await signup()
    project = await make_project(who, "Format3Proj")
    note = await make_note(who, project, "# Rules\n", "Body.\n")
    lock = await lock_of(who, {"R.md": note}, "Format3Proj")
    lock["format"] = 3
    release = await _build(who, project, upload_of(lock, "1.0.0"))
    assert release.declared_version == "1.0.0"
