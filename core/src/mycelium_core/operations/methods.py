"""The operations on a person's methods (task b2b4f38b): what a release is, how
one differs from the active one, and the acts that give it to the person's
sessions or stop it. The rules are in ``services/methods.py``.

The files of a release travel apart, over HTTP and never through a model's
conversation: over MCP the two operations that need bytes answer with a
single-use command to run (``methods.export_grant``),
over REST the caller sends the bytes itself.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import shlex
import uuid
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import and_, or_, select

from mycelium_core import text_window
from mycelium_core.config import get_settings
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.methods import (
    Emptied,
    MethodBlob,
    MethodCredential,
    MethodNoteRole,
    MethodRelease,
)
from mycelium_core.operations import META, Kind, NullMeans, OpCtx, Target, null, operation, paging
from mycelium_core.redact import SecretKind
from mycelium_core.services import agent_setup as agent_setup_svc
from mycelium_core.services import capability_tokens as capabilities
from mycelium_core.services import method_machines as machines_svc
from mycelium_core.services import methods as svc
from mycelium_core.services import methods_budget as budget_svc
from mycelium_core.services import methods_source as source_svc

METHODS = "methods"

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ReleaseOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    version: str = Field(description="As its release.json declares it; not checked here.")
    commit: str = Field(description="As its release.json declares it; not checked here.")
    manifest_sha256: str = Field(description="What a person approves: it names every byte of it.")
    files: int
    bytes: int
    created_at: dt.datetime
    emptied_at: dt.datetime | None = Field(
        default=None, description="Since when it holds nothing: only this row is left."
    )
    emptied_why: Emptied | None = Field(
        default=None,
        description="withdrawn: a note it was made from was erased. expired: the days a release is "
        "kept after its last activation passed; the same notes can make it again.",
    )


def release_out(r: MethodRelease) -> ReleaseOut:
    return ReleaseOut(
        id=r.id,
        project_id=r.project_id,
        version=r.declared_version,
        commit=r.declared_commit,
        manifest_sha256=r.manifest_sha256,
        files=r.file_count,
        bytes=r.byte_count,
        created_at=r.created_at,
        emptied_at=r.emptied_at,
        emptied_why=Emptied(r.emptied_why) if r.emptied_why else None,
    )


# --- reading -----------------------------------------------------------------


class ReleasesIn(BaseModel):
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = None


class ReleasesOut(BaseModel):
    items: list[ReleaseOut]
    next_cursor: str | None
    truncated: bool
    context_budget: budget_svc.ContextBudgetDiffOut | None = None


@operation(
    "methods.releases",
    domain=METHODS,
    kind=Kind.READ,
    access="methods:read",
    params=ReleasesIn,
    result=ReleasesOut,
)
async def releases(ctx: OpCtx, p: ReleasesIn) -> ReleasesOut:
    """The releases of your methods made in this workspace, newest first."""
    stmt = select(MethodRelease).where(
        MethodRelease.org_id == ctx.org_id, MethodRelease.person_id == ctx.actor_id
    )
    after = paging.moment_and_id("methods.releases", p.cursor)
    if after is not None:
        stmt = stmt.where(
            or_(
                MethodRelease.created_at < after[0],
                and_(MethodRelease.created_at == after[0], MethodRelease.id < after[1]),
            )
        )
    rows = (
        (
            await ctx.session.execute(
                stmt.order_by(MethodRelease.created_at.desc(), MethodRelease.id.desc()).limit(
                    p.limit + 1
                )
            )
        )
        .scalars()
        .all()
    )
    items, cursor, truncated = text_window.page(
        rows,
        budget=ctx.page_bytes,
        as_written=lambda r: release_out(r).model_dump(mode="json"),
        key=lambda r: [r.created_at.isoformat(), str(r.id)],
        limit=p.limit,
    )
    return ReleasesOut(
        items=[release_out(r) for r in items], next_cursor=cursor, truncated=truncated
    )


class ActiveIn(BaseModel):
    pass


class ActiveOut(BaseModel):
    release: ReleaseOut | None
    activation_id: uuid.UUID | None = Field(
        description="What an activation of another release names in replaces; null when none is."
    )
    since: dt.datetime | None
    why_none: svc.NoBundle | None = Field(
        description="never_activated, stopped by the person, or withdrawn by the erasure of a note."
    )


@operation(
    "methods.active",
    domain=METHODS,
    kind=Kind.READ,
    access="methods:read",
    params=ActiveIn,
    result=ActiveOut,
)
async def active(ctx: OpCtx, p: ActiveIn) -> ActiveOut:
    """The release your sessions and machines receive, in every workspace, or
    why there is none. It follows the person this session acts for, not the
    workspace."""
    found = await svc.bundle_for(ctx.session)
    answering = found.activation if found.release is not None else None
    last = found.activation
    return ActiveOut(
        release=release_out(found.release) if found.release is not None else None,
        activation_id=answering.id if answering is not None else None,
        since=None if last is None else last.ended_at or last.opened_at,
        why_none=found.why_none,
    )


class PartChangeOut(BaseModel):
    id: uuid.UUID
    change: svc.Change


class FileChangeOut(BaseModel):
    path: str
    change: svc.Change
    executable: bool
    size: int
    note_id: uuid.UUID | None = None
    parts: list[PartChangeOut] = Field(
        default_factory=list, description="For a file made from a note, the parts that differ."
    )


class SecretExampleOut(BaseModel):
    """What looks like a secret in a file the release declares to hold an
    invented example of one."""

    path: str
    new: bool = Field(description="Not declared by the active release, or with other bytes.")
    line: int | None = Field(description="Null where the check here finds nothing in the file.")
    kind: SecretKind | None
    text: str | None = Field(description="What is around it, with the value taken out.")


class UnitChangeOut(BaseModel):
    """Compiled unit text difference between candidate and active releases."""

    id: str
    group: str
    name: str
    change: svc.Change
    before_text: str | None = None
    after_text: str | None = None


class DiffIn(BaseModel):
    release_id: uuid.UUID
    limit: int = Field(default=200, ge=1, le=500)
    cursor: str | None = None


class DiffOut(BaseModel):
    release: ReleaseOut
    against: ReleaseOut | None = Field(description="The active release; null when there is none.")
    activation_id: uuid.UUID | None = Field(
        description="What an activation of this release names in replaces."
    )
    files_changed: int
    executables_changed: int = Field(
        description="Of the files changed, those with the execution bit. What an executable reads "
        "or imports counts among the files only."
    )
    secret_examples: int = Field(
        description="Files the release declares to hold an invented example of a secret."
    )
    secret_examples_new: int
    findings: list[SecretExampleOut] = Field(description="Of those files, on the first page only.")
    files: list[FileChangeOut]
    units: list[UnitChangeOut] = Field(
        default_factory=list,
        description="Compiled schema-4 unit text diffs, returned on the first page only.",
    )
    next_cursor: str | None
    truncated: bool
    context_budget: budget_svc.ContextBudgetDiffOut | None = None


def _file_out(f: svc.FileChange) -> FileChangeOut:
    return FileChangeOut(
        path=f.path,
        change=f.change,
        executable=f.executable,
        size=f.size,
        note_id=f.note_id,
        parts=[PartChangeOut(id=c.id, change=c.change) for c in f.parts],
    )


async def _findings(
    ctx: OpCtx, release: MethodRelease, difference: svc.Diff
) -> list[SecretExampleOut]:
    out: list[SecretExampleOut] = []
    for f in await svc.files_of(ctx.session, release.id):
        if not f.secret_example:
            continue
        data = (
            await ctx.session.execute(
                select(MethodBlob.data).where(
                    MethodBlob.org_id == f.org_id,
                    MethodBlob.person_id == f.person_id,
                    MethodBlob.sha256 == f.sha256,
                )
            )
        ).scalar_one()
        new = f.path in difference.new_examples
        found = await asyncio.to_thread(svc.secrets_in, data)
        out.extend(
            SecretExampleOut(path=f.path, new=new, line=x.line, kind=x.kind, text=x.masked[:200])
            for x in found
        )
        if not found:
            out.append(SecretExampleOut(path=f.path, new=new, line=None, kind=None, text=None))
    return sorted(out, key=lambda e: (not e.new, e.path, e.line or 0))


@operation(
    "methods.diff",
    domain=METHODS,
    kind=Kind.READ,
    access="methods:read",
    params=DiffIn,
    result=DiffOut,
)
async def diff(ctx: OpCtx, p: DiffIn) -> DiffOut:
    """What a release changes against the active one: each file, for one made
    from a note the parts that differ, and first the files declared to hold an
    invented example of a secret that the active release does not declare. The
    server does not read what a rule in it says."""
    after = paging.keyset("methods.diff", p.cursor, str) if p.cursor else None
    release = await svc.get(ctx.session, release_id=p.release_id)
    bundle = await svc.bundle_for(ctx.session)
    against = bundle.release
    found = await svc.diff(ctx.session, release, against)
    findings = await _findings(ctx, release, found) if after is None else []
    unit_changes: list[UnitChangeOut] = []
    if after is None:
        unit_changes = [
            UnitChangeOut(
                id=u.id,
                group=u.group,
                name=u.name,
                change=u.change,
                before_text=u.before_text,
                after_text=u.after_text,
            )
            for u in await source_svc.unit_diff(ctx.session, release, against)
        ]
    context_budget: budget_svc.ContextBudgetDiffOut | None = None
    if after is None:
        person_budget = await budget_svc.effective_budget(ctx.session, ctx.actor_id)
        candidate_m = await svc.measure_if_v4(ctx.session, release, budget=person_budget)
        if candidate_m is not None:
            baseline_m = (
                await svc.measure_if_v4(ctx.session, against, budget=person_budget)
                if against is not None
                else None
            )
            base_startup = baseline_m.startup_total_chars if baseline_m is not None else 0
            base_event = baseline_m.worst_event.max_chars if baseline_m is not None else 0
            exceeds = (
                candidate_m.startup_total_chars > person_budget.startup_ceiling_chars
                or candidate_m.worst_event.max_chars > person_budget.event_ceiling_chars
            )
            context_budget = budget_svc.ContextBudgetDiffOut(
                startup_ceiling_chars=person_budget.startup_ceiling_chars,
                event_ceiling_chars=person_budget.event_ceiling_chars,
                server_startup_chars=candidate_m.server_startup_chars,
                baseline=baseline_m,
                candidate=candidate_m,
                startup_delta_chars=candidate_m.startup_total_chars - base_startup,
                worst_event_delta_chars=candidate_m.worst_event.max_chars - base_event,
                exceeds_ceiling=exceeds,
            )
    rows = [f for f in found.files if after is None or f.path > after[0]]
    items, cursor, truncated = text_window.page(
        rows[: p.limit + 1],
        budget=ctx.page_bytes,
        as_written=lambda f: _file_out(f).model_dump(mode="json"),
        key=lambda f: [f.path],
        limit=p.limit,
        beside=1_000 + sum(text_window.wire_size(e.model_dump(mode="json")) for e in findings),
    )
    return DiffOut(
        release=release_out(release),
        against=release_out(against) if against is not None else None,
        activation_id=bundle.activation.id if against is not None and bundle.activation else None,
        files_changed=len(found.files),
        executables_changed=found.executables,
        secret_examples=found.examples,
        secret_examples_new=len(found.new_examples),
        findings=findings,
        files=[_file_out(f) for f in items],
        units=unit_changes,
        next_cursor=cursor,
        truncated=truncated,
        context_budget=context_budget,
    )


# --- the person's acts --------------------------------------------------------


class ActivateIn(BaseModel):
    release_id: uuid.UUID
    manifest_sha256: Digest = Field(description="The digest of the release that was read.")
    replaces: uuid.UUID | None = Field(
        default=None,
        json_schema_extra=null(NullMeans.clears),
        description="The activation_id of methods_active; null when no release is active.",
    )


async def _admit_activation(ctx: OpCtx, p: ActivateIn) -> None:
    await svc.refuse_unless_the_same(
        ctx.session,
        org_id=ctx.org_id,
        release_id=p.release_id,
        manifest_sha256=p.manifest_sha256,
        replaces=p.replaces,
    )


@operation(
    "methods.activate",
    domain=METHODS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ActivateIn,
    result=ActiveOut,
    targets=(Target("method_releases", "release_id"), Target("method_activations", "replaces")),
    admit=_admit_activation,
)
async def activate(ctx: OpCtx, p: ActivateIn) -> ActiveOut:
    """Give a release of your methods to your sessions and machines, in every
    workspace. It names the release by the digest of its manifest and the
    activation it takes the place of, so that neither can change between the
    reading and the answer. Permanently human-only and never delegable (an
    explicit security exception to task 8a35f199): over MCP it is a proposal
    you confirm."""
    await svc.activate(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        release_id=p.release_id,
        manifest_sha256=p.manifest_sha256,
        replaces=p.replaces,
    )
    current: ActiveOut = await active(ctx, ActiveIn())
    return current


class StopIn(BaseModel):
    activation_id: uuid.UUID


@operation(
    "methods.stop",
    domain=METHODS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=StopIn,
    result=ActiveOut,
    targets=(Target("method_activations", "activation_id"),),
)
async def stop(ctx: OpCtx, p: StopIn) -> ActiveOut:
    """Stop the active release and put none in its place: no session and no
    machine of yours receives methods from then on. Yours to decide: over MCP
    it is a proposal you confirm."""
    await svc.stop(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, activation_id=p.activation_id
    )
    current: ActiveOut = await active(ctx, ActiveIn())
    return current


# --- the machines ---------------------------------------------------------------

_THE_PERSONS = "a credential of the person's machines is administered by the person in the app"


class MachinesIn(BaseModel):
    pass


class MachineOut(BaseModel):
    id: uuid.UUID
    machine: str
    created_at: dt.datetime
    expires_at: dt.datetime
    last_asked_at: dt.datetime | None
    last_served_sha256: str | None = Field(
        description="The manifest it was last given. Given, not applied: the machine does that."
    )


class MachinesOut(BaseModel):
    machines: list[MachineOut]


def machine_out(c: MethodCredential) -> MachineOut:
    return MachineOut(
        id=c.id,
        machine=c.machine,
        created_at=c.created_at,
        expires_at=c.expires_at,
        last_asked_at=c.last_asked_at,
        last_served_sha256=c.last_served_sha256,
    )


@operation(
    "methods.machines",
    domain=METHODS,
    kind=Kind.READ,
    access="methods:read",
    params=MachinesIn,
    result=MachinesOut,
    only="rest",
    why=_THE_PERSONS,
)
async def machines(ctx: OpCtx, p: MachinesIn) -> MachinesOut:
    """The machines that may ask for your methods, with when each last did and
    what it was given."""
    return MachinesOut(machines=[machine_out(c) for c in await machines_svc.mine(ctx.session)])


class MachineRefIn(BaseModel):
    machine_id: uuid.UUID


@operation(
    "methods.machine_revoke",
    domain=METHODS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=MachineRefIn,
    result=MachinesOut,
    only="rest",
    why=_THE_PERSONS,
)
async def machine_revoke(ctx: OpCtx, p: MachineRefIn) -> MachinesOut:
    """Take back the credential of a machine: it reads nothing from here on. A
    machine that is off does not know until it asks."""
    await machines_svc.revoke(ctx.session, machine_id=p.machine_id)
    current: MachinesOut = await machines(ctx, MachinesIn())
    return current


# --- the bytes, for a caller that cannot send them ---------------------------------

_BYTES = "over REST the caller sends the bytes itself, to the route this command names"


class GrantOut(BaseModel):
    curl: str = Field(description="Run it once, in a shell on the machine that has the files.")
    max_bytes: int
    expires_at: dt.datetime
    answers: str


async def _grant(ctx: OpCtx, project_id: uuid.UUID, action: str) -> capabilities.MintResult:
    return await capabilities.mint(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        action=action,
        resource_kind=capabilities.RESOURCE_PROJECT,
        resource_id=project_id,
    )


def _url(path: str, project_id: uuid.UUID) -> str:
    base = get_settings().frontend_base_url.rstrip("/")
    return f"{base}/api/methods/{path}?project_id={project_id}"


class ExportGrantIn(BaseModel):
    project_id: uuid.UUID


@operation(
    "methods.export_grant",
    domain=METHODS,
    kind=Kind.READ,
    access="notes:read",
    params=ExportGrantIn,
    result=GrantOut,
    only="mcp",
    why=_BYTES,
)
async def export_grant(ctx: OpCtx, p: ExportGrantIn) -> GrantOut:
    """Export notes as files: a command that sends a lock (which part of which
    note of this project, at which version, makes each file) and saves a
    tar.gz of those files with a manifest of their digests. Each part is the
    version the lock names, though the note changed since; one that is not
    kept any more, or whose text is not the lock's digest, stops the export."""
    grant = await _grant(ctx, p.project_id, capabilities.ACTION_METHODS_EXPORT)
    return GrantOut(
        curl=(
            f"curl -fsS -X POST {shlex.quote(_url('export', p.project_id))} \\\n"
            f"  -H 'Authorization: Bearer {grant.raw}' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  --data-binary @LOCK.json -o notes.tar.gz"
        ),
        max_bytes=svc.LOCK_MAX,
        expires_at=grant.expires_at,
        answers="notes.tar.gz, with manifest.json first.",
    )


class AgentSetupIn(BaseModel):
    host: str = Field(
        description=(
            "Target agent host identifier (closed set: claude_code, codex, gemini_cli, agy)."
        )
    )


@operation(
    "methods.agent_setup",
    domain=METHODS,
    kind=Kind.READ,
    access=META,
    params=AgentSetupIn,
    result=agent_setup_svc.AgentSetupOut,
)
async def agent_setup(ctx: OpCtx, p: AgentSetupIn) -> agent_setup_svc.AgentSetupOut:
    """Server build identity, matching public kit archive reference and sha256,
    idempotent host plugin install commands, manual review notices, and the
    trusted bootstrap boundary for the requested host. Never writes to global
    user instruction files and refuses unknown hosts without fallback."""
    return agent_setup_svc.build_agent_setup(p.host)


class MethodsBudgetGetIn(BaseModel):
    pass


class MethodsBudgetOut(BaseModel):
    startup_ceiling_chars: int
    event_ceiling_chars: int
    server_startup_chars: int
    user_startup_override: str | None
    active_release_exceeds_ceiling: bool


@operation(
    "methods.budget_get",
    domain=METHODS,
    kind=Kind.READ,
    access="methods:read",
    params=MethodsBudgetGetIn,
    result=MethodsBudgetOut,
)
async def budget_get(ctx: OpCtx, p: MethodsBudgetGetIn) -> MethodsBudgetOut:
    """Your configured always-on methods context ceilings, server startup text
    length, and whether your active schema-4 release exceeds them."""
    b = await budget_svc.effective_budget(ctx.session, ctx.actor_id)
    active_bundle = await svc.bundle_for(ctx.session)
    exceeds = False
    if active_bundle.release is not None:
        m = await svc.measure_if_v4(ctx.session, active_bundle.release, budget=b)
        if m is not None:
            exceeds = (
                m.startup_total_chars > b.startup_ceiling_chars
                or m.worst_event.max_chars > b.event_ceiling_chars
            )
    return MethodsBudgetOut(
        startup_ceiling_chars=b.startup_ceiling_chars,
        event_ceiling_chars=b.event_ceiling_chars,
        server_startup_chars=len(b.server_startup_text),
        user_startup_override=b.user_startup_override,
        active_release_exceeds_ceiling=exceeds,
    )


class MethodsBudgetSetIn(BaseModel):
    startup_ceiling_chars: int = Field(ge=200, le=500_000)
    event_ceiling_chars: int = Field(ge=200, le=500_000)


@operation(
    "methods.budget_set",
    domain=METHODS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=MethodsBudgetSetIn,
    result=MethodsBudgetOut,
    only="rest",
    why="changing context ceilings is a human-only setting never callable by an agent",
)
async def budget_set(ctx: OpCtx, p: MethodsBudgetSetIn) -> MethodsBudgetOut:
    """Set your always-on methods context ceilings (human-only)."""
    await budget_svc.update_budget(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        startup_ceiling_chars=p.startup_ceiling_chars,
        event_ceiling_chars=p.event_ceiling_chars,
    )
    current: MethodsBudgetOut = await budget_get(ctx, MethodsBudgetGetIn())
    return current


class StartupTextSetIn(BaseModel):
    startup_text: str | None = Field(
        default=None,
        max_length=50_000,
        json_schema_extra=null(NullMeans.clears),
        description="Optional server startup text override; null clears it.",
    )


@operation(
    "methods.startup_text_set",
    domain=METHODS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=StartupTextSetIn,
    result=MethodsBudgetOut,
    only="rest",
    why="updating server startup text is a human-only setting checked against active methods",
)
async def startup_text_set(ctx: OpCtx, p: StartupTextSetIn) -> MethodsBudgetOut:
    """Update your server startup text override (ADR-0127), validating any
    active schema-4 methods release before saving to prevent budget drift."""
    active_bytes = await svc.active_v4_bundle_bytes(ctx.session)
    await budget_svc.update_startup_text(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        startup_text=p.startup_text,
        active_bundle_bytes=active_bytes,
    )
    current: MethodsBudgetOut = await budget_get(ctx, MethodsBudgetGetIn())
    return current


class SourceNoteOut(BaseModel):
    note_id: uuid.UUID
    title: str
    role: MethodNoteRole | None = None
    part_count: int
    changed: bool


class SourceViewOut(BaseModel):
    project_id: uuid.UUID | None = None
    project_name: str | None = None
    notes_changed: int
    personal_workspace: bool = False
    notes: list[SourceNoteOut]


def _source_view_out(view: source_svc.SourceView) -> SourceViewOut:
    return SourceViewOut(
        project_id=view.source.project_id if view.source is not None else None,
        project_name=view.project_name,
        notes_changed=view.notes_changed,
        personal_workspace=view.personal_workspace,
        notes=[
            SourceNoteOut(
                note_id=n.note_id,
                title=n.title,
                role=n.role,
                part_count=n.part_count,
                changed=n.changed,
            )
            for n in view.notes
        ],
    )


class SourceGetIn(BaseModel):
    pass


@operation(
    "methods.source_get",
    domain=METHODS,
    kind=Kind.READ,
    access="methods:read",
    params=SourceGetIn,
    result=SourceViewOut,
)
async def source_get(ctx: OpCtx, p: SourceGetIn) -> SourceViewOut:
    """Your configured methods source project, each note's explicit delivery
    role (rules, stack, config, or omitted), and how many notes changed since
    the active release (measured by part digest, never note version)."""
    return _source_view_out(
        await source_svc.get_source_view(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id)
    )


class SourceSetIn(BaseModel):
    project_id: uuid.UUID


@operation(
    "methods.source_set",
    domain=METHODS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SourceSetIn,
    result=SourceViewOut,
    only="rest",
    why="binding the methods source project is a human-only setting",
)
async def source_set(ctx: OpCtx, p: SourceSetIn) -> SourceViewOut:
    """Bind your methods source project (human-only; refuses personal workspaces)."""
    return _source_view_out(
        await source_svc.set_source(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            project_id=p.project_id,
        )
    )


class SourceNoteRoleSetIn(BaseModel):
    note_id: uuid.UUID
    role: MethodNoteRole | None = Field(
        default=None,
        json_schema_extra=null(NullMeans.clears),
        description="Explicit role (rules, stack, config) or null to exclude from delivery.",
    )


@operation(
    "methods.source_note_role_set",
    domain=METHODS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SourceNoteRoleSetIn,
    result=SourceViewOut,
    only="rest",
    why="deciding which notes enter a methods release is a human-only choice",
)
async def source_note_role_set(ctx: OpCtx, p: SourceNoteRoleSetIn) -> SourceViewOut:
    """Set or clear one note's explicit delivery role in your source project (human-only)."""
    return _source_view_out(
        await source_svc.set_source_note_role(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            note_id=p.note_id,
            role=p.role,
        )
    )


__all__ = [
    "METHODS",
    "ActiveOut",
    "AgentSetupIn",
    "MethodsBudgetOut",
    "ReleaseOut",
    "SourceNoteOut",
    "SourceViewOut",
    "active",
    "agent_setup",
    "budget_get",
    "budget_set",
    "machine_out",
    "release_out",
    "source_get",
    "source_note_role_set",
    "source_set",
    "startup_text_set",
]
