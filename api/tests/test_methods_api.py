"""A person's methods at the doors a caller uses: an agent exports and builds
over a single-use command, the person approves on the page of the decision, a
machine reads what was approved with a credential of its own (task b2b4f38b).
"""

from __future__ import annotations

import hashlib
import io
import re
import shlex
import tarfile
import uuid
from collections.abc import Mapping
from typing import Any

from fastapi.routing import APIRoute
from httpx import AsyncClient, Response
from test_person_confirmations import (  # type: ignore[import-not-found]
    _answer,
    _client,
    _confirm,
    _option,
    _Person,
    _show,
    _signup,
)
from tests_helpers import as_agent
from tests_methods import (
    Who,
    files_in,
    invented_release,
    lock_of,
    make_note,
    make_project,
    sha256_of,
    upload_of,
)

from mycelium_api.main import app
from mycelium_core.archive import Content
from mycelium_mcp.gateway import execute_tool


def _who(p: _Person) -> Who:
    return Who(uuid.UUID(p.org), p.user_id)


async def _tool(p: _Person, tool: str, **arguments: Any) -> dict[str, Any]:
    """``tool`` called by an agent of the person's."""
    async with as_agent(await p.model_token(p.org)):
        out: dict[str, Any] = await execute_tool(tool, arguments)
    return out


def _sent(files: Mapping[str, Content]) -> bytes:
    """A tar.gz as ``tar czf`` writes it, not as our own writer does."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, content in files.items():
            info = tarfile.TarInfo(f"./{path}")
            info.size, info.mode = len(content.data), 0o755 if content.executable else 0o644
            tar.addfile(info, io.BytesIO(content.data))
    return out.getvalue()


async def _run(c: AsyncClient, granted: dict[str, Any], **sent: Any) -> Response:
    """The request the command makes, with ``sent`` where it names a file."""
    words = shlex.split(granted["curl"].replace("\\\n", " "))
    url = next(w for w in words if w.startswith("http"))
    (bearer,) = [w for w in words if w.startswith("Authorization: ")]
    path = url[url.index("/methods/") :]
    return await c.post(path, headers={"Authorization": bearer.partition(": ")[2]}, **sent)


async def _release(p: _Person, version: str = "1.0.0") -> dict[str, Any]:
    """A release of one note, built through the source-based service."""
    from mycelium_core.db import tenant_session
    from mycelium_core.services import methods as methods_svc

    who = _who(p)
    project = await make_project(who, f"Methods {version}")
    note = await make_note(who, project, f"Rules of {version}.\n")
    sent = upload_of(await lock_of(who, {"R.md": note}, f"Methods {version}"), version)
    async with tenant_session(org_id=str(who.org), user_id=str(who.user)) as s:
        rel = await methods_svc.build(
            s, org_id=who.org, actor_id=who.user, project_id=project, uploaded=sent
        )
        await s.commit()
    return {
        "id": str(rel.id),
        "manifest_sha256": rel.manifest_sha256,
        "version": rel.declared_version,
    }


async def _propose(p: _Person, release: dict[str, Any]) -> dict[str, Any]:
    now = (await p.c.get("/methods/active", headers=p.h())).json()
    out = await _tool(
        p,
        "methods_activate",
        release_id=release["id"],
        manifest_sha256=release["manifest_sha256"],
        **({"replaces": now["activation_id"]} if now["activation_id"] else {}),
    )
    assert out.get("status") == "pending", out
    return out


async def _kit(p: _Person, machine: str = "laptop") -> dict[str, str]:
    """The ceremony of a machine, and the headers it asks with from then on."""
    opened = (await p.c.post("/auth/device/authorize", json={"client": "methods_kit"})).json()
    assert opened["verification_path"] == "/settings/methods"
    said = await p.c.post(
        "/auth/device/approve", headers=p.h(), json={"user_code": opened["user_code"]}
    )
    assert said.status_code == 204, said.text
    # The door of an assistant gives nothing for it, and does not spend it.
    other = await p.c.post("/auth/device/token", json={"device_code": opened["device_code"]})
    assert other.json()["code"] == "auth.device_code_invalid", other.text
    made = await p.c.post(
        "/methods/machines", json={"device_code": opened["device_code"], "machine": machine}
    )
    assert made.status_code == 201, made.text
    return {"Authorization": f"Bearer {made.json()['secret']}"}


async def test_from_the_notes_to_a_machine_byte_for_byte() -> None:
    async with _client() as c:
        p = await _signup(c)
        project, sent, tree = await invented_release(_who(p))
        from_notes = {path: body for path, body in tree.items() if path not in sent}

        # The agent takes the notes the lock names, with a command it runs once.
        granted = await _tool(p, "notes_export_capability", project_id=str(project))
        got = await _run(c, granted, content=sent["lock.json"].data)
        assert got.status_code == 200, got.text
        exported = files_in(got.content)
        del exported["manifest.json"]
        assert exported == from_notes
        again = await _run(c, granted, content=sent["lock.json"].data)
        assert again.status_code == 401, again.text

        from mycelium_core.db import tenant_session
        from mycelium_core.services import methods as methods_svc

        async with tenant_session(org_id=str(p.org), user_id=str(p.user_id)) as s:
            rel = await methods_svc.build(
                s, org_id=uuid.UUID(p.org), actor_id=p.user_id, project_id=project, uploaded=sent
            )
            await s.commit()
        release = {
            "id": str(rel.id),
            "manifest_sha256": rel.manifest_sha256,
            "version": rel.declared_version,
        }

        # What it changes, read before it is proposed.
        shown = await _tool(p, "methods_diff", release_id=release["id"])
        assert shown["files_changed"] == len(sent | tree) and shown["against"] is None
        assert (shown["secret_examples"], shown["secret_examples_new"]) == (1, 1)
        (found,) = shown["findings"]
        assert found["new"] and found["line"] and "crumbs" not in str(shown)

        prop = await _propose(p, release)
        assert (await c.get("/methods/active", headers=p.h())).json()["release"] is None
        page = (await _show(p, prop["decision_id"])).json()
        assert release["manifest_sha256"] in str(page)
        assert "crumbs" not in str(page)
        answered = await _confirm(p, prop["decision_id"])
        assert answered.status_code == 200, answered.text
        active = (await c.get("/methods/active", headers=p.h())).json()
        assert active["release"]["id"] == release["id"]

        kit = await _kit(p)
        manifest = await c.get("/methods/manifest", headers=kit)
        assert hashlib.sha256(manifest.content).hexdigest() == release["manifest_sha256"]
        whole = await c.get("/methods/archive", headers=kit)
        held = files_in(whole.content)
        assert held.pop("manifest.json").data == manifest.content
        assert held == sent | tree
        same = await c.get(
            "/methods/manifest", headers=kit | {"If-None-Match": manifest.headers["etag"]}
        )
        assert (same.status_code, same.content) == (304, b"")
        # And the person's own sessions and agents, with theirs.
        agent = {
            "Authorization": f"Bearer {await p.model_token(p.org)}",
            "X-Workspace-Id": p.org,
        }
        for headers in (p.h(), agent):
            mine = await c.get("/methods/manifest", headers=headers)
            assert mine.content == manifest.content, mine.text


async def test_a_machine_opens_no_other_door() -> None:
    """Every route that reads: with a machine's credential it answers what it
    answers to a bearer nobody has. The two that serve the methods are first
    seen answering something else."""
    async with _client() as c:
        p = await _signup(c)
        note = (
            await c.post(
                "/notes", headers=p.h(), json={"kind": "text", "title": "t", "text": "Private."}
            )
        ).json()
        kit = await _kit(p)
        nobody = {"Authorization": "Bearer mycelium_xxx_" + "x" * 43}
        told, asked = {}, 0
        for route in app.routes:
            if not isinstance(route, APIRoute) or "GET" not in route.methods:
                continue
            path = re.sub(r"\{note_id[^}]*\}", note["id"], route.path)
            path = re.sub(r"\{[^}]*\}", str(uuid.uuid4()), path)
            asked += 1
            seen = [
                (await c.get(path, headers=h | {"X-Workspace-Id": p.org})).status_code
                for h in (kit, nobody)
            ]
            if seen[0] != seen[1]:
                told[route.path] = seen
        assert told == {"/methods/manifest": [404, 401], "/methods/archive": [404, 401]}, told
        assert asked > 100
        refused = await c.get(f"/notes/{note['id']}", headers=kit | {"X-Workspace-Id": p.org})
        assert refused.status_code == 401
        written = await c.post("/methods/stop", headers=kit, json={"activation_id": note["id"]})
        assert written.status_code == 401


async def test_a_machine_learns_that_the_person_stopped_and_that_it_was_revoked() -> None:
    async with _client() as c:
        p = await _signup(c)
        kit = await _kit(p, "forge")
        none = await c.get("/methods/manifest", headers=kit)
        assert (none.status_code, none.json()["params"]["reason"]) == (404, "never_activated")
        release = await _release(p)
        await _confirm(p, (await _propose(p, release))["decision_id"])
        assert (await c.get("/methods/manifest", headers=kit)).status_code == 200
        (machine,) = (await c.get("/methods/machines", headers=p.h())).json()["machines"]
        assert machine["machine"] == "forge"
        assert machine["last_served_sha256"] == release["manifest_sha256"]

        now = (await c.get("/methods/active", headers=p.h())).json()
        proposed = await _tool(p, "methods_stop", activation_id=now["activation_id"])
        assert proposed["status"] == "pending", proposed
        await _confirm(p, proposed["decision_id"])
        stopped = await c.get("/methods/archive", headers=kit)
        assert (stopped.status_code, stopped.json()["params"]["reason"]) == (404, "stopped")
        # The person reads which machine has learned it, though it was refused.
        (learned,) = (await c.get("/methods/machines", headers=p.h())).json()["machines"]
        assert learned["last_served_sha256"] is None
        assert learned["last_asked_at"] > machine["last_asked_at"]

        gone = await c.post(
            "/methods/machines/revoke", headers=p.h(), json={"machine_id": machine["id"]}
        )
        assert gone.json()["machines"] == [], gone.text
        assert (await c.get("/methods/manifest", headers=kit)).status_code == 401


async def test_an_agent_neither_activates_nor_answers_for_the_person() -> None:
    async with _client() as c:
        p = await _signup(c)
        release = await _release(p)
        agent = {
            "Authorization": f"Bearer {await p.model_token(p.org)}",
            "X-Workspace-Id": p.org,
        }
        act = {"release_id": release["id"], "manifest_sha256": release["manifest_sha256"]}
        refused = await c.post("/methods/activate", headers=agent, json=act)
        assert refused.status_code == 403, refused.text
        assert (await c.get("/methods/active", headers=p.h())).json()["release"] is None
        # And the person does, by their own session, with no proposal.
        done = await c.post("/methods/activate", headers=p.h(), json=act)
        assert done.status_code == 200, done.text


async def test_an_approval_of_what_is_no_longer_so_is_refused() -> None:
    """The person read a difference against a release that is not the active
    one any more: what would change is another thing."""
    async with _client() as c:
        p = await _signup(c)
        first, second = await _release(p), await _release(p, "2.0.0")
        prop = await _propose(p, second)
        by_hand = {"release_id": first["id"], "manifest_sha256": first["manifest_sha256"]}
        done = await c.post("/methods/activate", headers=p.h(), json=by_hand)
        assert done.status_code == 200, done.text
        late = await _confirm(p, prop["decision_id"])
        assert late.status_code in (409, 422), late.text
        now = (await c.get("/methods/active", headers=p.h())).json()
        assert now["release"]["id"] == first["id"]

        # Over the digest of another archive: refused before anybody is asked.
        odd = await _tool(
            p,
            "methods_activate",
            release_id=second["id"],
            manifest_sha256="0" * 64,
            replaces=now["activation_id"],
        )
        assert odd["error"]["code"] == "methods.digest_differs", odd


async def test_a_declined_proposal_gives_nothing() -> None:
    async with _client() as c:
        p = await _signup(c)
        prop = await _propose(p, await _release(p))
        shown = (await _show(p, prop["decision_id"])).json()
        no = _option(shown, "answer")["key"]
        said = await _answer(p, prop["decision_id"], shown["digest"], no)
        assert said.status_code == 200, said.text
        assert (await c.get("/methods/active", headers=p.h())).json()["release"] is None


async def test_source_build_and_unit_diff_end_to_end() -> None:
    async with _client() as c:
        p = await _signup(c)
        who = _who(p)
        project = await make_project(who, "ZeroGit")
        note = await make_note(who, project, "Keep changes small and verified.\n")

        # Bind source project and mark the note explicitly for delivery.
        bound = await c.put("/methods/source", headers=p.h(), json={"project_id": str(project)})
        assert bound.status_code == 200, bound.text
        assert bound.json()["project_id"] == str(project)

        marked = await c.put(
            "/methods/source/note-role",
            headers=p.h(),
            json={"note_id": str(note), "role": "rules"},
        )
        assert marked.status_code == 200, marked.text
        assert marked.json()["notes_changed"] == 1

        # Compile candidate release directly from source notes (zero tarball upload).
        built = await c.post("/methods/build", headers=p.h())
        assert built.status_code == 201, built.text
        release = built.json()

        # Diff returns compiled schema-4 unit text diffs alongside file diffs.
        shown = await _tool(p, "methods_diff", release_id=release["id"])
        assert len(shown["units"]) == 1
        assert shown["units"][0]["change"] == "added"
        assert "Keep changes small" in shown["units"][0]["after_text"]

        # Tarball upload endpoint is retired.
        old = await c.post(f"/methods/releases?project_id={project}", headers=p.h())
        assert old.status_code in (404, 405), old.text


async def test_a_wrong_lock_is_refused_by_the_export() -> None:
    async with _client() as c:
        p = await _signup(c)
        who = _who(p)
        project = await make_project(who)
        note = await make_note(who, project, "One.\n")
        lock = await lock_of(who, {"R.md": note})
        lock["files"]["R.md"]["parts"][0]["sha256"] = sha256_of("Two.\n")
        for body, code in ((lock, "methods.part_differs"), ({"format": 9}, "methods.file_invalid")):
            r = await c.post(f"/methods/export?project_id={project}", headers=p.h(), json=body)
            assert (r.status_code, r.json()["code"]) == (422, code), r.text
