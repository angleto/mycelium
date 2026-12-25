"""What the tests of a person's method releases build one from, in every
package that has such tests (task b2b4f38b)."""

from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import tarfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mycelium_core.archive import Content
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.services import auth as auth_svc
from mycelium_core.services import note_parts, taxonomy
from mycelium_core.services import notes as notes_svc


@dataclass(frozen=True)
class Who:
    org: uuid.UUID
    user: uuid.UUID

    def session(self, kind: str = "human_api", subject: str | None = None) -> Any:
        return tenant_session(
            str(self.org), str(self.user), actor_kind=kind, actor_subject_id=subject
        )

    def at(self, org: uuid.UUID) -> Who:
        return Who(org, self.user)


async def signup() -> Who:
    async with admin_session() as s:
        r = await auth_svc.signup(
            s,
            email=f"{uuid.uuid4().hex[:12]}@example.test",
            password=secrets.token_urlsafe(16),
            org_name="METHODS",
        )
    return Who(r.org_id, r.user_id)


async def make_project(who: Who, name: str = "Methods") -> uuid.UUID:
    async with who.session() as s:
        made = await taxonomy.create_project(s, org_id=who.org, actor_id=who.user, name=name)
        return made.id


async def make_note(who: Who, project: uuid.UUID | None, *bodies: str) -> uuid.UUID:
    async with who.session() as s:
        note = await notes_svc.create_note(
            s,
            org_id=who.org,
            actor_id=who.user,
            kind=NoteKind.text,
            project_id=project,
            title="n",
            text=bodies[0],
        )
        for body in bodies[1:]:
            await note_parts.create_part(
                s, org_id=who.org, actor_id=who.user, note_id=note.id, body=body
            )
        return note.id


def files_in(packed: bytes) -> dict[str, Content]:
    """What any program reads in the archive, not what our reader does."""
    with tarfile.open(fileobj=io.BytesIO(packed), mode="r:gz") as tar:
        return {
            m.name: Content(tar.extractfile(m).read(), bool(m.mode & 0o111))  # type: ignore[union-attr]  # every entry is a file
            for m in tar
        }


def sha256_of(text_: str | bytes) -> str:
    return hashlib.sha256(text_.encode() if isinstance(text_, str) else text_).hexdigest()


async def lock_of(who: Who, files: Mapping[str, uuid.UUID], project: str = "Methods") -> dict:
    """The lock of these notes as they are now."""
    out: dict[str, Any] = {"format": 2, "project": project, "files": {}}
    async with who.session() as s:
        for path, note in files.items():
            parts = await note_parts.list_parts(s, org_id=who.org, note_id=note)
            out["files"][path] = {
                "note": str(note),
                "sha256": sha256_of("".join(p.body for p in parts)),
                "parts": [
                    {
                        "id": str(p.id),
                        "version": p.version,
                        "bytes": len(p.body.encode()),
                        "sha256": sha256_of(p.body),
                    }
                    for p in parts
                ],
            }
    return out


def upload_of(
    lock: dict,
    version: str = "1.0.0",
    *,
    examples: Mapping[str, str] | None = None,
    **files: str | bytes,
) -> dict[str, Content]:
    """What the release's script sends: every file that comes from no note.
    ``examples`` are the ones it declares, digest by path."""
    held = {"bundle.json": b"not json, and nobody here reads it", "cases.jsonl": b"\x00\xff"}
    held |= {k: v.encode() if isinstance(v, str) else v for k, v in files.items()}
    held["methods.lock.json"] = json.dumps(lock).encode()
    named = (("bundle", "bundle.json"), ("cases", "cases.jsonl"), ("lock", "methods.lock.json"))
    held["release.json"] = json.dumps(
        {
            "format": 1,
            "version": version,
            "commit": sha256_of(version)[:40],
            **{n: {"path": p, "schema": 3, "sha256": sha256_of(held[p])} for n, p in named},
            "secret_examples": [{"path": p, "sha256": h} for p, h in (examples or {}).items()],
        }
    ).encode()
    return {path: Content(data, path.endswith(".sh")) for path, data in held.items()}


#: A release packed by the builder of the real ones from sayings nobody lives
#: by: ``tree`` is the content of its commit, ``out`` what was made of it, and
#: ``refused.jsonl`` three changes to the upload, each with its reason.
INVENTED = Path(__file__).parent / "core" / "tests" / "invented_methods"


async def invented_release(who: Who) -> tuple[uuid.UUID, dict[str, Content], dict[str, Content]]:
    """Its project, with the notes the lock names, the upload, and the files of
    the commit. The ids are made anew, so that two tests can hold them; the
    digest of the lock changes with them and nothing else does."""
    out = {p.name: p.read_bytes() for p in (INVENTED / "out").iterdir()}
    del out["refused.jsonl"]
    tree = {
        p.relative_to(INVENTED / "tree").as_posix(): p.read_bytes()
        for p in (INVENTED / "tree").rglob("*")
        if p.is_file()
    }
    before = out["lock.json"]
    renamed: dict[str, str] = {}
    written = re.sub(
        r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}",
        lambda m: renamed.setdefault(m.group(), str(uuid.uuid4())),
        before.decode(),
    ).encode()
    out["lock.json"] = written
    out["release.json"] = out["release.json"].replace(
        sha256_of(before).encode(), sha256_of(written).encode()
    )
    lock = json.loads(written)
    project = await make_project(who, lock["project"])
    async with who.session() as s:
        profile = await s.get_one(ProjectProfile, project)
        for path, locked in lock["files"].items():
            note = Note(id=uuid.UUID(locked["note"]), org_id=who.org, kind=NoteKind.text)
            s.add(note)
            await s.flush()
            s.add_all(
                NoteTag(note_id=note.id, tag_id=t, org_id=who.org)
                for t in (project, profile.client_tag_id)
            )
            left = tree[path]
            for at, part in enumerate(locked["parts"]):
                body, left = left[: part["bytes"]], left[part["bytes"] :]
                s.add(
                    NotePart(
                        id=uuid.UUID(part["id"]),
                        org_id=who.org,
                        note_id=note.id,
                        ord=at,
                        body=body.decode(),
                        version=part["version"],
                    )
                )
            if left:
                raise AssertionError(f"{path}: the lock's parts are not the whole file")
    sent = out | {path: data for path, data in tree.items() if path not in lock["files"]}
    return (
        project,
        {p: Content(b) for p, b in sent.items()},
        {p: Content(b) for p, b in tree.items()},
    )
